"""Where the sampler's output comes to rest (c64cast/audio/sampler.py).

A voice that stops, at a gate-off or at its length, goes on putting out its
last sample at the channel's volume until the next gate-on zeroes it
(sampler2.vhd). These tests run the sampler against a model of that output and
hold it to a fade to zero, with no jump on the way down or at the next start."""

from __future__ import annotations

import logging
import unittest
from collections.abc import Callable
from itertools import pairwise
from typing import Any, cast
from unittest import mock

import numpy as np
from test_sampler_deadline import CTRL, RING_BASE, _Channel, _Clock, _Queue, _Writer

from c64cast.audio import sampler as s

VOLUME = CTRL + s.REG_VOLUME
LEVEL = 100
PLAYING_OUTPUT = LEVEL * s.SAMPLER_VOLUME_MAX


class _PassingClock(_Clock):
    """A clock that sleeps pass."""

    def __init__(self) -> None:
        super().__init__()
        self.slept = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += seconds


class _Voice(_Channel):
    """`_Channel` with the output it puts out: the last sample played, held
    once the voice stops and zeroed by a gate-on, at the volume register.
    ``outputs`` is that output after each register write that landed, and
    ``register_writes`` counts the attempts, lost ones included."""

    def __init__(self, clock: _Clock, smp: s.UltimateAudioSampler) -> None:
        super().__init__(
            clock, ring=smp.ring_size, byte_rate=smp._actual_rate * smp.bps, bps=smp.bps
        )
        self.memory = np.zeros(self.ring, dtype=np.int8)
        self.sample_out = 0
        self.volume = 0
        self.outputs: list[int] = []
        self.register_writes = 0

    def advance(self) -> None:
        playing = self.state == "playing"
        super().advance()
        if playing and self.played:
            self.sample_out = int(self.memory[(self.played - 1) % self.ring])

    def reu_write(self, offset: int, data: bytes) -> None:
        super().reu_write(offset, data)
        at = offset - RING_BASE
        self.memory[at : at + len(data)] = np.frombuffer(data, dtype=np.int8)

    def write_regs(self, base_addr: str, *values: int) -> None:
        self._registers(base_addr, values, lambda: _Channel.write_regs(self, base_addr, *values))

    def write_memory(self, address: str, data_hex: str) -> None:
        values = tuple(bytes.fromhex(data_hex))
        self._registers(address, values, lambda: _Channel.write_memory(self, address, data_hex))

    def _registers(self, address: str, values: tuple[int, ...], send: Callable[[], None]) -> None:
        self.register_writes += 1
        mark, gates = self.write_loss_mark(), self.gates
        send()
        if self.writes_lost_since(mark):
            return
        if self.gates != gates:
            self.sample_out = 0
        registers = dict(enumerate(values, int(address, 16)))
        self.volume = registers.get(VOLUME, self.volume)
        self.outputs.append(self.output)

    @property
    def output(self) -> int:
        return self.sample_out * self.volume


