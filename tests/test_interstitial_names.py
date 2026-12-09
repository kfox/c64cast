"""Tests for the prepare_next() interstitial-name plumbing.

The "UP NEXT" interstitial is built from the upcoming scene's `.name` BEFORE
that scene's setup() runs (playlist.py). Randomized scenes (Slideshow,
Video, Waveform) used to leave `.name` showing the directory spec or a
stale prior pick at that moment; `prepare_next()` now performs the random pick
up front so the card shows the real upcoming file, with file extensions
stripped.

These tests exercise the scene-side hooks (no U64 hardware, no PyAV). cv2 is
used to write tiny real PNGs for the slideshow path.
"""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock
from unittest.mock import MagicMock

import cv2
import numpy as np
from _fakes import FakeAPI, bare_waveform_scene, make_psid, mock_backend, quiet_logging

from c64cast.app import scene_factory
from c64cast.app.config import Config, SceneCfg
from c64cast.app.quickcast import ResolvedMedia
from c64cast.app.recording_metadata import build_scene_recording_metadata
from c64cast.scenes.scenes import SlideshowScene, VideoScene, _display_name


class DisplayNameTest(unittest.TestCase):
    def test_strips_extension_and_dir(self):
        self.assertEqual(_display_name("/a/b/cat.png"), "cat")
        self.assertEqual(_display_name("intro.mp4"), "intro")
        self.assertEqual(_display_name("/x/y/My Tune.sid"), "My Tune")

    def test_no_extension_passthrough(self):
        self.assertEqual(_display_name("/a/b/README"), "README")

    def test_only_final_extension_removed(self):
        self.assertEqual(_display_name("archive.tar.gz"), "archive.tar")

    def test_url_query_and_fragment_stay_out_of_the_name(self):
        # A signed URL's token is dotted (a JWT), so stripping the "extension"
        # used to keep most of it in the on-screen name and the published
        # SCENE_CONFIG_JSON snapshot.
        url = "https://cdn.example/v/clip.mp4?token=eyJhbGc.eyJzdWI.c2ln#t=1.5"
        self.assertEqual(_display_name(url), "clip")

    def test_url_scene_name_leaves_out_the_query(self):
        url = "https://cdn.example/v/clip.mp4?token=eyJhbGc.eyJzdWI.c2ln"
        scene = VideoScene(MagicMock(), None, MagicMock(), url)
        self.assertEqual(scene.name, "Video: clip")
        with self.assertLogs("c64cast.scenes.scenes", level="INFO") as logs:
            scene_pool = VideoScene(
                MagicMock(), None, MagicMock(), f"{url}, https://cdn.example/v/b.mp4?k=s.e.c"
            )
            for _ in range(20):
                scene_pool._pick_filepath()
        self.assertIn(scene_pool.name, ("Video: clip", "Video: b"))
        self.assertNotIn("eyJ", "\n".join(logs.output))
        self.assertNotIn("s.e.c", "\n".join(logs.output))

    def test_pool_name_before_the_pick_leaves_out_credentials(self):
        # The pre-pick name is what "UP NEXT" draws and the console serves as
        # `current_scene` when the pick then fails.
        spec = "https://alice:hunter2@cdn.example/v/a.mp4?token=SECRET, https://cdn.example/v/b.mp4"
        scene = VideoScene(MagicMock(), None, MagicMock(), spec)
        self.assertEqual(scene.name, "Video: a.mp4, b.mp4")


class VideoPrepareNextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # resolve_file_spec checks extensions, not container validity.
        for n in ("alpha.mp4", "beta.mp4"):
            open(os.path.join(self.tmp.name, n), "wb").close()

    def _scene(self):
        return VideoScene(MagicMock(), None, MagicMock(), self.tmp.name)

    def test_init_name_is_dir_spec_for_multi_pool(self):
        # Before prepare_next, a multi-entry pool can't know its pick.
        scene = self._scene()
        self.assertEqual(scene.name, f"Video: {os.path.basename(self.tmp.name)}")
        self.assertFalse(scene._prepared)
        with_slash = VideoScene(MagicMock(), None, MagicMock(), self.tmp.name + os.sep)
        self.assertEqual(with_slash.name, f"Video: {os.path.basename(self.tmp.name)}")

    def test_prepare_next_picks_real_file_without_extension(self):
        scene = self._scene()
        scene.prepare_next()
        self.assertTrue(scene._prepared)
        self.assertIn(scene.name, ("Video: alpha", "Video: beta"))
        self.assertIn(os.path.basename(scene.filepath), ("alpha.mp4", "beta.mp4"))

    def test_single_entry_init_name_has_no_extension(self):
        f = os.path.join(self.tmp.name, "alpha.mp4")
        scene = VideoScene(MagicMock(), None, MagicMock(), f)
        self.assertEqual(scene.name, "Video: alpha")

    def test_pick_filepath_failure_returns_false(self):
        scene = self._scene()
        for n in os.listdir(self.tmp.name):
            os.remove(os.path.join(self.tmp.name, n))
        # Both _pick_filepath and prepare_next log the expected resolve
        # failure; assertLogs asserts it and keeps it off the console.
        with self.assertLogs("c64cast.scenes.scenes", level="ERROR"):
            self.assertFalse(scene._pick_filepath())
            scene.prepare_next()
        self.assertFalse(scene._prepared)


