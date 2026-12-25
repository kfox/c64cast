"""A soundtrack streamed through the REU pump (audio/reu_stream.py), played by
a simulated C64 on a simulated clock."""

from __future__ import annotations

import dataclasses
import queue
import unittest
from typing import Any, cast
from unittest import mock

import numpy as np
from _fakes import (
    FakeAPI,
    FakeTime,
    lose_reu_writes_to,
    lose_writes_to,
    new_streamer,
    run_irq_handler,
)

from c64cast.audio import audio as audio_mod
from c64cast.audio import reu_stream
from c64cast.audio.audio import PumpInstallError
from c64cast.audio.audio_handlers import (
    READ_PTR_HI_ADDR,
    READ_PTR_LO_ADDR,
    REU_AUDIO_SRC_TRACKER_ADDR,
    REU_MIC_BASE,
    REU_MIC_SIZE,
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_CHUNK_SIZE,
    REU_PUMP_INITIAL_MARGIN,
    REU_STREAM_PUMP_BODY_SUBROUTINE,
    RING_BUFFER_ADDR,
    RING_BUFFER_SIZE,
)
from c64cast.audio.mic_lead import MIC_PUMP_SPAN_ADDR, MicPumpReading
from c64cast.audio.reu_stream import (
    IDLE_WAIT_S,
    LEAD_BYTES,
    MIN_LEAD_BYTES,
    PlayedEstimate,
    ReuStream,
)
from c64cast.hw.backend import LinkError
from c64cast.scenes.scenes import REU_STREAM_PITCH, VideoScene
from c64cast.video.modes import (
    DisplayMode,
    DMCMDisplayMode,
    MultiHiresDisplayMode,
    PETSCIIDisplayMode,
)

SOUND = 0x55


class StreamPumpBodyTest(unittest.TestCase):
    """REU_STREAM_PUMP_BODY_SUBROUTINE, executed on py65."""

    def _run(self, *, src: int, gap: int):
        """The source tracker after a tick that began `gap` bytes ahead of
        the reader."""
        t = REU_AUDIO_SRC_TRACKER_ADDR
        dst = RING_BUFFER_ADDR + 0x1080
        r = dst - gap
        seed = {
            t: src & 0xFF,
            t + 1: (src >> 8) & 0xFF,
            t + 2: src >> 16,
            t + 3: dst & 0xFF,
            t + 4: dst >> 8,
            READ_PTR_LO_ADDR: r & 0xFF,
            READ_PTR_HI_ADDR: r >> 8,
        }
        jsr = bytes(
            [0x20, REU_PUMP_BODY_SUBROUTINE_ADDR & 0xFF, REU_PUMP_BODY_SUBROUTINE_ADDR >> 8]
        )
        run = run_irq_handler(
            jsr + bytes([0x4C, 0x31, 0xEA]),
            addr=0xC000,
            seed=seed,
            images={REU_PUMP_BODY_SUBROUTINE_ADDR: REU_STREAM_PUMP_BODY_SUBROUTINE},
        )
        self.assertEqual(run.mpu.sp, 0xFF)
        ram = run.memory.ram
        return ram[t] | (ram[t + 1] << 8) | (ram[t + 2] << 16)

    def test_the_source_wraps_at_the_end_of_its_bank(self):
        end = REU_MIC_BASE + REU_MIC_SIZE
        after = self._run(src=end - REU_PUMP_CHUNK_SIZE, gap=0x0F00)
        self.assertEqual(after, REU_MIC_BASE)

    def test_the_source_advances_by_a_chunk(self):
        after = self._run(src=REU_MIC_BASE + 0x1234, gap=0x0F00)
        self.assertEqual(after, REU_MIC_BASE + 0x1234 + REU_PUMP_CHUNK_SIZE)

    def test_a_pump_half_a_ring_ahead_waits_for_the_reader(self):
        src = REU_MIC_BASE + 0x1234
        self.assertEqual(self._run(src=src, gap=0x1000), src)


