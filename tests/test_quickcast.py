"""Tests for quick playback — the positional-MEDIA path (c64cast.app.quickcast).

Covers the pure classification layer (extension/dir/glob -> scene type), the
in-memory Config builder (playlist semantics + per-flag overrides + the
scheme-aware connection target), URL routing (direct media vs yt-dlp, with a
fake yt_dlp module so no network is touched), and cli._resolve_configs dispatch
(positional args vs --config). The hardware run path (build_stack/
run_foreground) is intentionally out of scope here — it's exercised by the
CLI/playlist suites.
"""

from __future__ import annotations

import dataclasses
import http.server
import importlib.util
import os
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from _fakes import MachineSettingsIsolation

from c64cast.app import quickcast, scene_factory
from c64cast.app.cli import _resolve_configs, build_parser
from c64cast.app.config import CLI_TO_CFG, Config, SceneCfg, scene_color
from c64cast.app.scene_factory import resolve_file_spec
from c64cast.video.palette import wants_hardware_palette

# Quick playback inherits the machine-settings layer (quickcast.build_config),
# so isolate the module from any real ~/.config/c64cast/settings.toml.
_settings_isolation = MachineSettingsIsolation()


def setUpModule() -> None:
    _settings_isolation.start()


def tearDownModule() -> None:
    _settings_isolation.stop()


def _parse(argv: list[str]):
    """Parse argv with the unified c64cast parser (quick playback now shares
    the one parser; positional MEDIA args trigger build_config)."""
    return build_parser().parse_args(argv)


class IsUrlTest(unittest.TestCase):
    def test_url_detection(self):
        self.assertTrue(quickcast._is_url("http://example.com/x"))
        self.assertTrue(quickcast._is_url("https://youtu.be/abc"))
        self.assertTrue(quickcast._is_url("HTTPS://EXAMPLE.COM"))
        self.assertFalse(quickcast._is_url("clip.mp4"))
        self.assertFalse(quickcast._is_url("/abs/path.sid"))
        self.assertFalse(quickcast._is_url("ftp://nope"))


class ClassifyLiteralFileTest(unittest.TestCase):
    """A literal file need not exist — classification is by extension only."""

    def _classify(self, name: str) -> str:
        return quickcast.classify_local(name, display=None, duration_s=None).type

    def test_extension_to_scene_type(self):
        self.assertEqual(self._classify("a.mp4"), "video")
        self.assertEqual(self._classify("a.MKV"), "video")  # case-insensitive
        self.assertEqual(self._classify("tune.sid"), "waveform")
        self.assertEqual(self._classify("pic.png"), "slideshow")
        self.assertEqual(self._classify("game.prg"), "launcher")
        self.assertEqual(self._classify("cart.crt"), "launcher")

    def test_audio_becomes_a_reactive_generative_scene(self):
        scene = quickcast.classify_local("song.mp3", display=None, duration_s=None)
        self.assertEqual(scene.type, "generative")
        self.assertEqual(scene.audio_source, "file")
        self.assertEqual(scene.source, "plasma")
        self.assertEqual(scene.file, "song.mp3")
        # A char display keeps the DAC path clean.
        self.assertEqual(scene.display, "mcm")

    def test_audio_duration_override(self):
        scene = quickcast.classify_local("song.wav", display=None, duration_s=30.0)
        self.assertEqual(scene.type, "generative")
        self.assertEqual(scene.duration_s, 30.0)

    def test_unknown_extension(self):
        with self.assertRaises(ValueError) as cm:
            self._classify("mystery.xyz")
        self.assertIn("unknown file type", str(cm.exception))

    def test_file_spec_is_preserved(self):
        scene = quickcast.classify_local("clip.mp4", display=None, duration_s=None)
        self.assertEqual(scene.file, "clip.mp4")

    def test_video_gets_mhires_default_display(self):
        scene = quickcast.classify_local("clip.mp4", display=None, duration_s=None)
        self.assertEqual(scene.display, "mhires")

    def test_display_override_applies_to_video(self):
        scene = quickcast.classify_local("clip.mp4", display="hires", duration_s=None)
        self.assertEqual(scene.display, "hires")

    def test_duration_applies_to_waveform_and_video_not_launcher(self):
        for media, expected in (("t.sid", 42.0), ("c.mp4", 42.0), ("p.prg", None)):
            with self.subTest(media=media):
                scene = quickcast.classify_local(media, display=None, duration_s=42.0)
                self.assertEqual(scene.duration_s, expected)

    def test_the_duration_flag_reaches_local_and_url_videos(self):
        cfg = quickcast.build_config(_parse(["-t", "42", "c.mp4", "https://youtu.be/abc?t=90"]))
        self.assertEqual([s.duration_s for s in cfg.scenes], [42.0, 42.0])


class ClassifyDirAndGlobTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for f in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, f))
        os.rmdir(self.tmp)

    def _touch(self, *names: str):
        for n in names:
            open(os.path.join(self.tmp, n), "w", encoding="utf-8").close()

    def test_directory_of_sids(self):
        self._touch("a.sid", "b.sid")
        scene = quickcast.classify_local(self.tmp, display=None, duration_s=None)
        self.assertEqual(scene.type, "waveform")
        # The directory spec is passed through verbatim (scene random-picks).
        self.assertEqual(scene.file, self.tmp)

    def test_empty_directory(self):
        with self.assertRaises(ValueError) as cm:
            quickcast.classify_local(self.tmp, display=None, duration_s=None)
        self.assertIn("empty", str(cm.exception))

    def test_directory_no_playable_files(self):
        self._touch("notes.txt", "data.bin")
        with self.assertRaises(ValueError) as cm:
            quickcast.classify_local(self.tmp, display=None, duration_s=None)
        self.assertIn("no playable files", str(cm.exception))

    def test_directory_of_audio(self):
        self._touch("a.mp3", "b.wav")
        scene = quickcast.classify_local(self.tmp, display=None, duration_s=None)
        self.assertEqual(scene.type, "generative")
        self.assertEqual(scene.audio_source, "file")
        # The directory spec is passed through verbatim (scene random-picks).
        self.assertEqual(scene.file, self.tmp)

    def test_directory_mixed_types(self):
        self._touch("a.sid", "b.mp4")
        with self.assertRaises(ValueError) as cm:
            quickcast.classify_local(self.tmp, display=None, duration_s=None)
        self.assertIn("mixes scene types", str(cm.exception))

    def test_glob(self):
        self._touch("one.png", "two.png", "skip.txt")
        pattern = os.path.join(self.tmp, "*.png")
        scene = quickcast.classify_local(pattern, display=None, duration_s=None)
        self.assertEqual(scene.type, "slideshow")
        self.assertEqual(scene.file, pattern)

    def test_glob_no_match(self):
        pattern = os.path.join(self.tmp, "*.mp4")
        with self.assertRaises(ValueError) as cm:
            quickcast.classify_local(pattern, display=None, duration_s=None)
        self.assertIn("matched no files", str(cm.exception))

    def test_existing_file_with_glob_chars_is_literal(self):
        # YouTube-style names contain [videoid]; an existing file must win over
        # glob interpretation rather than being read as a character class.
        name = "1983 Commodore ad [gO8P3oMijWs].mp4"
        self._touch(name)
        path = os.path.join(self.tmp, name)
        scene = quickcast.classify_local(path, display=None, duration_s=None)
        self.assertEqual(scene.type, "video")
        self.assertEqual(scene.file, path)

    def test_existing_file_with_a_comma_plays_as_one_file(self):
        # yt-dlp names a download after its title, and titles carry commas; the
        # `file =` grammar splits on them, so the scene used to be refused.
        name = "Hello, World [gO8P3oMijWs].mp4"
        self._touch(name)
        path = os.path.join(self.tmp, name)
        scene = quickcast.classify_local(path, display=None, duration_s=None)
        assert scene.file is not None
        self.assertEqual(resolve_file_spec(scene.file, (".mp4",), label="video"), [path])

    def test_existing_directory_with_a_comma_plays_its_contents(self):
        with tempfile.TemporaryDirectory() as parent:
            folder = os.path.join(parent, "Clips, 2024")
            os.mkdir(folder)
            clip = os.path.join(folder, "a.mp4")
            open(clip, "w", encoding="utf-8").close()
            scene = quickcast.classify_local(folder, display=None, duration_s=None)
            assert scene.file is not None
            self.assertEqual(resolve_file_spec(scene.file, (".mp4",), label="video"), [clip])


