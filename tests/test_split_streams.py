"""A video served as separate picture and sound streams, played as one: real
PyAV reading locally generated HLS over a loopback server."""

from __future__ import annotations

import contextlib
import http.server
import logging
import os
import tempfile
import threading
import time
import unittest
import wave
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from unittest import mock

import numpy as np
from _fakes import mock_backend, quiet_logging

from c64cast.app.config import ColorCfg
from c64cast.app.quickcast import ResolvedMedia
from c64cast.audio.audio_source import AudioFileSource
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.scenes import scenes
from c64cast.scenes.scenes import VideoScene
from c64cast.video.palette import FrameSampler
from c64cast.video.video import (
    AVFileSource,
    DecodeTarget,
    ensure_pyav,
    open_split_streams,
    prescan_source_color,
    scan_video_samples,
    split_stream_playlist,
)

SECONDS = 6
FPS = 25
SOURCE_RATE = 48000
SINK_RATE = 8000
SIGNATURE = "SIGNEDSECRET"
BEEP_S = 4.0


def _mux_hls(path: Path, fill: Callable) -> None:
    import av

    container = av.open(
        str(path),
        "w",
        format="hls",
        options={
            "hls_time": "1",
            "hls_playlist_type": "vod",
            "hls_segment_filename": str(path.with_name(path.stem + "%d.ts")),
        },
    )
    try:
        stream = fill(container)
        for packet in stream.encode():
            container.mux(packet)
    finally:
        container.close()


