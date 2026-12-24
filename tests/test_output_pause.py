"""Pausing in place (#1031): `pause_output` / `resume_output` on each audio
path, and the clocks of the scenes and overlays that a pause holds."""

from __future__ import annotations

import os
import queue
import tempfile
import threading
import time
import unittest
import wave
from collections.abc import Callable
from typing import Any, cast
from unittest import mock

import numpy as np
from _fakes import FakeAPI, FrozenClock, SleepDrivenClock, mock_backend, quiet_logging
from test_heard_audio import CHUNK, HIGH, HeardAssertions, _pcm, _streamer
from test_sampler_deadline import RING_BASE, _Queue, _Writer
from test_sampler_rest import _PassingClock, _Voice

from c64cast.audio import audio as audio_mod
from c64cast.audio import audio_source
from c64cast.audio import sampler as s
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_handlers import (
    PREBUFFER_CHUNKS,
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_HANDLER_ADDR,
    RTS_OPCODE,
)
from c64cast.audio.audio_source import AudioFileSource, MicAudioSource
from c64cast.hw.c64 import CIA1, CIA2, KERNAL, VECTORS, kernal_cia1_latch
from c64cast.scenes import scenes
from c64cast.scenes.interstitial import InterstitialScene
from c64cast.scenes.overlays.big_text import BigTextOverlay
from c64cast.scenes.overlays.marquee import MarqueeOverlay
from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay
from c64cast.scenes.scenes import BlankScene, SlideshowScene, SourceScene, VideoScene, WebcamScene

HELD_S = 5.0


class SamplerPauseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _PassingClock()
        self.enterContext(mock.patch.object(s, "time", self.clock))
        self.enterContext(mock.patch.object(s, "PollThread", _Writer))
        self.smp = s.UltimateAudioSampler(
            cast(Any, None), sample_rate=8000, bits=8, ring_base=RING_BASE, ring_size=0x30000
        )
        self.voice = _Voice(self.clock, self.smp)
        self.smp.api = cast(Any, self.voice)
        self.smp._q = cast(Any, _Queue())
        self.ramp = np.arange(2 * self.smp._lead_target) % 100 + 1
        self.smp.push_samples((self.ramp * 256).astype(np.int16))
        self.smp.start(prebuffer_timeout=1.0)
        self._play(0.2)

    def _play(self, seconds: float) -> None:
        self.clock.now += seconds
        self.voice.advance()

    def _heard(self) -> int:
        """The sample of the track the clock says is being heard."""
        return int(self.ramp[int(self.smp.position_seconds() * self.smp._actual_rate) - 1])

    def test_the_sound_and_the_clock_stop_and_carry_on_from_the_same_sample(self):
        self.smp.pause_output()
        at = self.smp.position_seconds()
        self._play(HELD_S)
        self.assertEqual(self.voice.state, "idle")
        self.assertEqual(self.smp.position_seconds(), at)
        self.smp.resume_output()
        self.assertAlmostEqual(self.smp.position_seconds(), at, places=6)
        self._play(0.1)
        self.assertEqual(self.voice.state, "playing")
        self.assertAlmostEqual(self.smp.position_seconds(), at + 0.1, places=6)
        self.assertAlmostEqual(self.voice.sample_out, self._heard(), delta=1)

    def test_the_writer_leaves_a_paused_channel_alone(self):
        self.smp.pause_output()
        gates = self.voice.gates
        self._play(HELD_S)
        self.assertFalse(self.smp._restart_channel(self.smp._writer_gen))
        self.assertEqual(self.voice.gates, gates)

    def test_a_resume_the_link_loses_is_left_to_the_writer(self):
        self.smp.pause_output()
        at = self.smp.position_seconds()
        self._play(HELD_S)
        self.voice.down = True
        with self.assertLogs("c64cast.audio.sampler", "WARNING") as logs:
            self.smp.resume_output()
        self.assertIn("while resuming", logs.output[0])
        self.assertTrue(self.smp._failed)
        self.assertAlmostEqual(self.smp.position_seconds(), at, places=6)
        self.voice.down = False
        with quiet_logging():
            self.smp._recover(self.smp._writer_gen)
        self.assertEqual(self.voice.state, "playing")

    def test_a_stop_while_paused_leaves_the_next_start_running(self):
        self.smp.pause_output()
        self.smp.stop()
        self.smp.start(prebuffer_timeout=0.0)
        self._play(0.1)
        self.assertGreater(self.smp.position_seconds(), 0.0)

    def test_a_second_pause_changes_nothing(self):
        self.smp.pause_output()
        at = self.smp.position_seconds()
        self._play(1.0)
        self.smp.pause_output()
        self.assertEqual(self.smp.position_seconds(), at)