class BuildConfigTest(unittest.TestCase):
    def test_playlist_semantics(self):
        cfg = quickcast.build_config(_parse(["a.mp4", "b.sid"]))
        self.assertFalse(cfg.playlist.loop)
        self.assertFalse(cfg.playlist.interleave_videos)

    def test_loop_flag(self):
        cfg = quickcast.build_config(_parse(["--loop", "a.mp4"]))
        self.assertTrue(cfg.playlist.loop)

    def test_scene_order_preserved(self):
        cfg = quickcast.build_config(_parse(["a.mp4", "b.sid", "c.png"]))
        self.assertEqual([s.type for s in cfg.scenes], ["video", "waveform", "slideshow"])

    def test_audio_on_by_default(self):
        self.assertTrue(quickcast.build_config(_parse(["a.mp4"])).audio.enabled)

    def test_no_audio_flag(self):
        self.assertFalse(quickcast.build_config(_parse(["--no-audio", "a.mp4"])).audio.enabled)

    def test_overrides(self):
        cfg = quickcast.build_config(
            _parse(
                [
                    "-u",
                    "http://192.168.2.64",
                    "-s",
                    "PAL",
                    "--sid-model",
                    "8580",
                    "--skip-probe",
                    "--log-file",
                    "/tmp/c64cast.log",
                    "a.mp4",
                ]
            )
        )
        self.assertEqual(cfg.ultimate64.url, "http://192.168.2.64")
        self.assertEqual(cfg.ultimate64.system, "PAL")
        self.assertEqual(cfg.ultimate64.sid_model, "8580")
        self.assertTrue(cfg.debug.skip_probe)
        self.assertEqual(cfg.debug.log_file, "/tmp/c64cast.log")

    def test_every_mapped_cli_flag_reaches_the_config(self):
        """Quick playback runs the same merge_cli as the config-driven path.

        Guards against re-introducing the hand-picked subset this replaced,
        which silently dropped 12 of the 21 mapped flags — `--frame-numbers`,
        `-D`, `--sample-rate` and `--dac-calibration-profile` among them.
        Asserted against CLI_TO_CFG itself so a newly mapped flag is covered
        the moment it is added.
        """
        args = _parse(["a.mp4"])
        # A value that is distinguishable from every default, per field type. A
        # field with a `choices` vocabulary takes another member of it: merge_cli is
        # the last layer and re-runs the section validators, so junk is refused there.
        fields_by_section = {
            name: {f.name: f for f in dataclasses.fields(getattr(quickcast.Config(), name))}
            for name in {section for section, _ in CLI_TO_CFG.values()}
        }
        sentinels: dict[str, object] = {}
        for dest, (section, key) in CLI_TO_CFG.items():
            current = getattr(getattr(quickcast.Config(), section), key)
            choices = fields_by_section[section][key].metadata.get("choices")
            if choices:
                value: object = next(c for c in choices if c != current)
            elif isinstance(current, bool):
                value = not current
            elif isinstance(current, int):
                value = (current or 0) + 7
            elif isinstance(current, float):
                value = (current or 0.0) + 7.0
            else:
                value = f"sentinel-{dest}"
            sentinels[dest] = value
            setattr(args, dest, value)

        cfg = quickcast.build_config(args)
        for dest, (section, key) in CLI_TO_CFG.items():
            self.assertEqual(getattr(getattr(cfg, section), key), sentinels[dest], msg=dest)

    def test_frame_numbers_flag_reaches_the_scene(self):
        cfg = quickcast.build_config(_parse(["--frame-numbers", "a.mp4"]))
        self.assertTrue(cfg.debug.frame_numbers)

    def test_dma_password_env_applies(self):
        with mock.patch.dict(os.environ, {"C64CAST_DMA_PASSWORD": "hunter2"}):
            cfg = quickcast.build_config(_parse(["a.mp4"]))
        self.assertEqual(cfg.ultimate64.dma_password, "hunter2")

    def test_log_file_default_kept_when_unset(self):
        self.assertIsNone(quickcast.build_config(_parse(["a.mp4"])).debug.log_file)

    def test_sid_model_default_kept_when_unset(self):
        self.assertEqual(quickcast.build_config(_parse(["a.mp4"])).ultimate64.sid_model, "auto")

    def test_url_default_kept_when_unset(self):
        # No -u and no $C64CAST_URL -> keep the built-in Config default.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("C64CAST_URL", None)
            cfg = quickcast.build_config(_parse(["a.mp4"]))
        self.assertEqual(cfg.ultimate64.url, "http://192.168.2.64")

    def test_env_url_used_when_unset(self):
        # $C64CAST_URL is the fallback connection target when -u is absent.
        with mock.patch.dict(os.environ, {"C64CAST_URL": "u64://10.1.1.1"}):
            cfg = quickcast.build_config(_parse(["a.mp4"]))
        self.assertEqual(cfg.hardware.backend, "ultimate")
        self.assertEqual(cfg.ultimate64.url, "http://10.1.1.1")

    def test_tr_target_selects_teensyrom_backend(self):
        cfg = quickcast.build_config(_parse(["-u", "tr:///dev/cu.usbmodem9", "a.sid"]))
        self.assertEqual(cfg.hardware.backend, "teensyrom")
        self.assertEqual(cfg.teensyrom.transport, "serial")
        self.assertEqual(cfg.teensyrom.serial_port, "/dev/cu.usbmodem9")

    def test_machine_settings_inherited(self):
        # Quick playback inherits the machine-settings connection + device when
        # no -u/-d is given on the command line.
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, "settings.toml")
            with open(settings, "w", encoding="utf-8") as f:
                f.write('[ultimate64]\nurl = "http://machine.lan"\n[video]\ndevice = 5\n')
            env = {k: v for k, v in os.environ.items() if k != "C64CAST_URL"}
            env["C64CAST_SETTINGS"] = settings
            with mock.patch.dict(os.environ, env, clear=True):
                cfg = quickcast.build_config(_parse(["a.mp4"]))
        self.assertEqual(cfg.ultimate64.url, "http://machine.lan")
        self.assertEqual(cfg.video.device, 5)

    def _with_settings(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, "settings.toml")
            with open(settings, "w", encoding="utf-8") as f:
                f.write(text)
            with mock.patch.dict(os.environ, {"C64CAST_SETTINGS": settings}):
                return quickcast.build_config(_parse(["a.mp4"]))

    def test_a_video_pushes_its_own_colors_shot_by_shot_by_default(self):
        cfg = self._with_settings("")
        color = scene_color(cfg, cfg.scenes[0])
        self.assertEqual(color.hardware_palette, "auto")
        self.assertTrue(color.hardware_palette_shots)
        self.assertTrue(wants_hardware_palette(color))

    def test_a_config_files_video_does_too(self):
        cfg = Config(scenes=[SceneCfg(type="video", file="a.mp4")])
        self.assertTrue(wants_hardware_palette(scene_color(cfg, cfg.scenes[0])))

    def test_a_scene_with_overlays_keeps_the_machines_colors_unless_it_asks(self):
        for shared, own, wanted in (
            ("auto", {}, "off"),
            ("source", {}, "source"),
            ("auto", {"hardware_palette": "source"}, "source"),
            ("off", {"hardware_palette": "auto"}, "off"),
        ):
            with self.subTest(shared=shared, own=own):
                s = SceneCfg(type="video", file="a.mp4", color=own, overlays=[{"type": "clock"}])
                cfg = Config(scenes=[s])
                cfg.color.hardware_palette = shared
                self.assertEqual(scene_color(cfg, s).hardware_palette, wanted)
                self.assertEqual(cfg.color.hardware_palette, shared)

    def test_a_saved_color_choice_wins_over_that_default(self):
        cfg = self._with_settings('[color]\nhardware_palette = "off"\n')
        self.assertFalse(wants_hardware_palette(scene_color(cfg, cfg.scenes[0])))

    def test_a_saved_flicker_tolerance_turns_the_default_off_instead_of_failing(self):
        cfg = self._with_settings('[color]\nflicker_tolerance = "subtle"\n')
        scene_factory.validate_hardware_palette_cfg(cfg)
        self.assertFalse(wants_hardware_palette(scene_color(cfg, cfg.scenes[0])))

    def test_cli_url_wins_over_machine_settings(self):
        # An explicit -u overrides the machine-settings connection.
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, "settings.toml")
            with open(settings, "w", encoding="utf-8") as f:
                f.write('[ultimate64]\nurl = "http://machine.lan"\n')
            with mock.patch.dict(os.environ, {"C64CAST_SETTINGS": settings}):
                cfg = quickcast.build_config(_parse(["-u", "u64://10.9.9.9", "a.mp4"]))
        self.assertEqual(cfg.ultimate64.url, "http://10.9.9.9")


