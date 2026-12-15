"""`AudioStreamer.get_recent_samples` reads what the C64 is playing, not what
the producer has queued: the queue, the ring and the REU pump each hold audio
that is heard later."""

from __future__ import annotations

import time
import unittest
from typing import Any, cast
from unittest import mock

import numpy as np
from _fakes import FakeAPI, FrozenClock, new_streamer, quiet_logging

from c64cast.audio import audio as audio_mod
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_handlers import (
    DAC_AMP_SCALE,
    DAC_VOLUME_SCALE,
    NEUTRAL_SAMPLE,
    PREBUFFER_CHUNKS,
    REU_MIC_BOOTSTRAP_BYTES,
    REU_MIC_RING_LEAD,
    RING_BUFFER_ADDR,
    RING_BUFFER_SIZE,
    SAMPLE_TAP_SIZE,
    STOMP_GUARD_BYTES,
    dac_decode_levels,
    encode_floats_to_dac,
)
from c64cast.audio.dac_curves import MAHONEY_ULTISID
from c64cast.audio.dsp import DSPParams
from c64cast.hw.api import Ultimate64API

HIGH, LOW = 12, 2
CHUNK = 1024
WINDOW = 256
# Runs of seven, so the neutral byte's run is not centered on mid-scale.
COARSE_CURVE = bytes(i // 7 for i in range(256))


def _streamer(**kw: Any) -> AudioStreamer:
    s = new_streamer(sample_rate=12000, dither=False, dsp_params=DSPParams(enabled=False), **kw)
    s.nmi.start = lambda **_: None  # type: ignore[method-assign]
    return s


def _level(code: int) -> float:
    return (code - NEUTRAL_SAMPLE) / DAC_VOLUME_SCALE


def _pcm(code: int, n: int) -> np.ndarray:
    return np.full(n, (code + 0.5) / DAC_VOLUME_SCALE - 1.0) * 32767


class HeardAssertions(unittest.TestCase):
    def assert_code(self, samples: np.ndarray, code: int) -> None:
        np.testing.assert_allclose(samples, _level(code), atol=1e-6)

    def assert_silent(self, samples: np.ndarray) -> None:
        self.assertTrue(samples.size)
        self.assertFalse(np.any(samples))


class WorkerFedTest(HeardAssertions):
    """Against the real worker. The prebuffer is half a second of HIGH, so the
    ring plays HIGH long after everything behind it has been queued."""

    PREBUFFER = PREBUFFER_CHUNKS * CHUNK

    def _started(self, **kw: Any) -> AudioStreamer:
        s = _streamer()
        s.host_dma_servo = False
        with quiet_logging():
            s.start_for_external_source(**kw)
        self.addCleanup(self._stop, s)
        return s

    @staticmethod
    def _stop(s: AudioStreamer) -> None:
        with quiet_logging():
            s.stop()

    def _push(self, s: AudioStreamer, code: int, n: int) -> None:
        self.assertEqual(s.push_samples(_pcm(code, n).astype(np.int16)), n)

    def _wait_until(self, s: AudioStreamer, seconds: float) -> None:
        deadline = time.monotonic() + 5.0
        while s.position_seconds() < seconds and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertGreaterEqual(s.position_seconds(), seconds)

    def test_queued_audio_is_not_read_until_it_is_heard(self):
        s = self._started()
        self._push(s, HIGH, self.PREBUFFER)
        self._push(s, LOW, self.PREBUFFER)
        self._wait_until(s, WINDOW / s.effective_rate)
        self.assert_code(s.get_recent_samples(WINDOW), HIGH)
        self._wait_until(s, (self.PREBUFFER + 2 * WINDOW) / s.effective_rate)
        self.assert_code(s.get_recent_samples(WINDOW), LOW)

    def test_a_microphone_block_is_not_read_until_it_is_heard(self):
        s = self._started()
        s.noise_gate = 0.0
        for code in (HIGH, LOW):
            block = (_pcm(code, self.PREBUFFER) / 32767).astype(np.float32).reshape(-1, 1)
            s._mic_callback(block, self.PREBUFFER, None, None)
        self._wait_until(s, WINDOW / s.effective_rate)
        self.assert_code(s.get_recent_samples(WINDOW), HIGH)

    def test_a_seek_reads_the_old_audio_while_the_ring_still_plays_it(self):
        s = self._started()
        self._push(s, HIGH, self.PREBUFFER)
        self._wait_until(s, WINDOW / s.effective_rate)
        self._push(s, LOW, self.PREBUFFER)
        s.flush()
        self._push(s, LOW, CHUNK)
        self.assert_code(s.get_recent_samples(WINDOW), HIGH)

    def test_a_held_start_reads_silence(self):
        s = self._started(hold=True)
        self._push(s, HIGH, self.PREBUFFER)
        deadline = time.monotonic() + 5.0
        while not s._worker_parked and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(s._worker_parked)
        self.assert_silent(s.get_recent_samples(WINDOW))

    def test_a_crashed_worker_leaves_silence_rather_than_its_last_window(self):
        s = self._started()
        self._push(s, HIGH, self.PREBUFFER)
        self._wait_until(s, WINDOW / s.effective_rate)
        with self.assertLogs("c64cast.audio.audio", "ERROR"):
            with mock.patch.object(s.api, "write_memory_file", side_effect=OSError("link")):
                cast(Any, s._worker_thread).join(timeout=5.0)
        self.assertFalse(s.running)
        self.assert_silent(s.get_recent_samples(WINDOW))

    def test_a_stopped_streamer_reads_silence_and_restarts_silent(self):
        s = self._started()
        self._push(s, HIGH, self.PREBUFFER)
        self._wait_until(s, WINDOW / s.effective_rate)
        self._stop(s)
        self.assert_silent(s.get_recent_samples(WINDOW))
        with quiet_logging():
            s.start_for_external_source()
        self._push(s, LOW, self.PREBUFFER)
        self._wait_until(s, 1 / s.effective_rate)
        recent = s.get_recent_samples(SAMPLE_TAP_SIZE)
        self.assertFalse(np.any(recent > 0), "read the previous session's audio")
        self.assertTrue(np.any(recent < 0))


class RingPositionTest(HeardAssertions):
    """The read head's place in what landed, on a driven clock."""

    LEAD = 4096

    def setUp(self):
        self.clock = FrozenClock(100.0, "monotonic")
        patcher = mock.patch.object(audio_mod, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.s = _streamer()
        self.s.running = True

    def _land(self, code: int, n: int = CHUNK) -> None:
        self.s._note_ring_landed(self.s._worker_generation, n, 0, data=bytes([code]) * n)

    def _start_consumer(self) -> None:
        self.s.servo.reset_for_consumer_start(self.LEAD)
        self.s._mark_ring_clock()

    def test_the_window_moves_between_landings(self):
        self._land(HIGH, CHUNK)
        self._land(LOW, self.LEAD - CHUNK)
        self._start_consumer()
        self.assert_silent(self.s.get_recent_samples(WINDOW))
        self.clock.advance((CHUNK - 1) / self.s.effective_rate)
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)
        self._land(LOW)
        self.clock.advance((WINDOW + 1) / self.s.effective_rate)
        self.assert_code(self.s.get_recent_samples(WINDOW), LOW)

    def test_the_widest_window_fits_behind_a_full_ring_of_lead(self):
        self._land(HIGH, SAMPLE_TAP_SIZE)
        self._land(LOW, RING_BUFFER_SIZE)
        self.s.servo.ring_lead = float(RING_BUFFER_SIZE)
        self.assert_code(self.s.get_recent_samples(SAMPLE_TAP_SIZE + 1), HIGH)

    def test_a_landing_of_pad_reads_as_silence_when_it_plays(self):
        self._land(HIGH, self.LEAD)
        self.s._note_ring_landed(self.s._worker_generation, CHUNK, CHUNK)
        self.s.servo.ring_lead = float(CHUNK)
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)
        self.s.servo.ring_lead = 0.0
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def _pause_with_read_head_at(self, r_offset: int) -> None:
        self.s.read_consumer_ptr = lambda: RING_BUFFER_ADDR + r_offset  # type: ignore[method-assign]
        self.s._stomp_ring(RING_BUFFER_ADDR + self.LEAD, lambda: self.s.running)

    def test_a_pause_silences_what_the_ring_had_yet_to_play(self):
        self._land(HIGH, self.LEAD)
        self._pause_with_read_head_at(CHUNK)
        guard_end = self.LEAD - CHUNK - STOMP_GUARD_BYTES
        self.s.servo.ring_lead = float(guard_end)
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)
        self.s.servo.ring_lead = float(guard_end - WINDOW)
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def test_a_worker_superseded_in_a_pause_leaves_the_next_sessions_audio(self):
        self._land(HIGH, self.LEAD)
        self.s.read_consumer_ptr = lambda: RING_BUFFER_ADDR  # type: ignore[method-assign]
        self.s._stomp_ring(RING_BUFFER_ADDR + self.LEAD, mock.Mock(side_effect=[True, True, False]))
        self.s.servo.ring_lead = 0.0
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)