class PlayedEstimateTest(unittest.TestCase):
    RATE = 12000.0

    def _reading(self, played: float) -> MicPumpReading:
        p = int(played)
        ahead = p + REU_PUMP_INITIAL_MARGIN
        return MicPumpReading(
            ahead % REU_MIC_SIZE,
            RING_BUFFER_ADDR + p % RING_BUFFER_SIZE,
            RING_BUFFER_ADDR + ahead % RING_BUFFER_SIZE,
        )

    def _follow(self, drain: float, seconds: int) -> PlayedEstimate:
        est = PlayedEstimate(self.RATE)
        est.start(0.0)
        for t in range(1, seconds + 1):
            est.observe(float(t), self._reading(t * self.RATE * drain))
        return est

    def test_the_rate_settles_on_the_drain_across_ring_wraps(self):
        est = self._follow(0.97, 30)
        self.assertTrue(est.measured)
        self.assertAlmostEqual(est.rate / self.RATE, 0.97, places=3)
        self.assertAlmostEqual(est.at(30.5), 30.5 * self.RATE * 0.97, delta=10)

    def test_a_drain_a_busy_screen_costs_a_tenth_of_is_measured(self):
        est = self._follow(0.9, 10)
        self.assertTrue(est.measured)
        self.assertAlmostEqual(est.rate / self.RATE, 0.9, places=3)

    def test_the_clock_keeps_up_before_the_drain_is_measured(self):
        est = self._follow(0.93, 3)
        self.assertAlmostEqual(est.at(3.0), 3 * self.RATE * 0.93, delta=1)

    def test_no_drain_is_claimed_before_the_window_is_half_full(self):
        self.assertFalse(self._follow(0.97, 4).measured)

    def test_a_jump_is_taken_whole(self):
        est = self._follow(1.0, 10)
        est.observe(11.0, self._reading(11 * self.RATE - 5000))
        self.assertAlmostEqual(est.at(11.0), 11 * self.RATE - 5000, delta=1)

    def test_it_stands_still_while_held(self):
        est = self._follow(1.0, 2)
        est.hold(2.5)
        held = est.at(9.0)
        self.assertAlmostEqual(held, 2.5 * self.RATE, delta=1)
        est.release(9.0)
        self.assertAlmostEqual(est.at(10.0) - held, self.RATE, delta=1)