class ResolveMediaUrlTest(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("yt_dlp", None)

    def test_direct_video_url_passthrough(self):
        url = "http://host/clip.mp4"
        self.assertEqual(quickcast.resolve_media_url(url), quickcast.ResolvedMedia(url, "video"))

    def test_direct_audio_url_passthrough(self):
        url = "http://host/song.mp3?x=1"
        self.assertEqual(quickcast.resolve_media_url(url), quickcast.ResolvedMedia(url, "audio"))

    def _install_fake_ytdlp(self, info: dict):
        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):  # noqa: ARG002
                return info

        mod = types.ModuleType("yt_dlp")
        mod.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
        sys.modules["yt_dlp"] = mod

    def test_ytdlp_video(self):
        self._install_fake_ytdlp(
            {"url": "http://stream/v.m3u8", "vcodec": "h264", "title": "Cool Video"}
        )
        self.assertEqual(
            quickcast.resolve_media_url("https://youtu.be/abc"),
            quickcast.ResolvedMedia("http://stream/v.m3u8", "video", title="Cool Video"),
        )

    def test_ytdlp_video_carries_uploader_license_webpage_url(self):
        self._install_fake_ytdlp(
            {
                "url": "http://stream/v.m3u8",
                "vcodec": "h264",
                "title": "Cool Video",
                "uploader": "Some Channel",
                "license": "Creative Commons Attribution license (reuse allowed)",
                "webpage_url": "https://youtu.be/abc",
            }
        )
        resolved = quickcast.resolve_media_url("https://youtu.be/abc")
        self.assertEqual(resolved.uploader, "Some Channel")
        self.assertEqual(resolved.license, "Creative Commons Attribution license (reuse allowed)")
        self.assertEqual(resolved.webpage_url, "https://youtu.be/abc")

    def test_ytdlp_missing_uploader_license_webpage_url_are_none(self):
        self._install_fake_ytdlp(
            {"url": "http://stream/v.m3u8", "vcodec": "h264", "title": "Cool Video"}
        )
        resolved = quickcast.resolve_media_url("https://youtu.be/abc")
        self.assertIsNone(resolved.uploader)
        self.assertIsNone(resolved.license)
        self.assertIsNone(resolved.webpage_url)

    def test_ytdlp_enables_every_js_runtime(self):
        seen: dict = {}

        class FakeYDL:
            def __init__(self, opts):
                seen.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):  # noqa: ARG002
                return {"url": "http://stream/v.m3u8", "vcodec": "h264"}

        mod = types.ModuleType("yt_dlp")
        mod.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
        sys.modules["yt_dlp"] = mod
        quickcast.resolve_media_url("https://youtu.be/abc")
        self.assertEqual(set(seen["js_runtimes"]), {"deno", "node", "bun", "quickjs"})

    def test_ytdlp_audio_only(self):
        self._install_fake_ytdlp({"url": "http://stream/a", "vcodec": "none", "title": "Pod"})
        resolved = quickcast.resolve_media_url("https://example.com/pod")
        self.assertEqual(resolved.kind, "audio")

    def test_ytdlp_playlist_takes_first_entry(self):
        self._install_fake_ytdlp(
            {"entries": [None, {"url": "http://stream/e2", "vcodec": "vp9", "title": "E2"}]}
        )
        self.assertEqual(
            quickcast.resolve_media_url("https://example.com/list"),
            quickcast.ResolvedMedia("http://stream/e2", "video", title="E2"),
        )

    def test_missing_ytdlp_raises_runtime_error(self):
        sys.modules.pop("yt_dlp", None)
        try:
            import yt_dlp  # type: ignore[import-untyped]  # noqa: F401,PLC0415  # pyright: ignore[reportMissingModuleSource]

            self.skipTest("yt-dlp is installed; missing-dep path not exercised")
        except ImportError:
            pass
        with self.assertRaises(RuntimeError) as cm:
            quickcast.resolve_media_url("https://youtu.be/abc")
        self.assertIn("yt-dlp", str(cm.exception))

    def test_ytdlp_extraction_failure_raises_clean_value_error(self):
        # An unavailable/private/removed video (or any other extraction failure)
        # must surface as a clean ValueError, not the raw yt_dlp.DownloadError —
        # that is what cli.build_stack's scene-build handler catches tracebackless.
        class FakeDownloadError(Exception):
            pass

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):  # noqa: ARG002
                # Mirrors real yt-dlp's report_error(), which wraps "ERROR:" in ANSI
                # color whenever it thinks its stderr is a tty, unless `no_color` is set.
                raise FakeDownloadError(
                    "\x1b[0;31mERROR:\x1b[0m [youtube] abc: This video is not available"
                )

        mod = types.ModuleType("yt_dlp")
        mod.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
        mod.DownloadError = FakeDownloadError  # type: ignore[attr-defined]
        sys.modules["yt_dlp"] = mod

        with self.assertRaises(ValueError) as cm:
            quickcast.resolve_media_url("https://youtu.be/abc")
        message = str(cm.exception)
        self.assertEqual(
            message,
            "could not resolve 'https://youtu.be/abc': [youtube] abc: This video is not available",
        )
        self.assertNotIn("\x1b", message)