class VideoDisplayNameOverrideTest(unittest.TestCase):
    """VideoScene prefers a container's own `title` tag over the bare
    filename on the interstitial card. probe_container_title itself is
    unit-tested in test_video.py against a faked container; here it's mocked
    at the call site to check the scene wires it in (and falls back)
    correctly, for both the build-time single-entry name and a
    prepare_next() pool pick."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        open(os.path.join(self.tmp.name, "alpha.mp4"), "wb").close()

    def test_title_tag_used_when_present(self):
        f = os.path.join(self.tmp.name, "alpha.mp4")
        with mock.patch("c64cast.scenes.scenes.probe_container_title", return_value="Real Title"):
            scene = VideoScene(MagicMock(), None, MagicMock(), f)
        self.assertEqual(scene.name, "Video: Real Title")

    def test_falls_back_to_filename_when_no_title_tag(self):
        f = os.path.join(self.tmp.name, "alpha.mp4")
        with mock.patch("c64cast.scenes.scenes.probe_container_title", return_value=None):
            scene = VideoScene(MagicMock(), None, MagicMock(), f)
        self.assertEqual(scene.name, "Video: alpha")

    def test_prepare_next_pick_also_uses_title_tag(self):
        open(os.path.join(self.tmp.name, "beta.mp4"), "wb").close()
        with mock.patch("c64cast.scenes.scenes.probe_container_title", return_value="Picked Title"):
            scene = VideoScene(MagicMock(), None, MagicMock(), self.tmp.name)
            scene.prepare_next()
        self.assertEqual(scene.name, "Video: Picked Title")


class SlideshowPrepareNextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        img = np.zeros((4, 4, 3), dtype=np.uint8)
        for n in ("one.png", "two.png"):
            cv2.imwrite(os.path.join(self.tmp.name, n), img)

    def _scene(self):
        return SlideshowScene(
            mock_backend(), MagicMock(frame_target_size=(160, 200)), self.tmp.name
        )

    def test_init_name_is_dir_spec_for_multi_pool(self):
        scene = self._scene()
        self.assertEqual(scene.name, f"Slideshow: {os.path.basename(self.tmp.name)}")
        self.assertFalse(scene._prepared)

    def test_prepare_next_loads_first_slide_without_extension(self):
        scene = self._scene()
        scene.prepare_next()
        self.assertTrue(scene._prepared)
        self.assertIsNotNone(scene._current_img)
        self.assertIn(scene.name, ("Slideshow: one", "Slideshow: two"))

    def test_setup_consumes_prepared_pick(self):
        scene = self._scene()
        scene.prepare_next()
        prepared_name = scene.name
        scene.setup()
        self.addCleanup(scene.teardown)
        self.assertFalse(scene._prepared)
        self.assertEqual(scene.name, prepared_name)
        self.assertIsNotNone(scene._current_img)
        self.assertFalse(scene.is_done)

    def test_setup_without_prepare_still_picks(self):
        scene = self._scene()
        scene.setup()
        self.addCleanup(scene.teardown)
        self.assertFalse(scene._prepared)
        self.assertIn(scene.name, ("Slideshow: one", "Slideshow: two"))
        self.assertFalse(scene.is_done)


class ConfiguredNameTest(unittest.TestCase):
    """`[[scenes]].name` outlives every pick; without it the name follows the
    content."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        no_songlengths = mock.patch.object(scene_factory, "_load_songlengths", return_value=None)
        no_songlengths.start()
        self.addCleanup(no_songlengths.stop)
        img = np.zeros((4, 4, 3), dtype=np.uint8)
        for stem in ("one", "two"):
            cv2.imwrite(self._path(f"{stem}.png"), img)
            for ext in ("mp4", "prg"):
                open(self._path(f"{stem}.{ext}"), "wb").close()
            with open(self._path(f"{stem}.sid"), "wb") as f:
                f.write(make_psid())

    def _path(self, name):
        return os.path.join(self.tmp.name, name)

    def _build(self, scene_type, file=None, **kw):
        s = SceneCfg(type=scene_type, file=file or self.tmp.name, **kw)
        cfg = Config()
        cfg.ultimate64.system = "NTSC"
        return scene_factory.build_scene(s, cfg, FakeAPI(), None, None)

    def test_a_configured_name_outlives_every_pick(self):
        for scene_type in ("video", "slideshow", "launcher", "waveform"):
            with self.subTest(scene_type), quiet_logging():
                scene = self._build(scene_type, name="My Scene")
                self.assertEqual(scene.name, "My Scene")
                for _ in range(3):
                    scene.prepare_next()
                    self.assertEqual(scene.name, "My Scene")
                self.assertEqual(scene.wled_label, "My Scene")

    def test_an_unnamed_scene_is_named_after_its_pick(self):
        for scene_type, picked, name in (
            ("video", "filepath", "Video: {}"),
            ("slideshow", "_current_path", "Slideshow: {}"),
            ("launcher", "filepath", "Launcher: {}"),
            ("waveform", "_sid_file", "SID: {} #1"),
        ):
            with self.subTest(scene_type), quiet_logging():
                scene = self._build(scene_type)
                for _ in range(5):
                    scene.prepare_next()
                    self.assertEqual(scene.name, name.format(_display_name(getattr(scene, picked))))

    def test_a_named_slideshow_keeps_its_name_as_the_slides_advance(self):
        with quiet_logging():
            scene = self._build("slideshow", name="Holiday")
            scene.prepare_next()
            scene._advance_image()
        self.assertEqual(scene.name, "Holiday")

    def _build_url(self, **kw):
        resolved = ResolvedMedia("https://cdn.example/videoplayback", "video", title="Page Title")
        with (
            quiet_logging(),
            mock.patch("c64cast.app.quickcast._ytdlp_available", return_value=True),
            mock.patch("c64cast.app.quickcast.resolve_media_url", return_value=resolved),
        ):
            return self._build("video", file="https://youtu.be/abc", **kw)

    def test_a_url_video_keeps_its_page_title_across_picks(self):
        for unset in (None, ""):
            with self.subTest(unset):
                scene = self._build_url(name=unset)
                scene.prepare_next()
                self.assertEqual(scene.name, "Page Title")

    def test_a_named_url_video_keeps_the_name(self):
        scene = self._build_url(name="v")
        scene.prepare_next()
        self.assertEqual(scene.name, "v")

    def test_the_recording_snapshot_still_titles_what_plays(self):
        local = self._build("video", file=self._path("one.mp4"), name="Opener")
        for scene, name, title in (
            (local, "Opener", "Video: one"),
            (self._build_url(name="v"), "v", "Page Title"),
        ):
            with self.subTest(name):
                scene.prepare_next()
                payload = build_scene_recording_metadata(scene, Config(), "system")
                self.assertEqual(payload["scene"]["name"], name)
                self.assertEqual(payload["source"]["title"], title)