class SamplerRestTest(unittest.TestCase):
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

    def _play_a_held_level(self) -> None:
        """Gate on a lead target of one loud level and play 0.2 s of it."""
        samples = np.full(2 * self.smp._lead_target, LEVEL * 256, dtype=np.int16)
        self.smp.push_samples(samples)
        self.smp.start(prebuffer_timeout=1.0)
        self._play(0.2)
        self.voice.outputs.clear()

    def _play(self, seconds: float) -> None:
        self.clock.now += seconds
        self.voice.advance()

    def _assert_faded_to_zero(self) -> None:
        outputs = [PLAYING_OUTPUT, *self.voice.outputs]
        largest = max(abs(b - a) for a, b in pairwise(outputs))
        self.assertLessEqual(largest, PLAYING_OUTPUT / s.FADE_STEPS + LEVEL)
        self.assertEqual(self.voice.output, 0)

    def test_the_channel_plays_at_full_volume(self):
        self._play_a_held_level()
        self.assertEqual(self.voice.output, PLAYING_OUTPUT)

    def test_stop_mid_sound_fades_to_zero(self):
        self._play_a_held_level()
        self.smp.stop()
        self.assertEqual(self.voice.state, "idle")
        self._assert_faded_to_zero()

    def test_the_fade_takes_under_a_tenth_of_a_second(self):
        self._play_a_held_level()
        self.smp.stop()
        self.assertGreater(self.clock.slept, 0)
        self.assertLess(self.clock.slept, 0.1)

    def test_the_next_start_puts_out_nothing_before_its_own_audio(self):
        # The voice still holds the last scene's sample, so a volume programmed
        # ahead of the gate-on puts it out again.
        self._play_a_held_level()
        self.smp.stop()
        self.voice.outputs.clear()
        self.smp.start(prebuffer_timeout=0.0)
        self.assertEqual(self.voice.state, "playing")
        self.assertEqual(set(self.voice.outputs), {0})
        self.assertEqual(self.voice.volume, s.SAMPLER_VOLUME_MAX)

    def test_a_pause_fades_to_zero_and_leaves_the_gate_on(self):
        self._play_a_held_level()
        self.smp.flush(silence_output=True)
        self.assertEqual(self.voice.state, "playing")
        self._assert_faded_to_zero()

    def test_a_pause_flushes_its_fade(self):
        self.assertEqual(self._flushes_of_a_pause_fade(), 1)

    def test_a_pause_does_not_flush_a_fade_the_link_lost(self):
        # Flushed after a loss, each pause on a dead link logged a "dma flush
        # failed" warning that confirmed nothing.
        self.assertEqual(self._flushes_of_a_pause_fade(lose=lambda: True), 0)

    def _flushes_of_a_pause_fade(self, lose: Callable[[], bool] | None = None) -> int:
        self._play_a_held_level()
        self.voice.lose = lose
        before = self.voice.flushes
        at_blank: list[int] = []
        with mock.patch.object(
            self.smp, "_blank", lambda _lo, _hi: at_blank.append(self.voice.flushes)
        ):
            self.smp.flush(silence_output=True)
        return at_blank[0] - before

    def test_a_restart_while_paused_stays_silent(self):
        self._play_a_held_level()
        self.smp.flush(silence_output=True)
        self._play(2.0)
        self.assertEqual(self.voice.state, "finished")
        with self.assertLogs("c64cast.audio.sampler", logging.WARNING):
            self.smp._restart_channel(self.smp._writer_gen)
        self.assertEqual(self.voice.state, "playing")
        self.assertEqual(self.voice.volume, 0)

    def test_a_stop_flushes_after_the_fade(self):
        self._play_a_held_level()
        volumes_at_flush: list[int] = []
        with mock.patch.object(
            self.voice, "flush", lambda: volumes_at_flush.append(self.voice.volume)
        ):
            self.smp.stop()
        self.assertEqual(volumes_at_flush, [0])

    def test_a_stop_while_paused_stays_silent(self):
        self._play_a_held_level()
        self.smp.flush(silence_output=True)
        self.voice.outputs.clear()
        self.smp.stop()
        self.assertEqual(set(self.voice.outputs), {0})

    def test_a_stop_after_a_lost_resume_does_not_raise_the_volume(self):
        # The restore went out and was charged lost at its flush, so the
        # channel is still muted: a fade from full volume would sound first.
        self._play_a_held_level()
        self.smp.flush(silence_output=True)
        with (
            mock.patch.object(self.voice, "write_memory", self._lose_quietly),
            self.assertLogs("c64cast.audio.sampler", logging.WARNING),
        ):
            self.smp.flush()
        self.voice.outputs.clear()
        self.smp.stop()
        self.assertEqual(self.voice.volume, 0)
        self.assertEqual(set(self.voice.outputs), {0})

    def _lose_quietly(self, _address: str, _data_hex: str) -> None:
        self.voice.dropped = True  # charged at the next flush

    def test_a_stop_on_a_dead_link_tries_the_gate_off_alone(self):
        # Every write on a dead link can wait out a dial.
        self._play_a_held_level()
        self.voice.down = True
        attempts = self.voice.register_writes
        self.smp.stop()
        self.assertEqual(self.voice.register_writes - attempts, 1)
        self.assertEqual(self.clock.slept, 0)

    def test_a_link_lost_during_the_fade_ends_it(self):
        self._play_a_held_level()
        attempts = self.voice.register_writes
        self.voice.lose = lambda: self.voice.register_writes - attempts > 3
        self.smp.stop()
        self.assertEqual(self.voice.register_writes - attempts, 4)

    def test_a_restart_after_an_outage_fades_the_sample_the_voice_stopped_on(self):
        # The voice ran into its deadline mid-sound and held it there; the
        # restart's gate-on would step the output to zero.
        self._play_a_held_level()
        self._play(2.0)
        self.assertEqual(self.voice.state, "finished")
        self.assertEqual(self.voice.output, PLAYING_OUTPUT)
        with self.assertLogs("c64cast.audio.sampler", logging.WARNING):
            self.smp._restart_channel(self.smp._writer_gen)
        self.assertEqual(self.voice.state, "playing")
        self._assert_faded_to_zero()
        self.assertEqual(self.voice.volume, s.SAMPLER_VOLUME_MAX)


if __name__ == "__main__":
    unittest.main()