class _FeedHandler(http.server.BaseHTTPRequestHandler):
    """An RSS feed of `FEED_ITEMS` pages, each embedding one video."""

    FEED_ITEMS = 20

    def log_message(self, format, *args):  # noqa: A002, ARG002
        pass

    def do_GET(self):  # noqa: N802
        self.server.paths.append(self.path)  # type: ignore[attr-defined]
        base = f"http://{self.headers['Host']}"
        if self.path == "/feed.xml":
            items = "".join(
                f"<item><title>e{i}</title><link>{base}/page{i}.html</link></item>"
                for i in range(self.FEED_ITEMS)
            )
            body = (
                '<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
                f"<link>{base}/</link>{items}</channel></rss>"
            )
            content_type = "application/rss+xml"
        else:
            body = '<html><head><title>P</title></head><body><video src="clip.mp4"></video></body></html>'
            content_type = "text/html"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "needs the yt extra")
class ResolveFeedUrlTest(unittest.TestCase):
    """Real yt-dlp against a loopback server. A feed or playlist plays its
    first entry, so every other entry it resolves is one more page fetch, each
    with its own `URL_RESOLVE_TIMEOUT_S`, while the C64 is held in reset."""

    def setUp(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FeedHandler)
        server.paths = []  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        # yt-dlp looks for plugins and a config file under the user's home.
        home = tempfile.mkdtemp()
        env = {"HOME": home, "XDG_CONFIG_HOME": home, "XDG_CACHE_HOME": home}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_feed_resolves_only_the_entry_it_plays(self):
        port = self.server.server_address[1]
        resolved = quickcast.resolve_media_url(f"http://127.0.0.1:{port}/feed.xml")
        self.assertEqual(resolved.stream_url, f"http://127.0.0.1:{port}/clip.mp4")
        self.assertEqual(self.server.paths, ["/feed.xml", "/page0.html"])  # type: ignore[attr-defined]


@unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "needs the yt extra")
class ResolveYouTubeShareLinkTest(unittest.TestCase):
    """yt-dlp's own YouTube extractors decide video-or-playlist; only their
    page fetches are stubbed, and any other network use fails the test."""

    def setUp(self):
        import yt_dlp  # type: ignore[import-untyped]  # noqa: PLC0415
        from yt_dlp.extractor.youtube import (  # type: ignore[import-untyped]  # noqa: PLC0415
            YoutubeIE,
            YoutubeTabIE,
        )
        from yt_dlp.utils import ExtractorError  # noqa: PLC0415

        def fetch_video(ie, url):
            video_id = ie._match_id(url)
            return {
                "id": video_id,
                "title": video_id,
                "url": f"https://stream.example/{video_id}.mp4",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
            }

        def fetch_playlist(ie, url, item_id, *args, **kwargs):  # noqa: ARG001
            raise ExtractorError(f"fetched playlist {item_id}", expected=True)

        def no_network(ydl, request, *args, **kwargs):  # noqa: ARG001
            raise AssertionError(f"network request: {request}")

        home = tempfile.mkdtemp()
        env = {"HOME": home, "XDG_CONFIG_HOME": home, "XDG_CACHE_HOME": home}
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(YoutubeIE, "_real_extract", fetch_video),
            mock.patch.object(YoutubeTabIE, "_extract_data", fetch_playlist),
            mock.patch.object(yt_dlp.YoutubeDL, "urlopen", no_network),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_video_shared_from_a_playlist_plays_that_video(self):
        resolved = quickcast.resolve_media_url(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLabcdefghijklmnopqrstuvwxyz012345"
        )
        self.assertEqual(resolved.stream_url, "https://stream.example/dQw4w9WgXcQ.mp4")


def _picture_format(format_id: str, width: int, height: int, **fields) -> dict:
    return {
        "format_id": format_id,
        "url": f"https://stream.example/{format_id}.m3u8",
        "protocol": "m3u8_native",
        "ext": "mp4",
        "width": width,
        "height": height,
        "fps": 30.0,
        "vcodec": "avc1.4D401E",
        "acodec": "none",
        **fields,
    }