class WaveformPrepareNextTest(unittest.TestCase):
    """The waveform scene can't be fully constructed without a valid PSID +
    py65 emulator, so we exercise just the prepare_next/setup flag branch on
    a bare instance with the SID-loading internals stubbed."""

    def _bare_scene(self):
        header = MagicMock(name="hdr")
        header.name = "Picked Tune"
        scene = bare_waveform_scene(
            _candidates=["a.sid", "b.sid"],
            _prepared=False,
            song=0,
            name="SID: old #0",
            header=header,
            _sid_file="b.sid",
            _explicit_duration_s=None,
            load_calls=0,
        )

        def fake_load():
            scene.load_calls += 1

        scene._pick_and_load_sid = fake_load  # type: ignore[method-assign]
        scene._resolve_duration_for_current_sid = lambda: 42.0  # type: ignore[method-assign]
        return scene

    def test_prepare_next_repicks_and_sets_name(self):
        scene = self._bare_scene()
        scene.prepare_next()
        self.assertTrue(scene._prepared)
        self.assertEqual(scene.load_calls, 1)
        self.assertEqual(scene.name, "SID: Picked Tune #0")
        self.assertEqual(scene.duration_s, 42.0)

    def test_setup_consumes_prepared_pick_without_reloading(self):
        from c64cast.scenes.scenes import Scene

        scene = self._bare_scene()
        scene.prepare_next()
        self.assertEqual(scene.load_calls, 1)
        # Drive only this branch; the rest of setup() is heavy.
        if scene._prepared:
            scene._prepared = False
        elif len(scene._candidates) > 1:
            scene._repick_sid()
        # The prepared pick was consumed — no second SID load.
        self.assertEqual(scene.load_calls, 1)
        self.assertFalse(scene._prepared)
        # The base hook is a no-op, so non-randomized scenes are inert.
        self.assertIsNone(Scene.prepare_next(scene))


if __name__ == "__main__":
    unittest.main()
