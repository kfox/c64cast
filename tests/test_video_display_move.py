"""What a video keeps right when its scene goes on in another display mode: the
size it decodes pictures to, the ones already waiting included, and the tempo
its sound is compressed by."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from typing import Any, cast
from unittest import mock

import cv2
import numpy as np
from _fakes import mock_backend, quiet_logging, wait_for
from test_generative import _write_av_clip, frame_index
from test_video import (
    _aligned_stub,
    _freeze_time,
    _make_demux_source_stub,
    _make_video_scene_stub,
    _StubSource,
)

from c64cast.app.config import AudioCfg
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_source import MicAudioSource, SidFileAudioSource
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.hw.backend import DacPacing
from c64cast.hw.c64 import DEFAULT_DAC_SAMPLE_RATE
from c64cast.scenes import scenes
from c64cast.scenes.scenes import SlideshowScene, SourceScene
from c64cast.video import video as video_mod
from c64cast.video.modes import MCMDisplayMode, MultiHiresDisplayMode, PETSCIIDisplayMode
from c64cast.video.palette_shots import PaletteShotTracker
from c64cast.video.shots import ShotTracker
from c64cast.video.video import AVFileSource, DecodeTarget, ensure_pyav

FPS = 30
RATE = 8000
COARSE = DecodeTarget(8, 8, 1.0)  # decodes the 64x64 clip to 16x16
FULL = DecodeTarget(64, 64, 1.0)  # decodes it as it is


class _Sink:
    """Takes samples up to ``limit``, then holds the demuxer until `open`."""

    def __init__(self, limit: int) -> None:
        self.taken = 0
        self.ended = threading.Event()
        self._limit = limit
        self._open = threading.Event()

    def push(self, samples: np.ndarray) -> None:
        if self.taken >= self._limit:
            self._open.wait(30.0)
        self.taken += samples.size

    @property
    def full(self) -> bool:
        return self.taken >= self._limit

    def open(self) -> None:
        self._open.set()


class _ClipTest(unittest.TestCase):
    SECONDS = 4.0

    def setUp(self) -> None:
        if not ensure_pyav():
            self.skipTest("PyAV (video extra) not installed")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clip = f"{tmp.name}/clip.mkv"
        _write_av_clip(self.clip, self.SECONDS, fps=FPS, rate=RATE, gop=45, ramp=True, chunk_s=0.05)

    def _open(self, **kwargs: Any) -> AVFileSource:
        with quiet_logging():
            src = AVFileSource(self.clip, RATE, scan_audio_peak=False, **kwargs)
        self.addCleanup(src.close)
        return src


class BufferRefreshTest(_ClipTest):
    BUFFER = 60

    def _filled(self, target: DecodeTarget) -> AVFileSource:
        src = self._open(decode_target=target, max_video_buffer=self.BUFFER)
        src.start(audio_push=None)
        self.assertTrue(wait_for(lambda: src.video_buffer_depth == self.BUFFER))
        return src

    def _lines(self, src: AVFileSource) -> set[int]:
        with src._lock:
            return {img.shape[0] for _, img in src._video_buf}

    def test_the_waiting_pictures_are_replaced_each_by_its_own_finer_one(self):
        src = self._filled(COARSE)
        self.assertEqual(self._lines(src), {16})
        stamps = [stamp for stamp, _ in src._video_buf]
        src.retarget(FULL)
        self.assertTrue(wait_for(lambda: self._lines(src) == {64}))
        self.assertEqual([stamp for stamp, _ in src._video_buf], stamps)
        for stamp, img in src._video_buf:
            self.assertEqual(frame_index(img), round(stamp * FPS))

    def test_every_picture_decoded_from_then_on_is_finer_too(self):
        src = self._filled(COARSE)
        src.retarget(FULL)
        self.assertTrue(wait_for(lambda: self._lines(src) == {64}))
        for i in range(int(self.SECONDS * FPS)):
            img = src.current_frame((i + 0.5) / FPS)
            assert img is not None
            self.assertEqual((img.shape[0], frame_index(img)), (64, i))
            self.assertTrue(
                wait_for(lambda: src.video_buffer_depth >= self.BUFFER // 2 or src.demux_ended)
            )

    def test_the_shots_are_followed_on_into_pictures_of_another_size(self):
        for tracker in (
            ShotTracker(4),
            PaletteShotTracker(
                lambda img: img, lambda shot: None, min_stretch_s=1.0, ready_ahead_s=1.0
            ),
        ):
            for before, after in ((COARSE, FULL), (FULL, COARSE)):
                with self.subTest(type(tracker).__name__, before=before.width):
                    src = self._open(decode_target=before, max_video_buffer=self.BUFFER)
                    src.shot_tracker = tracker
                    src.start(audio_push=None)
                    self.assertTrue(wait_for(lambda src=src: src.video_buffer_depth == self.BUFFER))
                    src.retarget(after)
                    last = int(self.SECONDS * FPS) - 1
                    shown = []
                    for i in range(last + 1):
                        img = src.current_frame((i + 0.5) / FPS)
                        assert img is not None
                        shown.append(round(src.last_frame_pts * FPS))
                        self.assertTrue(
                            wait_for(
                                lambda src=src: (
                                    src.video_buffer_depth >= self.BUFFER // 2 or src.demux_ended
                                )
                            )
                        )
                    self.assertEqual(shown[-1], last)

    def test_a_coarser_mode_keeps_the_pictures_it_has(self):
        src = self._filled(FULL)
        src.retarget(COARSE)
        self.assertIsNone(src._refresh)
        self.assertEqual(src._decode_plan.size, (16, 16))
        self.assertEqual(self._lines(src), {64})

    def test_a_live_stream_is_not_read_again(self):
        src = self._filled(COARSE)
        src.duration_s = None
        src.retarget(FULL)
        self.assertIsNone(src._refresh)

    def test_a_picture_shown_meanwhile_is_not_put_back(self):
        src = self._filled(COARSE)
        with mock.patch.object(video_mod, "_BufferRefresh") as refresh:
            src.retarget(FULL)
        waiting, replace = refresh.call_args.args[3:]
        first = src._video_buf.pop(0)[0]
        self.assertFalse(waiting(first))
        depth = len(src._video_buf)
        replace(first, np.zeros((64, 64, 3), dtype=np.uint8))
        self.assertEqual(self._lines(src), {16})
        self.assertLessEqual(depth, len(src._video_buf))

    def test_a_newer_mode_takes_over_from_an_older_one(self):
        src = self._filled(COARSE)
        with mock.patch.object(video_mod, "_BufferRefresh") as refresh:
            src.retarget(DecodeTarget(16, 16, 1.0))
            stale = refresh.call_args.args[4]
            first = refresh.return_value
            src.retarget(FULL)
        first.cancel.assert_called_once_with()
        stale(src._video_buf[0][0], np.zeros((32, 32, 3), dtype=np.uint8))
        self.assertEqual(self._lines(src), {16})

    def test_a_seek_gives_up_on_the_waiting_pictures(self):
        src = self._filled(COARSE)
        with mock.patch.object(video_mod, "_BufferRefresh") as refresh:
            src.retarget(FULL)
        refresh.return_value.cancel.assert_not_called()
        src.request_seek(1.0)
        refresh.return_value.cancel.assert_called_once_with()

    def test_closing_waits_for_the_second_decoder(self):
        src = self._filled(COARSE)
        with mock.patch.object(video_mod, "_BufferRefresh") as refresh:
            src.retarget(FULL)
        src.close()
        refresh.return_value.close.assert_called_once_with()

    def test_a_file_gone_from_under_the_scene_leaves_the_coarse_pictures(self):
        src = self._filled(COARSE)
        src.path = f"{self.clip}.gone"  # Windows will not delete a clip that is open
        with self.assertLogs("c64cast.video.video", "WARNING") as logs:
            src.retarget(FULL)
            self.assertTrue(wait_for(lambda: logs.output))
        self.assertIn("they show as they are", logs.output[0])
        self.assertEqual(self._lines(src), {16})


class RetargetInHandTest(unittest.TestCase):
    """The frame the demuxer already converted when the mode changed."""

    def _src(self) -> AVFileSource:
        src = _make_demux_source_stub([], decode_target=COARSE)
        src.duration_s = None
        src.max_video_buffer = 1
        src._frame_to_bgr = lambda frame: np.zeros(  # type: ignore[method-assign]
            (16 if src._decode_plan.target == COARSE else 64, 64, 3), dtype=np.uint8
        )
        return src

    def test_a_frame_waiting_for_room_is_converted_again(self):
        src = self._src()
        src._video_buf = [(0.0, np.zeros((16, 16, 3), dtype=np.uint8))]
        plan = src._decode_plan
        img = src._frame_to_bgr(None)
        done = threading.Thread(
            target=lambda: src._enqueue_frame(1.0, img, decoded=(object(), plan)), daemon=True
        )
        done.start()
        src.retarget(FULL)
        with src._lock:
            src._video_buf.clear()
            src._wake.notify_all()
        done.join(10.0)
        self.assertEqual([i.shape[0] for _, i in src._video_buf], [64])


class MoveTempoTest(_ClipTest):
    """The sound a real clip gives a sink, and the map its pictures are
    stamped on, across a change of compensation."""

    SECONDS = 8.0

    def _moved(
        self, before: float, after: float, *, follow: bool = True, seek_s: float | None = None
    ) -> tuple[AVFileSource, _Sink, int]:
        """A clip opened at ``before`` and moved to ``after`` with the sink
        holding the demuxer in its third second, then played to its end."""
        src = self._open(tempo_scale=before, tempo_follow=before < 1.0, max_video_buffer=10 * FPS)
        sink = _Sink(int(2.5 * RATE))
        src.start(audio_push=sink.push, audio_end=sink.ended.set)
        self.assertTrue(wait_for(lambda: sink.full))
        with quiet_logging():
            src.move_tempo(after, follow=follow)
            if seek_s is not None:
                src.request_seek(seek_s)
            at = sink.taken
            sink.open()
            self.assertTrue(sink.ended.wait(30.0))
        return src, sink, at

    def test_the_sound_fed_ends_where_the_map_says_the_picture_does(self):
        for before, after in ((1.0, 0.8), (0.8, 1.0), (0.9, 0.7)):
            with self.subTest(before=before, after=after):
                src, sink, _ = self._moved(before, after)
                self.assertEqual(src.tempo_scale, after)
                self.assertAlmostEqual(
                    sink.taken / RATE, src.content_to_clock(self.SECONDS), delta=0.01
                )
                src.close()

    def test_a_mode_that_needs_no_compensation_gets_no_stage(self):
        src, _, _ = self._moved(0.8, 1.0, follow=False)
        self.assertIsNone(src._atempo_graph)

    def test_a_seek_behind_the_move_plays_at_the_new_tempo(self):
        for before, after in ((1.0, 0.8), (0.8, 1.0)):
            with self.subTest(before=before, after=after):
                src, sink, at = self._moved(before, after, seek_s=4.0)
                self.assertAlmostEqual(
                    (sink.taken - at) / RATE,
                    src.content_to_clock(self.SECONDS) - src.content_to_clock(4.0),
                    delta=0.2,
                )
                src.close()


class TempoMapMoveTest(unittest.TestCase):
    def _src(self) -> AVFileSource:
        src = _aligned_stub([], rate=RATE)
        src.a_stream = object()
        src._audio_fed_s = 10.0
        return src

    def _assert_pivots_at(self, src: AVFileSource, content_s: float, **kwargs: Any) -> None:
        before = src.content_to_clock(content_s)
        with self.assertLogs("c64cast.video.video", "INFO"):
            src.move_tempo(0.8, **kwargs)
        self.assertEqual(src.tempo_scale, 0.8)
        self.assertAlmostEqual(src.content_to_clock(content_s), before)

    def test_the_clock_stands_where_the_sound_fed_ends(self):
        self._assert_pivots_at(self._src(), 10.0)

    def test_a_clock_held_somewhere_stays_there(self):
        self._assert_pivots_at(self._src(), 3.0, pivot=3.0)

    def test_a_seek_on_its_way_keeps_its_target(self):
        src = self._src()
        src._pending_seek = 42.0
        self._assert_pivots_at(src, 42.0)

    def test_with_nothing_read_the_pass_keeps_its_start(self):
        src = self._src()
        src._audio_fed_s, src._pts_anchor_target = None, 60.0
        self._assert_pivots_at(src, 60.0)

    def test_the_transport_cannot_refuse_it(self):
        src = self._src()
        src.freeze_tempo()
        self._assert_pivots_at(src, 10.0)

    def test_it_replaces_a_retune_on_its_way(self):
        src = self._src()
        src._pending_tempo = 0.9
        self._assert_pivots_at(src, 10.0)
        self.assertIsNone(src._pending_tempo)

    def test_a_file_without_sound_has_no_drain(self):
        src = self._src()
        src.a_stream = None
        src.move_tempo(0.8)
        self.assertEqual(src.tempo_scale, 1.0)
        self.assertIsNone(src._tempo_stage_due)

    def test_the_picture_is_scaled_by_the_rate_the_resampler_gets(self):
        src = self._src()
        with quiet_logging():
            src.move_tempo(0.97123, by_rate=True)
        self.assertEqual(src.tempo_scale, round(RATE * 0.97123) / RATE)


class VideoSceneMoveTest(unittest.TestCase):
    """What `VideoScene` asks its source for once `move_display` has put the
    new mode on screen."""

    def setUp(self) -> None:
        self.source = _StubSource(duration=100.0, a_stream=object())
        cast(Any, self.source).move_tempo = mock.Mock()
        cast(Any, self.source).retarget = mock.Mock()
        self.scene = _make_video_scene_stub(self.source)
        self.scene.audio = mock.MagicMock(spec=AudioStreamer, can_stream_to_reu=False)
        self._pace(0.88)

    def _pace(self, bitmap_tempo: float) -> None:
        cast(Any, self.scene.api).dac_pacing.return_value = DacPacing(
            DEFAULT_DAC_SAMPLE_RATE, bitmap_tempo
        )

    def _move(self, mode: Any, *, moved: bool = True) -> bool:
        with mock.patch.object(scenes, "move_display", return_value=moved) as move:
            result = self.scene.move_to_display(mode)
        self.move = move
        return result

    def _tempo(self) -> dict[str, Any]:
        call = cast(Any, self.source).move_tempo.call_args
        return {"scale": call.args[0], **call.kwargs}

    def test_a_bitmap_mode_gets_the_links_figure_and_is_followed(self):
        self.scene.tempo_for_mode = lambda mode: None
        mode = MultiHiresDisplayMode()
        self.assertTrue(self._move(mode))
        self.assertIs(self.scene.display_mode, mode)
        tempo = self._tempo()
        self.assertEqual((tempo["scale"], tempo["follow"]), (0.88, True))
        self.assertIsNone(tempo["pivot"])

    def test_a_character_mode_plays_at_full_speed(self):
        self.scene.tempo_for_mode = lambda mode: 1.0
        self._move(PETSCIIDisplayMode())
        tempo = self._tempo()
        self.assertEqual((tempo["scale"], tempo["follow"]), (1.0, False))

    def test_the_pictures_are_decoded_for_the_new_mode(self):
        self.scene._last_rendered_img = np.zeros((1, 1, 3), dtype=np.uint8)
        self._move(MultiHiresDisplayMode())
        target = cast(Any, self.source).retarget.call_args.args[0]
        self.assertEqual((target.width, target.height), MultiHiresDisplayMode.frame_target_size)
        self.assertIsNone(self.scene._last_rendered_img)

    def test_a_paused_clock_is_held_in_place(self):
        self.scene.tempo_for_mode = lambda mode: None
        self.source.tempo_scale = 1.0
        sink = cast(Any, self.scene.audio)
        sink.sample_rate = RATE
        sink.position_seconds.return_value = 7.0
        self.scene.transport.loop_audio = "on"
        with _freeze_time(10.0):
            self.scene.transport.pause()
            at = self.scene.transport.position()
            self._move(MultiHiresDisplayMode())
        self.assertAlmostEqual(self._tempo()["pivot"], at)

    def _stop_sound_at(self, position_s: float) -> None:
        sink = cast(Any, self.scene.audio)
        sink.sample_rate = RATE
        sink.position_seconds.return_value = position_s

    def test_a_clock_the_shows_pause_stopped_is_held_in_place(self):
        self._stop_sound_at(7.0)
        self.scene.held_at = time.time()
        self._move(MultiHiresDisplayMode())
        self.assertAlmostEqual(
            self._tempo()["pivot"], self.source.clock_to_content(self.scene.transport.clock_s())
        )

    def test_following_starts_over_at_the_resume(self):
        """Not at the change, nor as much later as the pause lasted."""
        self._stop_sound_at(7.0)
        self.scene.held_at = time.time() - 60.0
        self._move(MultiHiresDisplayMode())
        with quiet_logging():
            self.scene.unfreeze(60.0)
        self.assertAlmostEqual(self.scene._follow_start, time.monotonic(), delta=5.0)

    def test_a_clock_that_is_the_walls_is_not_compensated(self):
        for name, prepare in (
            (
                "sampler",
                lambda: setattr(self.scene, "audio", mock.MagicMock(spec=UltimateAudioSampler)),
            ),
            ("mute path", self._mute),
        ):
            with self.subTest(name):
                self.setUp()
                prepare()
                self._move(MultiHiresDisplayMode())
                cast(Any, self.source).move_tempo.assert_not_called()
                cast(Any, self.source).retarget.assert_called_once()

    def _mute(self) -> None:
        self.scene.transport.touched = True
        self.scene.transport.resync = False

    def test_the_old_modes_drain_is_not_followed_on(self):
        self.scene._drain_marks.append((1.0, 1.0))
        self.scene._last_retune_t = 5.0
        self._move(MultiHiresDisplayMode())
        self.assertFalse(self.scene._drain_marks)
        self.assertEqual(self.scene._last_retune_t, float("-inf"))

    def test_a_mode_that_did_not_come_up_changes_nothing(self):
        old = self.scene.display_mode
        self.assertFalse(self._move(MultiHiresDisplayMode(), moved=False))
        self.assertIs(self.scene.display_mode, old)
        cast(Any, self.source).retarget.assert_not_called()

    def test_a_held_picture_is_drawn_again_when_the_old_mode_comes_back(self):
        # Setting the old mode up again cleared the screen under it.
        self.scene._last_render_epoch = 0
        self._move(MultiHiresDisplayMode(), moved=False)
        self.assertIsNone(self.scene._last_render_epoch)

    def test_the_next_lap_starts_at_the_new_modes_tempo(self):
        for name, prepare in (("playing", lambda: None), ("mute path", self._mute)):
            with self.subTest(name):
                self.setUp()
                self.scene.tempo_for_mode = lambda mode: 0.7
                self.scene._followed_tempo = 0.95
                self.scene._followed_file = self.scene.filepath
                self.scene._followed_from = 0.7
                prepare()
                self._move(MultiHiresDisplayMode())
                self.scene._take_tempo()
                self.assertEqual(self.scene._starting_tempo(), 0.7)

    def test_only_a_streamer_shares_the_machine_with_the_mode(self):
        mode = MultiHiresDisplayMode()
        self._move(mode)
        self.assertIs(self.move.call_args.args[1], self.scene.audio)
        self.assertTrue(mode.nmi_audio)
        self.scene.audio = mock.MagicMock(spec=UltimateAudioSampler)
        mode = MultiHiresDisplayMode()
        self._move(mode)
        self.assertIsNone(self.move.call_args.args[1])
        self.assertFalse(mode.nmi_audio)


class SlideshowMoveTest(unittest.TestCase):
    def test_the_slide_is_taken_again_at_the_new_size_and_keeps_its_time(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("a.png", "b.png"):
            cv2.imwrite(os.path.join(tmp.name, name), np.full((800, 1280, 3), 90, dtype=np.uint8))
        scene = SlideshowScene(mock_backend(), PETSCIIDisplayMode(), tmp.name)
        with quiet_logging():
            scene.setup()
            self.addCleanup(scene.teardown)
            path, shown = scene._current_path, scene._current_img
            scene._image_start -= 3.0
            started = scene._image_start
            with mock.patch.object(scenes, "move_display", return_value=True):
                self.assertTrue(scene.move_to_display(MultiHiresDisplayMode()))
        assert shown is not None and scene._current_img is not None
        self.assertEqual(scene._current_path, path)
        self.assertEqual(scene._image_start, started)
        self.assertGreater(scene._current_img.shape[0], shown.shape[0])
        assert scene._upcoming is not None
        upcoming = scene._upcoming[1].result(10.0)
        assert upcoming is not None
        self.assertEqual(upcoming.shape[0], scene._current_img.shape[0])


class AudioSourceFollowsTest(unittest.TestCase):
    def test_a_microphone_starts_its_next_pump_for_the_new_mode(self):
        source = MicAudioSource(mock.MagicMock(), AudioCfg(), PETSCIIDisplayMode())
        mode = MCMDisplayMode()
        source.follow_display(mode)
        self.assertIs(source._display_mode, mode)

    def test_a_tune_is_checked_against_the_mode_on_screen(self):
        source = SidFileAudioSource.__new__(SidFileAudioSource)
        mode = MultiHiresDisplayMode()
        source.follow_display(mode)
        self.assertEqual((source._display_ram, source._display_name), (mode.bank0_ram, "mhires"))

    def test_a_source_scene_tells_its_sound(self):
        sound = mock.Mock()
        scene = SourceScene(mock_backend(), None, MCMDisplayMode(), mock.Mock(), sound, "tune")
        scene._display_changed()
        sound.follow_display.assert_called_once_with(scene.display_mode)


if __name__ == "__main__":
    unittest.main()