class ReuStreamTest(unittest.TestCase):
    """The producer's steps over a real AudioStreamer. `heard` collects what
    the simulated NMI plays, fetched from the REU when the pump would."""

    DRAIN = 0.97

    def setUp(self) -> None:
        self.now = 1000.0
        clock = FakeTime(monotonic=lambda: self.now, sleep=self._advance)
        for module in (reu_stream, audio_mod):
            patcher = mock.patch.object(module, "time", clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ReuStream, "run", lambda self: None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.st = new_streamer(dither=False, use_reu_pump=True)
        self.api = cast(Any, self.st.api)
        self.reu = bytearray(REU_MIC_SIZE)
        self.api.reu_write = self._reu_write
        self.api.read_memory = self._read_memory
        self.position = 0.0
        self.fetched = REU_PUMP_INITIAL_MARGIN
        self.heard = bytearray()
        self.ring = bytearray()
        self.frozen = False
        self.st.start_for_reu_stream()
        self.addCleanup(self._stop)
        assert self.st._reu_stream is not None
        self.stream = self.st._reu_stream
        self.neutral = self.st._neutral_byte
        self.st.q = _SteppedQueue(self._advance)

    def _stop(self) -> None:
        if self.st._reu_stream is not None:
            with self.assertLogs("c64cast.audio.audio", level="INFO"):
                self.st.stop()

    def _reu_write(self, offset: int, data: bytes) -> None:
        start = offset - REU_MIC_BASE
        self.assertTrue(start >= 0 and start + len(data) <= REU_MIC_SIZE)
        self.reu[start : start + len(data)] = data

    def _read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes:
        self.assertEqual(address, MIC_PUMP_SPAN_ADDR)
        p = int(self.position)
        raw = bytearray(length)
        raw[0:2] = (RING_BUFFER_ADDR + p % RING_BUFFER_SIZE).to_bytes(2, "little")
        at = REU_AUDIO_SRC_TRACKER_ADDR - address
        raw[at : at + 3] = (REU_MIC_BASE + self.fetched % REU_MIC_SIZE).to_bytes(3, "little")
        w = RING_BUFFER_ADDR + self.fetched % RING_BUFFER_SIZE
        raw[at + 3 : at + 5] = w.to_bytes(2, "little")
        return bytes(raw)

    def _advance(self, seconds: float) -> None:
        self.now += seconds
        if not self.st.nmi.started or self.frozen:
            return
        if not self.ring:
            self.ring += self.api.mem_files[f"{RING_BUFFER_ADDR:04X}"]
        end = self.position + seconds * self.st.effective_rate * self.DRAIN
        while self.fetched < int(end) + REU_PUMP_INITIAL_MARGIN:
            self.ring.append(self.reu[self.fetched % REU_MIC_SIZE])
            self.fetched += 1
        self.heard += self.ring[int(self.position) : int(end)]
        self.position = end

    def _push(self, seconds: float, value: int = SOUND) -> int:
        n = int(seconds * self.st.effective_rate)
        for start in range(0, n, 1024):
            size = min(1024, n - start)
            self.st._queued_samples += size
            self.st.q.put((self.st._flush_epoch, bytes([value]) * size))
        return n

    def _run(self, seconds: float) -> None:
        end = self.now + seconds
        while self.now < end:
            before = self.now
            self.stream._step()
            if self.now == before and self.st.q.empty():
                self._advance(IDLE_WAIT_S)

    def _start(self, seconds: float) -> int:
        n = self._push(seconds)
        self._run(1.0)
        self.assertEqual(self.st.position_seconds(), 0.0)
        with self.assertLogs("c64cast.audio.audio", level="INFO"):
            self.st.release_hold()
            self.stream._step()
        return n

    def test_every_byte_pushed_is_heard_once_in_order(self):
        rng = np.random.default_rng(1)
        sound = rng.integers(0, 256, 200_000, dtype=np.uint8).tobytes()
        for start in range(0, len(sound), 1000):
            self.st.q.put((0, sound[start : start + 1000]))
        self._start(0)
        self._run(15.0)
        self.assertGreater(len(self.heard), REU_MIC_SIZE * 2)
        self.assertEqual(bytes(self.heard), sound[: len(self.heard)])

    def test_the_clock_is_what_has_been_heard(self):
        self._start(30)
        self._run(12.0)
        self.assertAlmostEqual(
            self.st.position_seconds(), self.position / self.st.effective_rate, delta=0.01
        )
        self.assertAlmostEqual(self.st.measured_drain or 0, self.DRAIN, places=2)
        lead = self.stream._head - self.position
        self.assertTrue(LEAD_BYTES - 4096 < lead <= LEAD_BYTES + 100, lead)

    def test_a_dry_input_plays_silence_and_stops_the_clock(self):
        pushed = self._start(4)
        self._run(8.0)
        self.assertGreater(self.st._full_underruns, 0)
        self.assertEqual(self.heard.count(SOUND), pushed)
        self.assertEqual(set(self.heard), {SOUND, self.neutral})
        self.assertAlmostEqual(
            self.st.position_seconds(), pushed / self.st.effective_rate, places=3
        )
        pushed += self._push(3)
        self._run(6.0)
        self.assertEqual(self.heard.count(SOUND), pushed)

    def test_the_clock_runs_on_past_the_end_of_the_track(self):
        pushed = self._start(3)
        self.st.end_input()
        self._run(8.0)
        self.assertEqual(self.st._full_underruns, 0)
        self.assertGreater(self.st.position_seconds(), pushed / self.st.effective_rate + 2)
        self.assertEqual(self.heard.count(SOUND), pushed)

    def test_a_clip_shorter_than_the_lead_starts_at_its_end(self):
        self._push(0.2)
        self.st.release_hold()
        self._run(1.0)
        self.assertFalse(self.stream._armed)
        self.st.end_input()
        with self.assertLogs("c64cast.audio.audio", level="INFO"):
            self._run(1.0)
        self.assertTrue(self.stream._armed)

    def test_a_cut_is_heard_within_the_least_lead(self):
        self._start(30)
        self._run(5.0)
        at = len(self.heard)
        cut = self.st.cut()
        self.assertIsNotNone(cut.epoch)
        self._push(10, value=0x22)
        self._run(5.0)
        first = self.heard.index(0x22)
        self.assertLess(first - at, MIN_LEAD_BYTES + 600)
        self.assertNotIn(SOUND, self.heard[first:])
        self.assertAlmostEqual(cut.anchor_s, first / self.st.effective_rate, delta=0.02)

    def test_running_dry_after_a_cut_is_the_cuts(self):
        self._start(30)
        self._run(5.0)
        self.st.cut()
        self._run(2.0)
        self._push(10, value=0x22)
        self._run(3.0)
        self.assertEqual(self.st._full_underruns, 0)
        self.assertGreater(self.stream.lead_min or 0, MIN_LEAD_BYTES)
        self._run(12.0)
        self.assertGreater(self.st._full_underruns, 0)

    def test_what_a_cut_dropped_is_never_heard(self):
        self._start(30)
        self._run(5.0)
        self.st.cut()
        self._run(6.0)
        self.assertEqual(set(self.heard[-24000:]), {self.neutral})

    def _write_ring(self, address: str, data: bytes) -> None:
        for at, value in enumerate(data, int(address, 16) - RING_BUFFER_ADDR):
            ahead = (at - int(self.position)) % RING_BUFFER_SIZE
            if ahead < self.fetched - int(self.position):
                self.ring[int(self.position) + ahead] = value

    def test_a_transport_pause_falls_silent_at_once(self):
        self._start(30)
        self._run(5.0)
        self.api.write_memory_file = self._write_ring
        at = len(self.heard)
        self.st.flush(silence_output=True)
        self._run(2.0)
        self.assertLess(self.heard[at:].count(SOUND), 1500)
        self.st.flush()
        self._push(4, value=0x22)
        self._run(3.0)
        self.assertIn(0x22, self.heard[at:])

    def test_a_pause_whose_pointer_read_times_out_mutes_what_the_cut_dropped(self):
        def times_out(address: int, length: int, timeout: float = 1.0) -> None:
            self._advance(timeout)

        self._start(30)
        self._run(5.0)
        self.api.read_memory = times_out
        at = len(self.heard)
        self.st.flush(silence_output=True)
        self._run(3.0)
        self.assertLess(self.heard[at:].count(SOUND), REU_PUMP_INITIAL_MARGIN + 600)

    def test_encoded_bytes_are_heard_and_counted_ahead_of_what_follows(self):
        self.st.push_encoded(bytes([0x22]) * 1200)
        self.assertEqual(self.st._queued_samples, 1200)
        self._start(30)
        self._run(12.0)
        self.assertEqual(set(self.heard[:1200]), {0x22})
        self.assertEqual(set(self.heard[1200:]), {SOUND})
        self.assertAlmostEqual(
            self.st.position_seconds(), self.position / self.st.effective_rate, delta=0.01
        )

    def test_a_pause_holds_the_clock_and_loses_nothing(self):
        self._start(30)
        self._run(5.0)
        self.st.pause_output()
        self.frozen = True
        held = self.st.position_seconds()
        self._run(60.0)
        self.assertEqual(self.st.position_seconds(), held)
        self.frozen = False
        self.st.resume_output()
        self._run(5.0)
        self.assertEqual(set(self.heard), {SOUND})
        self.assertAlmostEqual(self.st.position_seconds() - held, 5.0 * self.DRAIN, delta=0.05)

    def test_the_clock_never_runs_backward(self):
        self._start(30)
        self._run(5.0)
        self.position -= 3000
        last = self.st.position_seconds()
        for _ in range(60):
            self._run(0.02)
            now = self.st.position_seconds()
            self.assertGreaterEqual(now, last)
            last = now

    def test_a_reader_that_stands_still_is_looked_into(self):
        self._start(30)
        self.frozen = True
        with (
            mock.patch("c64cast.audio.audio_rate.machine_crash_sign", return_value="jammed"),
            self.assertLogs("c64cast.audio", level="WARNING"),
        ):
            self._run(12.0)
        self.assertTrue(self.st.machine_crashed.is_set())

    def test_a_stopped_stream_is_not_armed(self):
        self._push(10)
        self._run(1.0)
        arm = self.st._arm_reu_stream = mock.Mock()
        stream = self.stream
        with self.assertLogs("c64cast.audio.audio", level="INFO"):
            self.st.stop()
        self.assertTrue(stream._closed)
        stream._arm()
        arm.assert_not_called()

    def test_a_push_held_up_by_the_start_says_so(self):
        self._push(10)
        self._run(1.0)
        self.st._queued_samples = self.st._max_queued_samples

        def release() -> None:
            self.st._queued_samples = 0

        self.st._on_held_full = told = mock.Mock(side_effect=release)
        self.st.push_samples(np.zeros(1024, dtype=np.int16))
        told.assert_called_once_with()

    def test_a_cut_after_the_end_reopens_the_input(self):
        self._start(3)
        self.st.end_input()
        self._run(1.0)
        self.st.cut()
        self.assertFalse(self.st._input_ended)

    def test_a_push_waits_out_a_long_pause(self):
        self._start(30)
        self.st._queued_samples = self.st._max_queued_samples
        self.st.pause_output()
        resume_at = self.now + 60.0

        def sleep(seconds: float) -> None:
            self.now += seconds
            if self.now >= resume_at and self.st._output_paused:
                self.st.resume_output()
                self.st._queued_samples = 0

        with mock.patch.object(
            audio_mod, "time", FakeTime(monotonic=lambda: self.now, sleep=sleep)
        ):
            accepted = self.st.push_samples(np.zeros(1024, dtype=np.int16))
        self.assertEqual(accepted, 1024)

    def test_a_cut_during_a_pointer_read_leaves_no_old_sound(self):
        self._start(30)
        self._run(5.0)
        read = self.api.read_memory
        at: list[int] = []

        def read_across_a_cut(address: int, length: int, timeout: float = 1.0) -> bytes:
            if not at:
                self.st.cut()
                self._advance(0.05)
                at.append(len(self.heard))
            return read(address, length, timeout)

        self.api.read_memory = read_across_a_cut
        self._run(6.0)
        self.assertNotIn(SOUND, self.heard[at[0] + MIN_LEAD_BYTES :])

    def test_a_link_outage_is_ridden_out(self):
        self._start(12)
        self._run(5.0)
        write = self.api.reu_write
        back_at = self.now + 3.0

        def write_when_back(offset: int, data: bytes) -> None:
            if self.now < back_at:
                raise LinkError("down")
            write(offset, data)

        self.api.reu_write = write_when_back
        with self.assertLogs("c64cast.audio.reu_stream", level="WARNING"):
            self._run(4.0)
        self._push(10, value=0x22)
        self._run(15.0)
        self.assertTrue(self.st.running)
        self.assertNotIn(SOUND, self.heard[self.heard.index(0x22) :])

    def test_a_push_waits_out_a_link_outage(self):
        self._start(30)
        self.st._queued_samples = self.st._max_queued_samples
        write = self.api.reu_write
        back_at = self.now + 10.0
        accepted: list[int] = []

        def push_while_down(offset: int, data: bytes) -> None:
            if not accepted:
                accepted.append(self.st.push_samples(np.zeros(1024, dtype=np.int16)))
            write(offset, data)

        def sleep(seconds: float) -> None:
            self.now += seconds
            if self.now >= back_at:
                self.st._queued_samples = 0

        self.api.reu_write = push_while_down
        with mock.patch.object(
            audio_mod, "time", FakeTime(monotonic=lambda: self.now, sleep=sleep)
        ):
            self.stream._write(0, b"\x00")
        self.assertEqual(accepted, [1024])

    def test_an_outage_does_not_hold_up_a_stop(self):
        self._start(30)

        def down(offset: int, data: bytes) -> None:
            self.stream._closed = True
            raise LinkError("down")

        self.api.reu_write = down
        with self.assertLogs("c64cast.audio.reu_stream", level="WARNING"):
            self.stream._write(0, b"\x00")

    def test_a_stream_paused_before_it_starts_does_not_start(self):
        self._push(10)
        self._run(1.0)
        self.st.pause_output()
        self.st.release_hold()
        self._run(2.0)
        self.assertFalse(self.stream._armed)
        self.st.resume_output()
        with self.assertLogs("c64cast.audio.audio", level="INFO"):
            self._run(1.0)
        self.assertTrue(self.stream._armed)

    def test_a_pump_that_never_arms_leaves_the_clock_running(self):
        self._push(10)
        self._run(1.0)
        self.st._arm_reu_stream = lambda opening: False
        self.st.release_hold()
        self.stream._step()
        self.assertFalse(self.st.running)
        self.now += 3.0
        self.assertAlmostEqual(self.st.position_seconds(), 3.0, delta=0.1)
        held = self.st.position_seconds()
        self.st.pause_output()
        self.now += 5.0
        self.assertAlmostEqual(self.st.position_seconds(), held, places=6)
        self.st.resume_output()
        self.now += 1.0
        self.assertAlmostEqual(self.st.position_seconds(), held + 1.0, places=6)
        self.assertEqual(self.st.measured_drain, 1.0)

    def test_a_seek_on_a_silent_scene_anchors_on_the_clock_it_runs_on(self):
        self._push(10)
        self._run(1.0)
        self.st._arm_reu_stream = lambda opening: False
        self.st.release_hold()
        self.stream._step()
        self.now += 60.0
        self.assertAlmostEqual(self.st.cut().anchor_s, self.st.position_seconds(), places=3)

    def test_the_analysis_window_is_what_is_playing(self):
        self._push(30)
        self._run(1.0)
        self.assertEqual(set(self.stream.window(256)), {self.neutral})
        self._start(0)
        self._run(3.0)
        self.assertEqual(set(self.stream.window(256)), {SOUND})


class _SteppedQueue(queue.Queue):
    """A queue whose timed wait passes on the simulated clock."""

    def __init__(self, advance) -> None:
        super().__init__()
        self._advance = advance

    def get(self, block=True, timeout=None):
        try:
            return super().get(block=False)
        except queue.Empty:
            if timeout:
                self._advance(timeout)
            raise


class NetworkVideoSceneTest(unittest.TestCase):
    """A network clip's sound goes to the stream, and the scene plays silent
    when the stream cannot start."""

    def _setup_scene(self, start: mock.Mock, mode: DisplayMode | None = None):
        audio = new_streamer(use_reu_pump=True)
        scene = VideoScene(
            cast(Any, FakeAPI()),
            audio,
            mode or PETSCIIDisplayMode(),
            "https://stub.invalid/clip.mp4",
            setup_progress=False,
        )
        with (
            mock.patch("c64cast.scenes.scenes.ensure_pyav", return_value=True),
            mock.patch("c64cast.scenes.scenes.AVFileSource") as source,
            mock.patch.object(audio, "start_for_reu_stream", start),
            mock.patch.object(audio, "start_for_external_source") as host_dma,
        ):
            source.return_value.a_stream = object()
            source.return_value.tempo_scale = 1.0
            scene.setup()
        host_dma.assert_not_called()
        start.assert_called_once()
        return audio, source

    def test_the_demuxer_feeds_the_stream(self):
        audio, source = self._setup_scene(mock.Mock())
        self.assertEqual(
            source.return_value.start.call_args.kwargs["audio_push"], audio.push_samples
        )

    def test_only_staged_frames_are_compensated_by_resampling_alone(self):
        for mode, by_rate, pitch in (
            (MultiHiresDisplayMode(use_reu_staged=True), True, 1.0),
            (MultiHiresDisplayMode(), False, REU_STREAM_PITCH),
            (DMCMDisplayMode(use_reu_staged=True), False, REU_STREAM_PITCH),
            (PETSCIIDisplayMode(), False, REU_STREAM_PITCH),
        ):
            with self.subTest(mode=mode.name, staged=mode.use_reu_staged):
                _, source = self._setup_scene(mock.Mock(), mode)
                kwargs = source.call_args.kwargs
                self.assertIs(kwargs["tempo_by_rate"], by_rate)
                self.assertEqual(kwargs["tempo_pitch"], pitch)

    def test_a_stream_that_cannot_start_leaves_the_scene_silent(self):
        _, source = self._setup_scene(mock.Mock(side_effect=PumpInstallError("lost")))
        self.assertIsNone(source.return_value.start.call_args.kwargs["audio_push"])
        source.return_value.request_tempo_scale.assert_called_once_with(1.0)

    def test_a_mode_that_owns_the_irq_vector_keeps_it(self):
        start = mock.Mock()
        with mock.patch("c64cast.scenes.scenes.reu_pump_skips_irq_hook", return_value=True):
            self._setup_scene(start)
        self.assertTrue(start.call_args.kwargs["skip_irq_vector_hook"])

    def test_a_link_without_reads_does_not_stream_to_the_reu(self):
        st = new_streamer(use_reu_pump=True)
        self.assertTrue(st.can_stream_to_reu)
        st.api.profile = dataclasses.replace(st.api.profile, supports_read=False)
        self.assertFalse(st.can_stream_to_reu)


class StartFailureTest(unittest.TestCase):
    def test_a_ring_that_never_lands_raises_with_nothing_running(self):
        st = new_streamer(use_reu_pump=True)
        lose_reu_writes_to(cast(FakeAPI, st.api), REU_MIC_BASE)
        with (
            self.assertLogs("c64cast.audio.audio", level="WARNING"),
            self.assertRaises(PumpInstallError),
        ):
            st.start_for_reu_stream()
        self.assertFalse(st.running)
        self.assertIsNone(st._reu_stream)

    def test_a_pump_that_never_lands_raises_with_nothing_running(self):
        st = new_streamer(use_reu_pump=True)
        lose_writes_to(cast(FakeAPI, st.api), REU_PUMP_BODY_SUBROUTINE_ADDR)
        with (
            self.assertLogs("c64cast.audio.audio", level="WARNING"),
            self.assertRaises(PumpInstallError),
        ):
            st.start_for_reu_stream()
        self.assertFalse(st.running)
        self.assertIsNone(st._reu_stream)


if __name__ == "__main__":
    unittest.main()