def _sound_format(format_id: str, **fields) -> dict:
    """An HLS audio format as YouTube's extractor gives it: no codec named."""
    return {
        "format_id": format_id,
        "url": f"https://stream.example/{format_id}.m3u8",
        "protocol": "m3u8_native",
        "ext": "mp4",
        "vcodec": "none",
        "quality": -1,
        **fields,
    }


P240 = _picture_format("229", 426, 240)
P360 = _picture_format("230", 640, 360)
P480 = _picture_format("231", 854, 480)
P720 = _picture_format("232", 1280, 720)
P720_60FPS = _picture_format("311", 1280, 720, fps=60.0)
P360_VP9 = _picture_format("605", 640, 360, vcodec="vp09.00.21.08")
P360_DASH = _picture_format("134", 640, 360, protocol="https")
LOW_SOUND = _sound_format("233")
HIGH_SOUND = _sound_format("234")
DASH_SOUND = _sound_format("140", protocol="https", acodec="mp4a.40.2")
COMBINED = _picture_format("18", 640, 360, protocol="https", acodec="mp4a.40.2")
COMBINED_1080 = _picture_format("96", 1920, 1080, acodec="mp4a.40.2")


@unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "needs the yt extra")
class ChooseFormatTest(unittest.TestCase):
    """What the real yt-dlp picks from an offer, its extractor's fetch stubbed."""

    def setUp(self):
        home = tempfile.mkdtemp()
        env = {"HOME": home, "XDG_CONFIG_HOME": home, "XDG_CACHE_HOME": home}
        self.enterContext(mock.patch.dict(os.environ, env))

    def _choose(self, *formats: dict) -> tuple[str, str | None]:
        """The (stream, sound) format ids chosen; sound None when it is in the
        stream."""
        import yt_dlp  # type: ignore[import-untyped]  # noqa: PLC0415
        from yt_dlp.extractor.youtube import YoutubeIE  # type: ignore[import-untyped]  # noqa: PLC0415

        def offer(ie, url):
            video_id = ie._match_id(url)
            return {"id": video_id, "title": "T", "formats": [dict(f) for f in formats]}

        with (
            mock.patch.object(YoutubeIE, "_real_extract", offer),
            mock.patch.object(yt_dlp.YoutubeDL, "urlopen", side_effect=AssertionError),
        ):
            media = quickcast.resolve_media_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(media.kind, "video")
        self.assertEqual(media.title, "T")

        def name(url: str) -> str:
            return url.rsplit("/", 1)[1].removesuffix(".m3u8")

        return name(media.stream_url), media.audio_url and name(media.audio_url)

    def test_the_split_360p_pair_wins_over_everything(self):
        offer = (HIGH_SOUND, P240, P360, P480, P720, COMBINED, COMBINED_1080)
        self.assertEqual(self._choose(*offer), ("230", "234"))

    def test_the_next_size_up_is_taken_where_360p_is_missing(self):
        self.assertEqual(self._choose(HIGH_SOUND, P240, P480, P720, COMBINED), ("231", "234"))
        self.assertEqual(self._choose(HIGH_SOUND, P240, P720, COMBINED), ("232", "234"))

    def test_a_split_picture_above_30_fps_loses_to_the_combined_format(self):
        self.assertEqual(self._choose(HIGH_SOUND, P720_60FPS, COMBINED), ("18", None))

    def test_only_h264_over_hls_is_split(self):
        offer = (HIGH_SOUND, DASH_SOUND, P360_VP9, P360_DASH, COMBINED)
        self.assertEqual(self._choose(*offer), ("18", None))

    def test_a_picture_with_no_hls_sound_leaves_the_combined_format(self):
        self.assertEqual(self._choose(P360, DASH_SOUND, COMBINED), ("18", None))

    def test_a_site_with_no_split_pair_gets_its_best_combined_format(self):
        self.assertEqual(self._choose(COMBINED, COMBINED_1080), ("96", None))

    def test_a_split_pair_of_another_size_plays_where_nothing_else_would(self):
        self.assertEqual(self._choose(HIGH_SOUND, P240), ("229", "234"))
        self.assertEqual(self._choose(HIGH_SOUND, P720_60FPS), ("311", "234"))
        self.assertEqual(self._choose(HIGH_SOUND, P240, COMBINED), ("18", None))

    def test_a_picture_with_no_sound_anywhere_plays_at_its_best_size(self):
        self.assertEqual(self._choose(P360, P720), ("232", None))

    def test_sizes_go_by_the_frame_the_picture_fits_in(self):
        for width, height in ((360, 640), (640, 268), (480, 360)):
            with self.subTest(size=(width, height)):
                p360 = _picture_format("230", width, height)
                self.assertEqual(self._choose(HIGH_SOUND, P240, p360, P720), ("230", "234"))

    def test_the_better_sound_in_the_original_language_is_taken(self):
        dubbed = [
            _sound_format("233-0", language="ar"),
            _sound_format("234-0", language="ar"),
            _sound_format("234-1", language="fr"),
        ]
        original = [
            _sound_format("233-2", language="en-US", language_preference=10),
            _sound_format("234-2", language="en-US", language_preference=10),
        ]
        self.assertEqual(self._choose(LOW_SOUND, HIGH_SOUND, P360), ("230", "234"))
        self.assertEqual(self._choose(*original, *dubbed, P360), ("230", "234-2"))