def _picture(container):
    """One gray per second, so a frame's level says when it was taken."""
    import av

    stream = container.add_stream("mpeg2video", rate=FPS)
    stream.codec_context.width, stream.codec_context.height = 64, 64
    stream.codec_context.pix_fmt = "yuv420p"
    stream.codec_context.gop_size = FPS
    for n in range(SECONDS * FPS):
        img = np.full((64, 64, 3), 20 + 40 * (n // FPS), dtype=np.uint8)
        for packet in stream.encode(av.VideoFrame.from_ndarray(img, "rgb24")):
            container.mux(packet)
    return stream


def _sound(container):
    """Quiet until BEEP_S, then loud."""
    import av

    stream = container.add_stream("aac", rate=SOURCE_RATE)
    stream.codec_context.layout = "mono"
    t = np.arange(SECONDS * SOURCE_RATE) / SOURCE_RATE
    level = np.where(t < BEEP_S, 0.01, 0.3)
    tone = (np.sin(2 * np.pi * 440 * t) * level).astype(np.float32).reshape(1, -1)
    frame = av.AudioFrame.from_ndarray(tone, format="fltp", layout="mono")
    frame.sample_rate = SOURCE_RATE
    frame.pts = 0
    for packet in stream.encode(frame):
        container.mux(packet)
    return stream


class _HlsHandler(http.server.BaseHTTPRequestHandler):
    server: _HlsServer

    def log_message(self, format, *args):  # noqa: A002, ARG002
        pass

    def do_GET(self):  # noqa: N802
        name = os.path.basename(self.path.partition("?")[0])
        self.server.hits[name] += 1
        fault = self.server.faults.get(name)
        if fault == "stall":
            self.server.released.wait(20.0)
            return
        if fault == "refuse" or (isinstance(fault, int) and self.server.hits[name] <= fault):
            self.send_response(403 if fault == "refuse" else 503)
            self.end_headers()
            return
        body = b"<html>" if fault == "garble" else (self.server.root / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(body)


class _HlsServer(http.server.ThreadingHTTPServer):
    def __init__(self, root: Path):
        super().__init__(("127.0.0.1", 0), _HlsHandler)
        self.root = root
        self.hits: Counter[str] = Counter()
        self.faults: Mapping[str, str | int] = {}
        self.released = threading.Event()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/sig/{SIGNATURE}/{name}"


class PlaylistTest(unittest.TestCase):
    def test_it_names_one_picture_stream_and_its_sound(self):
        lines = split_stream_playlist("https://cdn/v.m3u8", "https://cdn/a.m3u8").splitlines()
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertIn('URI="https://cdn/a.m3u8"', lines[1])
        self.assertTrue(lines[2].startswith("#EXT-X-STREAM-INF:"))
        self.assertEqual(lines[3:], ["https://cdn/v.m3u8"])


@unittest.skipUnless(ensure_pyav(), "PyAV (video extra) not installed")
class SplitStreamTest(unittest.TestCase):
    root: Path

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        _mux_hls(cls.root / "v.m3u8", _picture)
        _mux_hls(cls.root / "a.m3u8", _sound)

    def setUp(self):
        self.server = _HlsServer(self.root)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.released.set)
        self.video = self.server.url("v.m3u8")
        self.audio = self.server.url("a.m3u8")

    def _source(self, **kwargs) -> AVFileSource:
        kwargs.setdefault("scan_audio_peak", False)
        src = AVFileSource(self.video, SINK_RATE, audio_url=self.audio, **kwargs)
        self.addCleanup(src.close)
        return src

    def _play(self, src: AVFileSource) -> tuple[np.ndarray, list[tuple[float, float]]]:
        """Everything `src` sends its sink, and each picture's (time, level)."""
        heard: list[np.ndarray] = []
        shown: list[tuple[float, float]] = []
        src.start(lambda samples: heard.append(samples.copy()))
        deadline = time.monotonic() + 20.0
        while not src.demux_ended and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(src.demux_ended, "the demuxer never reached the end")
        while (pts := src.next_frame_pts) is not None:
            img = src.current_frame(pts)
            if img is not None:
                shown.append((pts, float(img.mean())))
            with src._lock:
                del src._video_buf[:1]
        return np.concatenate([np.zeros(0, np.int16), *heard]), shown


class PlaysAsOneTest(SplitStreamTest):
    def setUp(self):
        super().setUp()
        self.enterContext(quiet_logging())

    def test_the_picture_and_the_sound_both_arrive_whole_and_in_step(self):
        sound, pictures = self._play(self._source())
        self.assertAlmostEqual(sound.size / SINK_RATE, SECONDS, delta=0.1)
        self.assertEqual(len(pictures), SECONDS * FPS)
        beep_s = int(np.argmax(np.abs(sound.astype(int)) > 3000)) / SINK_RATE
        self.assertAlmostEqual(beep_s, BEEP_S, delta=0.1)
        cut_s = next(pts for pts, level in pictures if level > 20 + 40 * BEEP_S - 10)
        self.assertAlmostEqual(cut_s, beep_s, delta=0.1)

    def test_playback_starts_and_loops_where_it_is_told_to(self):
        src = self._source(start_s=2.0)
        _, pictures = self._play(src)
        self.assertAlmostEqual(pictures[0][1], 100.0, delta=8.0)
        src.request_seek(5.0)
        while (landed := src.next_frame_pts) is None:
            time.sleep(0.005)
        self.assertAlmostEqual(landed, 5.0, delta=0.05)
        frame = src.current_frame(landed)
        assert frame is not None
        self.assertAlmostEqual(float(frame.mean()), 220.0, delta=8.0)

    def test_the_peak_scan_reads_no_picture(self):
        open_split_streams(self.video, self.audio).close()
        probing = Counter(self.server.hits)
        self.server.hits.clear()
        src = self._source(scan_audio_peak=True)
        pictures = {n: c for n, c in self.server.hits.items() if n.startswith("v")}
        self.assertEqual(pictures, {n: c for n, c in probing.items() if n.startswith("v")})
        self.assertEqual({n for n in self.server.hits if n.startswith("a")}, self._files("a"))
        self.assertAlmostEqual(src.audio_gain, 0.9 / 0.3, delta=0.4)

    def test_the_peak_scan_reports_how_far_through_the_sound_it_is(self):
        for start_s in (0.0, 3.0):
            with self.subTest(start_s=start_s):
                seen: list[float] = []
                self._source(scan_audio_peak=True, start_s=start_s, on_scan_progress=seen.append)
                self.assertEqual(seen[0], 0.0)
                self.assertEqual(seen, sorted(seen))
                self.assertAlmostEqual(seen[-1], 1.0, delta=0.05)
                self.assertLess(max(np.diff(seen)), 0.05)

    def test_the_peak_survives_a_length_that_gives_no_fraction(self):
        source = self._source(scan_audio_peak=True)
        peak = source._scan_audio_peak()
        self.assertGreater(peak, 0)
        for length_s in (None, 0.0):
            with (
                self.subTest(length_s=length_s),
                mock.patch("c64cast.video.video._source_duration_s", return_value=length_s),
                mock.patch("c64cast.video.video._is_local_file", return_value=True),
            ):
                self.assertEqual(source._scan_audio_peak(), peak)

    def test_a_pre_scan_its_budget_cuts_short_reports_its_end(self):
        seen: list[float] = []
        scan_video_samples(self.video, [FrameSampler()], on_progress=seen.append, budget_s=0.01)
        self.assertLess(len(seen), 120)
        self.assertEqual(seen[-1], 1.0)

    def test_the_setup_bar_moves_while_a_step_has_nothing_to_report(self):
        shown = [0.0]
        moved: dict[str, float] = {}

        def wait(step: str) -> None:
            before = shown[-1]
            time.sleep(0.35)
            moved[step] = shown[-1] - before

        def open_source(*args, on_scan_progress, **kwargs):
            wait("open")
            before = shown[-1]
            on_scan_progress(0.0)
            moved["opened"] = shown[-1] - before
            return mock.MagicMock()

        def prescan(*args, **kwargs):
            wait("prescan")
            return None, None

        audio = mock.MagicMock(spec=UltimateAudioSampler, effective_rate=SINK_RATE)
        scene = VideoScene(
            mock_backend(),
            audio,
            mock.MagicMock(),
            self.video,
            color=ColorCfg(force_palette=True, hardware_palette="off"),
        )
        self.addCleanup(scene.teardown)
        with (
            mock.patch.object(scenes, "make_setup_bar", return_value=mock.Mock(show=shown.append)),
            mock.patch.object(scenes, "_scene_hardware_palette", return_value=None),
            mock.patch.object(scenes, "AVFileSource", open_source),
            mock.patch.object(scenes, "prescan_source_color", prescan),
            mock.patch.object(VideoScene, "preloads_to_reu", False),
        ):
            scene.setup()
        self.assertEqual(moved.keys(), {"open", "opened", "prescan"})
        for step, distance in moved.items():
            with self.subTest(step=step):
                self.assertGreater(distance, 0.0)

    def test_the_setup_bar_moves_through_the_peak_scan(self):
        shown: list[float] = []

        def start_sampler(*, on_prefill, **_kw):
            for slices in range(1, 9):
                on_prefill(slices / 8)

        audio = mock.MagicMock(spec=UltimateAudioSampler, effective_rate=SINK_RATE)
        audio.start.side_effect = start_sampler
        scene = VideoScene(
            mock_backend(), audio, mock.MagicMock(), self.video, audio_url=self.audio
        )
        self.addCleanup(scene.teardown)
        with (
            mock.patch.object(scenes, "make_setup_bar", return_value=mock.Mock(show=shown.append)),
            mock.patch.object(scenes, "_scene_hardware_palette", return_value=None),
            mock.patch.object(VideoScene, "preloads_to_reu", False),
            mock.patch.object(AVFileSource, "start"),
        ):
            scene.setup()
        self.assertIsNone(scene.setup_failure)
        self.assertEqual(shown, sorted(shown))
        self.assertEqual(shown[-1], 1.0)
        self.assertLess(max(np.diff(shown)), 0.2)

    def test_the_color_pre_scan_reads_no_sound(self):
        fit, _ = prescan_source_color(self.video, fit_strength=1.0)
        self.assertIsNotNone(fit)
        self.assertFalse([n for n in self.server.hits if n.startswith("a")])

    def test_a_segment_that_fails_once_is_asked_for_again(self):
        self.server.faults = {"a2.ts": 1, "v3.ts": 1}
        sound, pictures = self._play(self._source())
        self.assertEqual(self.server.hits["a2.ts"], 2)
        self.assertEqual(len(pictures), SECONDS * FPS)
        self.assertGreater(np.abs(sound[int(2.2 * SINK_RATE) : int(2.8 * SINK_RATE)]).max(), 100)

    def test_a_start_or_a_seek_at_or_past_the_end_lands_on_the_last_picture(self):
        for start_s in (SECONDS, SECONDS + 60.0):
            with self.subTest(start_s=start_s):
                src = self._source(start_s=start_s, scan_audio_peak=True)
                _, pictures = self._play(src)
                self.assertAlmostEqual(pictures[-1][1], 220.0, delta=8.0)
                self.assertGreater(src.audio_gain, 1.0)
        src = self._source()
        self._play(src)
        for target_s in (src.duration_s, SECONDS + 60.0):
            with self.subTest(target_s=target_s):
                assert target_s is not None
                src.request_seek(target_s)
                deadline = time.monotonic() + 5.0
                while src.next_frame_pts is None and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertIsNotNone(src.next_frame_pts)
                self.assertTrue(src.accepts_seeks)

    def test_a_playlist_cannot_name_a_local_file(self):
        import av.error

        local = (self.root / "a.m3u8").read_text().splitlines()
        named = [f"file://{self.root}/{ln}" if ln.endswith(".ts") else ln for ln in local]
        (self.root / "local.m3u8").write_text("\n".join(named) + "\n")
        self.audio = self.server.url("local.m3u8")
        with self.assertRaises(av.error.InvalidDataError):
            self._source()

    def _files(self, prefix: str) -> set[str]:
        return {p.name for p in self.root.iterdir() if p.name.startswith(prefix)}


def _segments_from(first: int, *streams: str) -> set[str]:
    return {f"{stream}{n}.ts" for stream in streams for n in range(first, SECONDS + 1)}


#: Requests one pass makes for a failing segment before FFmpeg skips it.
TRIES_PER_PASS = 4


@mock.patch("c64cast.video.video._LOST_READ_RETRIES_S", (0.05, 0.05, 0.05))
class OutageTest(SplitStreamTest):
    def _fail(self, names: set[str], fault: str | int) -> None:
        self.server.hits.clear()
        self.server.faults = dict.fromkeys(names, fault)

    def _play_logged(self, src: AVFileSource):
        with self.assertLogs("c64cast.video.video", logging.WARNING) as logs:
            played = self._play(src)
        text = "\n".join(logs.output)
        self.assertNotIn(SIGNATURE, text)
        self.assertNotIn("crashed", text)
        return *played, text

    def test_playback_goes_on_from_where_an_outage_cut_it(self):
        for lost in ("v", "a", "va"):
            with self.subTest(lost=lost):
                src = self._source(scan_audio_peak=True)
                self._fail(_segments_from(3, *lost), 2 * TRIES_PER_PASS)
                sound, pictures, log_text = self._play_logged(src)
                self.assertEqual(log_text.count("asking for them again"), 2)
                self.assertEqual(len(pictures), SECONDS * FPS)
                stamps = [pts for pts, _ in pictures]
                self.assertEqual(stamps, sorted(set(stamps)))
                self.assertAlmostEqual(sound.size / SINK_RATE, SECONDS, delta=0.1)
                beep_s = int(np.argmax(np.abs(sound.astype(int)) > 6000)) / SINK_RATE
                self.assertAlmostEqual(beep_s, BEEP_S, delta=0.1)
                self.assertGreater(np.abs(sound[int(4.5 * SINK_RATE) : -SINK_RATE]).max(), 6000)

    def test_a_lost_picture_is_asked_for_before_the_sound_plays_on_without_it(self):
        src = self._source()
        self._fail(_segments_from(1, "v"), TRIES_PER_PASS)
        retry = src._retry_lost_read
        fed_s: list[float | None] = []

        def note_then_retry() -> None:
            fed_s.append(src._audio_fed_s)
            retry()

        with mock.patch.object(src, "_retry_lost_read", note_then_retry):
            _, pictures, _ = self._play_logged(src)
        self.assertEqual(len(pictures), SECONDS * FPS)
        assert fed_s[0] is not None
        self.assertLess(fed_s[0], 4.0)

    def test_a_live_stream_is_not_held_to_an_end(self):
        for name in ("v", "a"):
            text = (self.root / f"{name}.m3u8").read_text()
            text = text.replace("#EXT-X-PLAYLIST-TYPE:VOD\n", "").replace("#EXT-X-ENDLIST\n", "")
            (self.root / f"live-{name}.m3u8").write_text(text)
        self.video = self.server.url("live-v.m3u8")
        self.audio = self.server.url("live-a.m3u8")
        src = self._source()
        self.assertIsNone(src.duration_s)
        self.assertIsNotNone(src.a_stream)

    def test_a_scan_outlives_a_last_segment_that_never_comes(self):
        """FFmpeg aborts the interpreter where this regresses."""
        src = self._source()
        self._fail(_segments_from(3, "v", "a"), "refuse")
        self.assertGreater(src._scan_audio_peak(), 0)
        fit, _ = prescan_source_color(self.video, fit_strength=1.0)
        self.assertIsNotNone(fit)

    def test_a_scan_asks_again_for_a_segment_that_fails_once(self):
        src = self._source()
        self._fail({"a5.ts"}, 1)
        src._scan_audio_peak()
        self.assertEqual(self.server.hits["a5.ts"], 2)

    def test_a_loss_that_never_clears_ends_playback_and_names_expiry(self):
        src = self._source()
        self._fail(_segments_from(3, "v", "a"), "refuse")
        _, pictures, log_text = self._play_logged(src)
        self.assertEqual(len(pictures), 3 * FPS)
        self.assertEqual(log_text.count("asking for them again"), 3)
        self.assertIn("expired signature", log_text)

    def test_what_follows_a_segment_that_never_comes_still_plays(self):
        for lost in ("v", "a", "va"):
            with self.subTest(lost=lost):
                src = self._source(scan_audio_peak=True)
                self._fail({f"{stream}{n}.ts" for stream in lost for n in (2, 3, 4)}, "refuse")
                sound, pictures, _ = self._play_logged(src)
                missing_s = 3 if "v" in lost else 0
                self.assertEqual(len(pictures), (SECONDS - missing_s) * FPS)
                self.assertAlmostEqual(pictures[-1][1], 220.0, delta=8.0)
                self.assertGreater(np.abs(sound[-SINK_RATE // 2 :]).max(), 6000)

    def test_a_seek_ends_the_wait_for_lost_segments(self):
        src = self._source()
        self._fail(_segments_from(3, "v", "a"), "refuse")
        with (
            mock.patch("c64cast.video.video._LOST_READ_RETRIES_S", (30.0,)),
            self.assertLogs("c64cast.video.video", logging.WARNING) as logs,
        ):
            src.start(lambda samples: None)
            deadline = time.monotonic() + 5.0
            while not logs.output and time.monotonic() < deadline:
                time.sleep(0.005)
            self.server.faults = {}
            src.request_seek(5.0)
            while not src.demux_ended and time.monotonic() < deadline:
                time.sleep(0.005)
        self.assertTrue(src.demux_ended)
        landed = src.next_frame_pts
        assert landed is not None
        self.assertAlmostEqual(landed, 5.0, delta=0.05)

    def _stamps_after_seek(self, src: AVFileSource, target_s: float) -> list[float]:
        src.request_seek(target_s)
        deadline = time.monotonic() + 10.0
        while (src.seek_pending or not src.demux_ended) and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(src.demux_ended, "the demuxer never reached the end")
        with src._lock:
            return [pts for pts, _ in src._video_buf]

    def test_a_seek_back_after_an_outage_plays_every_picture_again(self):
        src = self._source()
        for replay in range(2):
            with self.subTest(replay=replay):
                self._fail(_segments_from(3, "v"), TRIES_PER_PASS)
                with self.assertLogs("c64cast.video.video", logging.WARNING) as logs:
                    if replay:
                        stamps = self._stamps_after_seek(src, 1.0)
                    else:
                        stamps = [pts for pts, _ in self._play(src)[1]]
                self.assertIn("asking for them again", "\n".join(logs.output))
                self.assertEqual(len(stamps), (SECONDS - replay) * FPS)
        stamps = self._stamps_after_seek(src, 1.0)
        self.assertEqual(len(stamps), (SECONDS - 1) * FPS)
        self.assertAlmostEqual(stamps[0], 1.0, delta=0.05)

    def test_a_seek_ahead_is_not_a_loss(self):
        src = self._source(max_video_buffer=5)
        with self.assertNoLogs("c64cast.video.video", logging.WARNING):
            src.start(lambda samples: None)
            deadline = time.monotonic() + 10.0
            while src.next_frame_pts is None and time.monotonic() < deadline:
                time.sleep(0.005)
            src.request_seek(4.0)
            while src.next_frame_pts is None and time.monotonic() < deadline:
                time.sleep(0.005)
        landed = src.next_frame_pts
        assert landed is not None
        self.assertAlmostEqual(landed, 4.0, delta=0.05)

    def test_a_sound_shorter_than_its_picture_is_not_a_loss(self):
        lines = (self.root / "a.m3u8").read_text().splitlines()
        end = next(n for n, line in enumerate(lines) if line == "a2.ts") + 1
        (self.root / "short.m3u8").write_text("\n".join([*lines[:end], "#EXT-X-ENDLIST"]) + "\n")
        self.audio = self.server.url("short.m3u8")
        with self.assertNoLogs("c64cast.video.video", logging.WARNING):
            _, pictures = self._play(self._source(scan_audio_peak=True))
        self.assertEqual(len(pictures), SECONDS * FPS)


class RefusalTest(SplitStreamTest):
    def test_a_refused_stream_fails_the_open_and_names_expiry_but_no_url(self):
        for refused in ("a.m3u8", "v.m3u8"):
            with self.subTest(refused=refused):
                self.server.faults = {refused: "refuse"}
                with self.assertRaisesRegex(RuntimeError, "expired signature") as cm:
                    self._source()
                self.assertNotIn(SIGNATURE, str(cm.exception))

    def test_a_server_that_goes_silent_on_one_stream_ends_playback(self):
        self.server.faults = {"v3.ts": "stall"}
        with (
            mock.patch("c64cast.video.video._REMOTE_READ_TIMEOUT_S", 0.5),
            self.assertLogs("c64cast.video.video", logging.ERROR) as logs,
        ):
            src = self._source()
            src.start(lambda samples: None)
            deadline = time.monotonic() + 5.0
            while not src.demux_ended and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(src.demux_ended, "still reading a server that stopped answering")
        self.assertIn("did not answer", "\n".join(logs.output))
        self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def test_a_scene_that_cannot_open_its_streams_reports_no_signature(self):
        garbled = {"v.m3u8": "garble", "a.m3u8": "garble"}
        for faults, audio_url in (
            (garbled, None),
            (garbled, self.audio),
            ({"a.m3u8": "refuse"}, self.audio),
        ):
            with self.subTest(faults=faults, audio_url=audio_url):
                self.server.faults = faults
                scene = VideoScene(
                    mock_backend(),
                    None,
                    mock.MagicMock(),
                    self.video,
                    audio_url=audio_url,
                    setup_progress=False,
                )
                with self.assertLogs("c64cast.scenes.scenes", logging.ERROR) as logs:
                    scene.setup()
                self.assertIn("failed to open", scene.setup_failure or "")
                self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def test_a_scene_denied_its_streams_reports_no_signature(self):
        import av.error

        scene = VideoScene(mock_backend(), None, mock.MagicMock(), self.video, setup_progress=False)
        denied = av.error.PermissionError(1, "Operation not permitted", self.video)
        with (
            mock.patch.object(scenes, "AVFileSource", side_effect=denied),
            self.assertLogs("c64cast.scenes.scenes", logging.ERROR) as logs,
        ):
            scene.setup()
        self.assertIn("permission denied", scene.setup_failure or "")
        self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def test_saved_loops_are_found_again_under_a_newly_signed_url(self):
        data_dir = {"C64CAST_DATA_DIR": tempfile.mkdtemp()}
        self.enterContext(mock.patch.dict(os.environ, data_dir))
        stores = []
        for signed in (self.video, self.video.replace(SIGNATURE, "RESIGNED")):
            scene = VideoScene(mock_backend(), None, mock.MagicMock(), signed, setup_progress=False)
            scene.source_info = ResolvedMedia(
                signed, "video", webpage_url="https://www.youtube.com/watch?v=abc"
            )
            self.addCleanup(scene.teardown)
            with mock.patch.object(scenes, "AVFileSource"):
                scene.setup()
            assert scene.transport.loop_store is not None
            stores.append(scene.transport.loop_store)
        stores[0].save(1, 2.0, 3.0)
        self.assertEqual(stores[1].load(), {"1": {"a": 2.0, "b": 3.0}})

    def test_a_failed_peak_scan_logs_no_signature(self):
        src = self._source()
        for fault in ("refuse", "garble"):
            with self.subTest(fault=fault):
                self.server.faults = {"a.m3u8": fault}
                with self.assertLogs("c64cast.video.video", logging.WARNING) as logs:
                    self.assertEqual(src._scan_audio_peak(), 0)
                self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def _muxed_url(self) -> str:
        import av

        with (
            open_split_streams(self.video, self.audio) as streams,
            av.open(str(self.root / "both.ts"), "w") as muxed,
        ):
            copies = {s.index: muxed.add_stream_from_template(s) for s in streams.streams}
            for packet in streams.demux():
                if packet.dts is not None:
                    packet.stream = copies[packet.stream.index]
                    muxed.mux(packet)
        return self.server.url("both.ts")

    def test_playing_one_signed_url_logs_no_signature(self):
        with self.assertLogs("c64cast.video.video", logging.DEBUG) as logs:
            src = AVFileSource(
                f"{self._muxed_url()}?sig={SIGNATURE}",
                SINK_RATE,
                start_s=1.0,
                tempo_scale=0.9,
                decode_target=DecodeTarget(16, 10, 1.6),
            )
            src.start(lambda samples: None)
            deadline = time.monotonic() + 10.0
            while not src.demux_ended and time.monotonic() < deadline:
                time.sleep(0.01)
            src.request_seek(2.0)
            while src.seek_pending and time.monotonic() < deadline:
                time.sleep(0.01)
            src.close()
        text = "\n".join(logs.output)
        for line in (
            "seek to start_s",
            "tempo compensation",
            "audio peak",
            "EOF",
            "decoding",
            "transport",
        ):
            self.assertIn(line, text)
        self.assertNotIn(SIGNATURE, text)

    def test_a_demux_error_logs_no_signature(self):
        import av.error

        src = self._source()
        error = av.error.HTTPForbiddenError(403, "Forbidden", self.video)
        with (
            mock.patch.object(src, "_demux_pass", side_effect=error),
            self.assertLogs("c64cast.video.video", logging.ERROR) as logs,
        ):
            src._demux_loop()
        self.assertIn("crashed", "\n".join(logs.output))
        self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def test_a_failed_color_pre_scan_logs_no_signature(self):
        for fault in ("refuse", "garble"):
            with self.subTest(fault=fault):
                self.server.faults = {"v.m3u8": fault}
                with self.assertLogs("c64cast.video.video", logging.WARNING) as logs:
                    prescan_source_color(self.video, fit_strength=1.0)
                self.assertNotIn(SIGNATURE, "\n".join(logs.output))

    def test_a_color_pre_scan_that_cannot_seek_logs_no_signature(self):
        import av.error

        error = av.error.PermissionError(1, "Operation not permitted", self.video)
        with (
            mock.patch("c64cast.video.video._seek_sample_frames", side_effect=error),
            self.assertLogs("c64cast.video.video", logging.DEBUG) as logs,
        ):
            prescan_source_color(self.video, fit_strength=1.0)
        text = "\n".join(logs.output)
        self.assertIn("using sequential decode", text)
        self.assertNotIn(SIGNATURE, text)


class SignedAudioFileTest(SplitStreamTest):
    def setUp(self):
        super().setUp()
        with wave.open(str(self.root / "tune.wav"), "wb") as tune:
            tune.setnchannels(1)
            tune.setsampwidth(2)
            tune.setframerate(SINK_RATE)
            tune.writeframes(bytes(SINK_RATE))
        sink = mock.MagicMock(
            spec=UltimateAudioSampler,
            is_sampler=True,
            sample_rate=SINK_RATE,
            effective_rate=SINK_RATE,
            content_lag_seconds=0.0,
        )
        sink.position_seconds.return_value = 0.0
        sink.push_samples.side_effect = lambda samples: samples.size
        url = f"{self.server.url('tune.wav')}?sig={SIGNATURE}"
        self.source = AudioFileSource(sink, url, reactive=False)

    def _logged(self, act: Callable[[], None], level: int) -> str:
        with self.assertLogs("c64cast.audio.audio_source", level) as logs:
            act()
        text = "\n".join(logs.output)
        self.assertIn("tune.wav", text)
        self.assertNotIn(SIGNATURE, text)
        return text

    def test_playing_it_logs_no_signature(self):
        def play() -> None:
            self.source.setup()
            thread = self.source._thread
            assert thread is not None
            thread.join(10.0)
            self.source.teardown()

        self.assertIn("reached end of track", self._logged(play, logging.INFO))

    def test_a_refused_probe_shows_no_signature(self):
        self.server.faults = {"tune.wav": "refuse"}

        def probe() -> None:
            with self.assertRaises(ValueError) as cm:
                self.source._pick_and_probe()
            self.assertNotIn(SIGNATURE, str(cm.exception))

        self._logged(probe, logging.WARNING)

    def test_a_refused_or_failed_decode_logs_no_signature(self):
        import av.error

        self.source._pick_and_probe()
        self.server.faults = {"tune.wav": "refuse"}
        self.assertIn("could not open", self._logged(self.source._decode_loop, logging.ERROR))
        self.server.faults = {}
        error = av.error.HTTPForbiddenError(403, "Forbidden", self.source._path)
        with mock.patch.object(self.source, "_push_frame", side_effect=error):
            self.assertIn("decode of", self._logged(self.source._decode_loop, logging.ERROR))


if __name__ == "__main__":
    unittest.main()