class ReuPumpTest(HeardAssertions):
    def setUp(self):
        self.clock = FrozenClock(100.0, "monotonic", sleep=lambda _s: None)
        patcher = mock.patch.object(audio_mod, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.s = _streamer(use_reu_pump=True)
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        with quiet_logging():
            self.s.stop()

    def _stage(self, track: bytes, **kw: Any) -> None:
        with quiet_logging():
            self.s.start_for_reu_staged(track, **kw)

    def _play(self, samples: int) -> None:
        self.clock.advance((samples + 0.5) / self.s.effective_rate)

    def test_a_staged_track_is_read_where_the_pump_plays_it(self):
        self._stage(bytes([HIGH]) * CHUNK + bytes([LOW]) * CHUNK)
        self.assert_silent(self.s.get_recent_samples(WINDOW))
        self._play(WINDOW)
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)
        self._play(CHUNK)
        self.assert_code(self.s.get_recent_samples(WINDOW), LOW)

    def test_a_track_shorter_than_the_window_reads_silence_before_its_start(self):
        self._stage(bytes([HIGH]) * (WINDOW // 2))
        self._play(WINDOW // 4)
        recent = self.s.get_recent_samples(WINDOW)
        self.assert_silent(recent[: -WINDOW // 4])
        self.assert_code(recent[-WINDOW // 4 :], HIGH)

    def test_a_staged_track_falls_silent_at_its_end(self):
        self._stage(bytes([HIGH]) * CHUNK)
        self._play(CHUNK + WINDOW // 2)
        recent = self.s.get_recent_samples(WINDOW)
        self.assert_code(recent[: WINDOW // 2], HIGH)
        self.assert_silent(recent[WINDOW // 2 :])
        self._play(WINDOW)
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def test_a_held_staged_track_reads_silence(self):
        track = bytes([HIGH]) * 2 * CHUNK
        self._stage(track)
        self._stop()
        self._stage(track, hold=True)
        self._play(CHUNK)
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def test_a_stopped_staged_track_reads_silence(self):
        self._stage(bytes([HIGH]) * CHUNK)
        self._play(CHUNK)
        self._stop()
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def _speak(self, code: int, n: int) -> None:
        block = (_pcm(code, n) / 32767).astype(np.float32).reshape(-1, 1)
        self.s._mic_callback_reu(block, n, None, None)

    def _start_mic(self) -> None:
        self.s.running = self.s._reu_pump_armed = True
        self.s.noise_gate = 0.0

    def test_a_microphone_on_the_pump_is_read_behind_both_rings(self):
        self._start_mic()
        self._speak(HIGH, CHUNK)
        self.assert_silent(self.s.get_recent_samples(WINDOW))
        self._speak(LOW, REU_MIC_BOOTSTRAP_BYTES + REU_MIC_RING_LEAD)
        self.assert_code(self.s.get_recent_samples(WINDOW), HIGH)

    def test_a_microphone_block_the_pump_never_got_is_not_read(self):
        self._start_mic()
        self._speak(HIGH, CHUNK)
        with (
            quiet_logging(),
            mock.patch.object(self.s.api, "reu_write", side_effect=OSError("link")),
        ):
            self._speak(LOW, REU_MIC_BOOTSTRAP_BYTES + REU_MIC_RING_LEAD)
        self.assert_silent(self.s.get_recent_samples(WINDOW))

    def test_a_staged_track_does_not_outlive_its_scene(self):
        self._stage(bytes([HIGH]) * 2 * CHUNK)
        self._stop()
        self._start_mic()
        self._play(CHUNK)
        self.assert_silent(self.s.get_recent_samples(WINDOW))


class DacDecodeLevelsTest(unittest.TestCase):
    def _round_trip_error(self, curve: np.ndarray | None) -> float:
        floats = np.linspace(-0.98, 0.98, 4001, dtype=np.float32)
        codes = encode_floats_to_dac(floats, dither=False, curve=curve)
        return float(np.abs(dac_decode_levels(curve)[codes] - floats).max())

    def test_linear_codes_decode_within_half_a_step(self):
        self.assertLess(self._round_trip_error(None), 0.5 / DAC_VOLUME_SCALE + 1e-3)

    def test_curve_bytes_decode_within_half_their_run(self):
        curve = np.frombuffer(MAHONEY_ULTISID, dtype=np.uint8)
        longest_run = int(np.bincount(curve).max())
        self.assertLess(self._round_trip_error(curve), (longest_run + 1) / DAC_AMP_SCALE)

    def test_a_tone_decodes_without_an_offset(self):
        # An offset of one part in fifty filled the lowest spectrum bar.
        tone = 0.8 * np.sin(np.arange(2048) * 2 * np.pi / 64).astype(np.float32)
        tables = {"linear": None, "ultisid": MAHONEY_ULTISID, "coarse": COARSE_CURVE}
        for name, table in tables.items():
            with self.subTest(curve=name):
                curve = None if table is None else np.frombuffer(table, dtype=np.uint8)
                codes = encode_floats_to_dac(tone, dither=False, curve=curve)
                self.assertLess(abs(float(dac_decode_levels(curve)[codes].mean())), 2e-3)

    def test_the_neutral_byte_is_exact_silence(self):
        curve = np.frombuffer(MAHONEY_ULTISID, dtype=np.uint8)
        for table in (None, curve):
            with self.subTest(curve=table is not None):
                neutral = encode_floats_to_dac(
                    np.zeros(1, dtype=np.float32), dither=False, curve=table
                )
                self.assertEqual(dac_decode_levels(table)[neutral[0]], 0.0)


class CurveStreamerTest(HeardAssertions):
    def test_a_companded_silence_reads_as_silence(self):
        s = AudioStreamer(cast(Ultimate64API, FakeAPI()), 12000, "NTSC", dac_table=MAHONEY_ULTISID)
        s.running = True
        s._note_ring_landed(s._worker_generation, CHUNK, CHUNK)
        s.servo.ring_lead = 0.0
        self.assert_silent(s.get_recent_samples(WINDOW))


if __name__ == "__main__":
    unittest.main()