class WorkerPauseTest(HeardAssertions):
    """The host-fed DAC, against the real worker."""

    def setUp(self) -> None:
        self.s = _streamer()
        del cast(Any, self.s.nmi).start  # the stub: this one is to run
        self.s.host_dma_servo = False
        with quiet_logging():
            self.s.start_for_external_source()
        self.addCleanup(self._stop)
        self.assertGreater(
            self.s.push_samples(_pcm(HIGH, PREBUFFER_CHUNKS * CHUNK).astype(np.int16)), 0
        )
        deadline = time.monotonic() + 5.0
        while self.s.position_seconds() <= 0 and time.monotonic() < deadline:
            time.sleep(0.002)

    def _stop(self) -> None:
        with quiet_logging():
            self.s.stop()

    def _api(self) -> FakeAPI:
        return cast(FakeAPI, self.s.api)

    def test_the_clock_stops_and_carries_on_from_the_same_place(self):
        self.s.pause_output()
        at = self.s.position_seconds()
        self.assertGreater(at, 0.0)
        writes = len(self._api().writes)
        time.sleep(0.4)
        self.assertEqual(self.s.position_seconds(), at)
        self.assertEqual(len(self._api().writes), writes, "the worker wrote on into the ring")
        resumed = time.monotonic()
        self.s.resume_output()
        while self.s.position_seconds() <= at and time.monotonic() < resumed + 5.0:
            time.sleep(0.002)
        now = self.s.position_seconds()
        self.assertGreater(now, at)
        self.assertLess(now - at, time.monotonic() - resumed + 0.05, "the pause counted as played")
        self.assertIsNone(self.s._clock_paused_at)

    def test_the_time_since_the_last_landing_leaves_the_pause_out(self):
        self._stop()
        clock = FrozenClock(100.0, "monotonic", sleep=lambda _s: None)

        def held(timeout: float) -> bool:
            clock.advance(HELD_S)
            return True

        self.s._output_running = cast(
            Any, mock.Mock(is_set=mock.Mock(return_value=False), wait=held)
        )
        self.s._ring_landed_at = 99.5
        with mock.patch.object(audio_mod, "time", clock), quiet_logging():
            stood_still = self.s._wait_out_pause(lambda: True, consuming=True)
        self.assertEqual(stood_still, HELD_S)
        self.assertEqual(self.s._ring_landed_at, 99.5 + HELD_S)
        self.s._output_running = threading.Event()

    def test_a_producer_waits_out_a_pause_on_a_full_queue(self):
        self.s.pause_output()
        self.s._max_queued_samples = 32
        self.s._queued_samples = 32
        clock = SleepDrivenClock(100.0)
        real_sleep = clock.sleep

        def sleep(_seconds: float) -> None:
            real_sleep(1.0)
            if clock.monotonic() == 110.0:
                self.s._queued_samples = 0

        clock.sleep = sleep  # type: ignore[method-assign]
        with mock.patch.object(audio_mod, "time", clock):
            self.assertEqual(self.s.push_samples(np.zeros(32, dtype=np.int16)), 32)

    def test_the_rate_servo_starts_a_new_measurement(self):
        servo = self.s.servo
        servo.last_r_reading, servo.r_stall_chunks, servo.last_r_addr = 5, 2, 0x4005
        servo.note_consumer_restart()
        self.assertEqual(
            (servo.last_r_reading, servo.r_stall_chunks, servo.last_r_addr), (-1, 0, -1)
        )

    def test_the_consumer_stops_and_starts(self):
        notes = self._api().nmi_consumer_notes
        self.s.pause_output()
        self.assertFalse(notes[-1])
        self.assertEqual(self._api().regs[f"{CIA2.ICR:04X}"][0], 0x7F)
        self.s.resume_output()
        deadline = time.monotonic() + 5.0
        while not notes[-1] and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(notes[-1])

    def test_a_producer_waits_out_a_pause_for_a_queue_slot(self):
        self.s.pause_output()
        self.s.q = queue.Queue(maxsize=1)
        self.s.q.put_nowait((self.s._flush_epoch, b""))
        clock = SleepDrivenClock(100.0)
        real_sleep = clock.sleep

        def sleep(_seconds: float) -> None:
            real_sleep(1.0)
            if clock.monotonic() == 110.0:
                self.s.q.get_nowait()

        clock.sleep = sleep  # type: ignore[method-assign]
        with mock.patch.object(audio_mod, "time", clock):
            self.assertEqual(self.s.push_samples(np.zeros(32, dtype=np.int16)), 32)

    def test_a_microphone_is_not_heard_from_while_paused(self):
        self.s.pause_output()
        queued = self.s._pushed_count
        block = np.full((CHUNK, 1), 0.5, dtype=np.float32)
        self.s._mic_callback(block, CHUNK, None, None)
        self.assertEqual(self.s._pushed_count, queued)

    def test_a_stop_while_paused_ends_the_worker(self):
        self.s.pause_output()
        worker = cast(Any, self.s._worker_thread)
        self._stop()
        worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.s._output_paused)