class ParseTimestrTest(unittest.TestCase):
    def test_bare_seconds(self):
        self.assertEqual(quickcast._parse_timestr("90"), 90.0)
        self.assertEqual(quickcast._parse_timestr("90.5"), 90.5)
        self.assertEqual(quickcast._parse_timestr("0"), 0.0)

    def test_hms_form(self):
        self.assertEqual(quickcast._parse_timestr("90s"), 90.0)
        self.assertEqual(quickcast._parse_timestr("1m30s"), 90.0)
        self.assertEqual(quickcast._parse_timestr("1h2m3s"), 3723.0)
        self.assertEqual(quickcast._parse_timestr("1h"), 3600.0)
        self.assertEqual(quickcast._parse_timestr("2m"), 120.0)
        self.assertEqual(quickcast._parse_timestr("1H30M"), 5400.0)  # case-insensitive

    def test_unparseable_returns_none(self):
        self.assertIsNone(quickcast._parse_timestr(""))
        self.assertIsNone(quickcast._parse_timestr("abc"))
        self.assertIsNone(quickcast._parse_timestr("1x2y"))


class ParseStartOffsetTest(unittest.TestCase):
    def test_t_query_param(self):
        self.assertEqual(quickcast._parse_start_offset("https://youtu.be/x?t=90"), 90.0)
        self.assertEqual(quickcast._parse_start_offset("https://youtu.be/x?t=1m30s"), 90.0)

    def test_start_query_param(self):
        self.assertEqual(quickcast._parse_start_offset("https://yt/watch?v=x&start=45"), 45.0)

    def test_t_preferred_over_start(self):
        self.assertEqual(quickcast._parse_start_offset("https://yt/x?t=10&start=45"), 10.0)

    def test_fragment_form(self):
        self.assertEqual(quickcast._parse_start_offset("http://host/clip.mp4#t=30"), 30.0)
        self.assertEqual(quickcast._parse_start_offset("http://host/clip.mp4#t=1m"), 60.0)

    def test_no_timestamp(self):
        self.assertIsNone(quickcast._parse_start_offset("https://youtu.be/x"))
        self.assertIsNone(quickcast._parse_start_offset("http://host/clip.mp4?list=foo"))

    def test_garbage_timestamp_ignored(self):
        self.assertIsNone(quickcast._parse_start_offset("https://youtu.be/x?t=soon"))


class ClassifyUrlTest(unittest.TestCase):
    def test_video_url_becomes_video(self):
        # classify_url stores the URL verbatim — resolution is deferred to
        # scene_factory.build_scene (the single, shared resolution path).
        scene = quickcast.classify_url("https://youtu.be/abc", display=None)
        self.assertEqual(scene.type, "video")
        self.assertEqual(scene.file, "https://youtu.be/abc")
        self.assertEqual(scene.display, "mhires")
        self.assertIsNone(scene.start_s)

    def test_url_timestamp_sets_start_s(self):
        # The timestamp is parsed offline at classify time (no network/dep)
        # so it rides onto the SceneCfg regardless of later resolution.
        scene = quickcast.classify_url("https://youtu.be/abc?t=1m30s", display=None)
        self.assertEqual(scene.type, "video")
        self.assertEqual(scene.start_s, 90.0)

    def test_url_fragment_timestamp_sets_start_s(self):
        scene = quickcast.classify_url("http://host/clip.mp4#t=45", display=None)
        self.assertEqual(scene.start_s, 45.0)

    def test_audio_url_not_rejected_at_classify_time(self):
        # Audio rejection now lives in build_scene (via resolve_video_url), so
        # classify_url no longer raises — it just wraps the URL.
        scene = quickcast.classify_url("http://host/song.mp3", display=None)
        self.assertEqual(scene.type, "video")
        self.assertEqual(scene.file, "http://host/song.mp3")

    def test_build_config_routes_url(self):
        cfg = quickcast.build_config(_parse(["http://host/clip.mp4"]))
        self.assertEqual(cfg.scenes[0].type, "video")
        self.assertEqual(cfg.scenes[0].file, "http://host/clip.mp4")


class UrlNeedsYtdlpTest(unittest.TestCase):
    def test_direct_media_url_does_not_need_ytdlp(self):
        self.assertFalse(quickcast.url_needs_ytdlp("http://host/clip.mp4"))
        self.assertFalse(quickcast.url_needs_ytdlp("http://host/song.mp3?x=1"))

    def test_page_url_needs_ytdlp(self):
        self.assertTrue(quickcast.url_needs_ytdlp("https://youtu.be/abc?t=90"))
        self.assertTrue(quickcast.url_needs_ytdlp("https://example.com/watch?v=x"))