class HeldStartPauseTest(HeardAssertions):
    def test_a_pause_as_the_start_is_released_keeps_the_consumer_off(self):
        st = _streamer()
        start = mock.Mock()
        st.nmi.start = start  # type: ignore[method-assign]
        with quiet_logging():
            st.start_for_external_source(hold=True)
        self.addCleanup(PumpPauseTest._stop, st)
        st.push_samples(_pcm(HIGH, PREBUFFER_CHUNKS * CHUNK).astype(np.int16))
        self._until(lambda: st._worker_parked)
        st.pause_output()
        st.release_hold()
        time.sleep(0.2)
        start.assert_not_called()
        st.resume_output()
        self._until(lambda: start.called)

    def _until(self, reached: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 5.0
        while not reached() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(reached())


class PumpPauseTest(HeardAssertions):
    def _staged(self, *, skip_hook: bool) -> AudioStreamer:
        self.clock = FrozenClock(100.0, "monotonic", sleep=lambda _s: None)
        self.enterContext(mock.patch.object(audio_mod, "time", self.clock))
        st = _streamer(use_reu_pump=True)
        with quiet_logging():
            st.start_for_reu_staged(bytes([HIGH]) * 60 * CHUNK, skip_irq_vector_hook=skip_hook)
        self.addCleanup(self._stop, st)
        return st

    @staticmethod
    def _stop(st: AudioStreamer) -> None:
        with quiet_logging():
            st.stop()

    def _vector(self, st: AudioStreamer) -> tuple[int, ...]:
        regs = cast(FakeAPI, st.api).regs
        return regs[f"{VECTORS.IRQ:04X}"]

    def test_the_clock_stops_and_carries_on(self):
        for skip_hook in (False, True):
            with self.subTest(skip_hook=skip_hook):
                st = self._staged(skip_hook=skip_hook)
                self.clock.advance(1.0)
                at = st.position_seconds()
                st.pause_output()
                self.clock.advance(HELD_S)
                self.assertEqual(st.position_seconds(), at)
                st.resume_output()
                self.clock.advance(0.25)
                self.assertAlmostEqual(st.position_seconds(), at + 0.25, places=6)

    def test_a_pump_on_the_irq_vector_gives_it_back_to_the_kernal(self):
        st = self._staged(skip_hook=False)
        st.pause_output()
        self.assertEqual(self._vector(st), tuple(KERNAL.IRQ_HANDLER.to_bytes(2, "little")))
        st.resume_output()
        self.assertEqual(self._vector(st), tuple(REU_PUMP_HANDLER_ADDR.to_bytes(2, "little")))

    def test_the_kernal_gets_its_own_irq_rate_while_the_pump_is_off(self):
        st = self._staged(skip_hook=False)
        memories = cast(FakeAPI, st.api).memories
        latch = f"{CIA1.TIMER_A_LO:04X}"
        pumping = memories[latch]
        st.pause_output()
        kernal = kernal_cia1_latch(st.system).to_bytes(2, "little").hex().upper()
        self.assertEqual(memories[latch], kernal)
        self.assertNotEqual(pumping, kernal)
        st.resume_output()
        self.assertEqual(memories[latch], pumping)

    def test_a_microphone_on_the_pump_waits_with_its_servo(self):
        st = self._staged(skip_hook=False)
        servo = mock.Mock(paused=False)
        st._mic_lead = servo
        block = np.full((CHUNK, 1), 0.5, dtype=np.float32)
        with mock.patch.object(st.api, "reu_write") as reu_write:
            st.pause_output()
            self.assertTrue(servo.paused)
            st._mic_callback_reu(block, CHUNK, None, None)
            reu_write.assert_not_called()
            st.resume_output()
            self.assertFalse(servo.paused)
            st._mic_callback_reu(block, CHUNK, None, None)
            reu_write.assert_called()
        st._mic_lead = None

    def test_a_pump_behind_a_dispatcher_returns_at_once(self):
        st = self._staged(skip_hook=True)
        memories = cast(FakeAPI, st.api).memories
        entry = f"{REU_PUMP_BODY_SUBROUTINE_ADDR:04X}"
        st.pause_output()
        self.assertEqual(memories[entry], f"{RTS_OPCODE:02X}")
        st.resume_output()
        self.assertEqual(memories[entry], f"{cast(int, st._pump_body_opcode):02X}")
        self.assertNotEqual(memories[entry], f"{RTS_OPCODE:02X}")


class FileSourceClockTest(unittest.TestCase):
    """The file source compares the sink's clock with a clock of its own."""

    def _source(self) -> AudioFileSource:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "a.wav")
        with wave.open(path, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(bytes(1600))
        return AudioFileSource(cast(Any, mock.Mock(is_sampler=False)), path, reactive=False)

    def test_time_spent_frozen_does_not_count(self):
        src = self._source()
        clock = FrozenClock(100.0, "monotonic")
        with mock.patch.object(audio_source, "time", clock):
            for _ in range(2):
                before = src._now()
                self.assertTrue(src.freeze())
                clock.advance(HELD_S)
                self.assertEqual(src._now(), before)
                src.unfreeze(HELD_S)
                clock.advance(1.0)
                self.assertEqual(src._now(), before + 1.0)
        audio = cast(mock.Mock, src._audio)
        self.assertEqual(audio.pause_output.call_count, 2)
        self.assertEqual(audio.resume_output.call_count, 2)

    def test_a_scene_dropped_while_frozen_starts_again_on_a_running_clock(self):
        src = self._source()
        src.freeze()
        src.teardown()
        with (
            mock.patch.object(src, "_start_decode_thread"),
            mock.patch.object(src, "_start_features"),
        ):
            src.setup()
        self.assertEqual(src._pause, (None, 0.0))


class SceneFreezeTest(unittest.TestCase):
    """A thawed scene renders what it would have, had no time passed."""

    def _held(self, scene: Any) -> None:
        self.assertTrue(scene.freeze())
        scene.unfreeze(HELD_S)

    def test_scenes_timed_from_their_start(self):
        audio = mock.Mock()
        for scene in (
            WebcamScene.__new__(WebcamScene),
            BlankScene.__new__(BlankScene),
            InterstitialScene.__new__(InterstitialScene),
        ):
            with self.subTest(type(scene).__name__):
                cast(Any, scene).audio = audio
                cast(Any, scene).start_time = 100.0
                self._held(scene)
                self.assertEqual(cast(Any, scene).start_time, 100.0 + HELD_S)
        self.assertEqual(audio.pause_output.call_count, 2)
        self.assertEqual(audio.resume_output.call_count, 2)

    def test_a_slide_stays_up_for_the_rest_of_its_time(self):
        scene = SlideshowScene.__new__(SlideshowScene)
        scene.start_time, scene._image_start = 100.0, 103.0
        self._held(scene)
        self.assertEqual((scene.start_time, scene._image_start), (105.0, 108.0))

    def test_a_microphone_is_paused_with_its_scene(self):
        audio = mock.Mock()
        self._held(MicAudioSource(audio, mock.Mock()))
        audio.pause_output.assert_called_once_with()
        audio.resume_output.assert_called_once_with()

    def test_a_source_scene_asks_its_sound(self):
        for held in (True, False):
            scene = SourceScene.__new__(SourceScene)
            scene.audio_source = mock.Mock(freeze=mock.Mock(return_value=held))
            self.assertIs(scene.freeze(), held)

    def test_overlays_timed_from_their_start(self):
        for overlay in (MarqueeOverlay(), ScrollingTextOverlay(messages=["a"])):
            with self.subTest(overlay.name):
                overlay.start_time = 100.0
                overlay.unfreeze(HELD_S)
                self.assertEqual(overlay.start_time, 100.0 + HELD_S)

    def test_big_text_waits_out_the_rest_of_its_gap(self):
        overlay = BigTextOverlay(messages=["a"])
        overlay._msg_start_t = 101.5
        overlay.unfreeze(HELD_S)
        self.assertEqual(overlay._msg_start_t, 101.5 + HELD_S)


class VideoFreezeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FrozenClock(1000.0, monotonic=lambda: 50.0)
        self.enterContext(mock.patch.object(scenes, "time", self.clock))
        self.enterContext(
            mock.patch("c64cast.scenes.video_transport.time", self.clock),
        )
        with tempfile.NamedTemporaryFile(suffix=".mp4") as clip:
            self.scene = VideoScene(mock_backend(), None, mock.Mock(), clip.name)
        self.scene.audio = None
        self.scene.wall_start_time = 990.0

    def _hold(self) -> None:
        self.assertTrue(self.scene.freeze())
        self.clock.advance(HELD_S)
        self.scene.unfreeze(HELD_S)

    def test_a_silent_video_carries_on_from_the_same_frame(self):
        self._hold()
        self.assertEqual(self.scene.transport.clock_s(), 10.0)

    def test_the_drain_and_the_play_time_are_measured_from_the_resume(self):
        scene = self.scene
        scene._follow_start, scene._playing_since = 40.0, 45.0
        scene._drain_marks.append((49.0, 9.0))
        self._hold()
        self.assertEqual((scene._follow_start, scene._playing_since), (45.0, 50.0))
        self.assertFalse(scene._drain_marks)

    def test_so_does_one_whose_transport_has_been_used(self):
        self.scene.transport.touch()
        self.clock.advance(2.0)
        self._hold()
        self.assertEqual(self.scene.transport.clock_s(), 12.0)

    def test_a_video_already_paused_stays_paused(self):
        self.scene.transport.pause()
        self._hold()
        self.assertTrue(self.scene.transport.paused)
        self.assertEqual(self.scene.transport.clock_s(), 10.0)

    def test_the_sound_is_paused_and_a_held_start_released_first(self):
        audio = mock.Mock()
        self.scene.audio = audio
        self.scene._audio_held = True
        self.scene.freeze()
        self.assertEqual([c[0] for c in audio.method_calls], ["release_hold", "pause_output"])


if __name__ == "__main__":
    unittest.main()