class ResolveVideoUrlTest(unittest.TestCase):
    """The shared resolver used by both quick playback and scene_factory.build_scene."""

    def tearDown(self):
        sys.modules.pop("yt_dlp", None)

    def _install_fake_ytdlp(self, info: dict):
        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):  # noqa: ARG002
                return info

        mod = types.ModuleType("yt_dlp")
        mod.YoutubeDL = FakeYDL  # type: ignore[attr-defined]
        sys.modules["yt_dlp"] = mod

    def test_direct_video_url_passthrough_with_timestamp(self):
        url = "http://host/clip.mp4?t=2m"
        self.assertEqual(
            quickcast.resolve_video_url(url), quickcast.ResolvedMedia(url, "video", start_s=120.0)
        )

    def test_ytdlp_video_returns_stream_offset_title(self):
        self._install_fake_ytdlp({"url": "http://stream/v.m3u8", "vcodec": "h264", "title": "Cool"})
        self.assertEqual(
            quickcast.resolve_video_url("https://youtu.be/abc?t=30"),
            quickcast.ResolvedMedia("http://stream/v.m3u8", "video", title="Cool", start_s=30.0),
        )

    def test_ytdlp_video_carries_uploader_and_license(self):
        self._install_fake_ytdlp(
            {
                "url": "http://stream/v.m3u8",
                "vcodec": "h264",
                "title": "Cool",
                "uploader": "Some Channel",
                "license": "CC BY",
                "webpage_url": "https://youtu.be/abc",
            }
        )
        resolved = quickcast.resolve_video_url("https://youtu.be/abc")
        self.assertEqual(resolved.uploader, "Some Channel")
        self.assertEqual(resolved.license, "CC BY")
        self.assertEqual(resolved.webpage_url, "https://youtu.be/abc")

    def test_audio_only_raises(self):
        with self.assertRaises(ValueError) as cm:
            quickcast.resolve_video_url("http://host/song.mp3")
        self.assertIn("audio", str(cm.exception))


class ResolveFileSpecUrlTest(unittest.TestCase):
    """The URL passthrough added to resolve_file_spec — URLs skip the
    extension/glob/existence checks that would otherwise reject them."""

    def test_url_passthrough(self):
        url = "https://host/stream.m3u8?token=abc"
        self.assertEqual(resolve_file_spec(url, (".mp4",), label="video"), [url])

    def test_url_mixed_with_local(self):
        url = "http://host/clip.mp4"
        out = resolve_file_spec(f"{url}, also.mp4", (".mp4",), label="video")
        self.assertIn(url, out)
        self.assertIn("also.mp4", out)

    def test_existing_file_with_glob_chars_is_literal(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "clip [abc123].mp4")
            open(path, "w", encoding="utf-8").close()
            self.assertEqual(resolve_file_spec(path, (".mp4",), label="video"), [path])


class ResolveConfigsDispatchTest(unittest.TestCase):
    """cli._resolve_configs routes positional MEDIA to the quick-playback
    builder and rejects the inputs + --config conflict, with no disk/hardware."""

    def test_positional_media_builds_single_system(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("C64CAST_URL", None)
            loaded, cfgs = _resolve_configs(_parse(["a.mp4", "b.sid"]))
        self.assertFalse(loaded.is_ensemble)
        self.assertEqual(loaded.names, ["cast"])
        self.assertEqual(loaded.paths, [None])
        self.assertEqual(len(cfgs), 1)
        self.assertEqual([s.type for s in cfgs[0].scenes], ["video", "waveform"])

    def test_inputs_with_config_is_rejected(self):
        from c64cast.app.cli import _CliUsageError

        with self.assertRaises(_CliUsageError):
            _resolve_configs(_parse(["--config", "some.toml", "a.mp4"]))


def _write_ensemble_master(tmp: str) -> str:
    """Two-system ensemble (master + one TOML per system) for the
    per-system-flag guard tests below."""
    master_path = os.path.join(tmp, "master.toml")
    with open(master_path, "w", encoding="utf-8") as f:
        f.write(
            "[ensemble]\n"
            "systems = [\n"
            '    { name = "left", config = "left.toml" },\n'
            '    { name = "right", config = "right.toml" },\n'
            "]\n"
        )
    for name, host in (("left", "left.lan"), ("right", "right.lan")):
        with open(os.path.join(tmp, f"{name}.toml"), "w", encoding="utf-8") as f:
            f.write(f'[ultimate64]\nurl = "http://{host}"\n')
    return master_path


class ResolveConfigsEnsembleGuardTest(unittest.TestCase):
    """`_PER_SYSTEM_CLI_FLAGS`: `-u`/`-d` pick one system's hardware, so
    ensemble mode (per-system TOML identity) must refuse them rather than
    letting a CLI target silently overwrite system 0's connection — the
    guard `_resolve_configs` skips `apply_to_config` in ensemble mode on the
    strength of."""

    def test_url_flag_rejected_in_ensemble_mode(self):
        from c64cast.app.config import ConfigError

        with tempfile.TemporaryDirectory() as tmp:
            master_path = _write_ensemble_master(tmp)
            with self.assertLogs("c64cast.app.config", level="INFO"):
                with self.assertRaises(ConfigError) as cm:
                    _resolve_configs(_parse(["--config", master_path, "-u", "u64://1.2.3.4"]))
        self.assertIn("--url", str(cm.exception))

    def test_no_flag_ensemble_keeps_each_systems_own_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            master_path = _write_ensemble_master(tmp)
            with self.assertLogs("c64cast.app.config", level="INFO"):
                loaded, cfgs = _resolve_configs(_parse(["--config", master_path]))
        self.assertTrue(loaded.is_ensemble)
        self.assertEqual(cfgs[0].ultimate64.url, "http://left.lan")
        self.assertEqual(cfgs[1].ultimate64.url, "http://right.lan")


if __name__ == "__main__":
    unittest.main()
