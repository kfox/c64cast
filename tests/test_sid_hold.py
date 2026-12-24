"""Tests for SidHold, which pauses a tune in place on the machine, and for the
two scenes that use it (WaveformScene and SidFileAudioSource)."""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any, cast
from unittest.mock import MagicMock, patch

from _fakes import (
    FakeAPI,
    FakeTime,
    bare_waveform_scene,
    fake_host_emu,
    lose_writes_to,
    make_psid,
    quiet_logging,
)

from c64cast._pollthread import PollThread
from c64cast.audio.audio_source import SidFileAudioSource
from c64cast.hw.api import REINIT_STUB_TEMPLATE, SID_PLAYER_MC_TEMPLATE
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.scenes import music_features
from c64cast.sid import sid_hold, waveform
from c64cast.sid.sid_hold import SidHold
from c64cast.sid.sid_host_emu import SidHostEmu
from c64cast.sid.sidemu import SIDEmulator

RTS = 0x60
SPIN_AT_1000 = (0x4C, 0x00, 0x10)
_VOLUME = 0x18


def _set_volume(value: int, base: int = 0xD400) -> tuple[int, ...]:
    """LDA #value / STA base+$18."""
    address = base + _VOLUME
    return (0xA9, value, 0x8D, address & 0xFF, address >> 8)


def _tune(play: tuple[int, ...] = (), init: tuple[int, ...] = (), **header) -> bytes:
    return make_psid(play=0x1000 + len(init) + 1, payload=(*init, RTS, *play, RTS), **header)


class PlayerVolumeTest(unittest.TestCase):
    """The C64-side player sets the volume after INIT, and so must the shadow
    an unfreeze puts back."""

    def test_the_shadow_holds_the_players_volume_over_inits(self):
        emu = SidHostEmu(_tune(init=_set_volume(0x00)))
        self.assertEqual(emu.regs()[_VOLUME], 0x0F)

    def test_plays_own_volume_wins(self):
        emu = SidHostEmu(_tune(play=_set_volume(0x17)))
        emu.tick_play()
        self.assertEqual(emu.regs()[_VOLUME], 0x17)

    def test_the_player_and_the_reinit_stub_write_that_volume(self):
        store = bytes(_set_volume(0x0F))
        self.assertIn(store, SID_PLAYER_MC_TEMPLATE)
        self.assertIn(store, REINIT_STUB_TEMPLATE)


class SilentWithoutPlayTest(unittest.TestCase):
    def test_an_ordinary_tune_is(self):
        self.assertTrue(SidHostEmu(_tune()).silent_without_play)

    def test_a_tune_with_its_own_nmi_is_not(self):
        # Rob Hubbard's Pygmies Revenge: digis from a CIA #2 NMI.
        set_nmi_vector = (0xA9, 0x20, 0x8D, 0x18, 0x03, 0xA9, 0x10, 0x8D, 0x19, 0x03)
        self.assertFalse(SidHostEmu(_tune(init=set_nmi_vector)).silent_without_play)

    def test_a_tune_whose_init_never_returns_is_not(self):
        spinner = make_psid(play=0x1003, payload=(*SPIN_AT_1000, RTS))
        with patch("c64cast.sid.sid_host_emu._INIT_DEADLINE_S", 0.0):
            self.assertFalse(SidHostEmu(spinner).silent_without_play)


class SidHoldTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.hold = SidHold(cast(C64Backend, self.api))
        self.poll = MagicMock(spec=PollThread)
        self.enterContext(patch.object(sid_hold, "PLAY_RETURN_S", 0.0))

    def _freeze(self, tune: bytes) -> bool:
        emu = SidHostEmu(tune)
        emu.tick_play()
        return self.hold.freeze(emu, self.poll)

    def test_a_freeze_stops_play_then_mutes_and_keeps_the_filter_mode(self):
        self.assertTrue(self._freeze(_tune(play=_set_volume(0x3C))))
        self.poll.stop.assert_called_once_with()
        self.assertEqual(
            self.api.ops,
            [("set_sid_play_enabled", False), ("write_regs", "D418", (0x30,))],
        )

    def test_an_unfreeze_puts_the_volume_back_before_play_runs(self):
        self._freeze(_tune(play=_set_volume(0x3C)))
        self.api.ops.clear()
        self.hold.unfreeze()
        self.assertEqual(
            self.api.ops,
            [("write_regs", "D418", (0x3C,)), ("set_sid_play_enabled", True)],
        )

    def test_every_chip_of_a_multi_sid_tune_is_muted_and_put_back(self):
        play = _set_volume(0x1A) + _set_volume(0x2B, base=0xD420)
        self._freeze(_tune(play=play, second_sid_addr=0xD420))
        self.assertEqual(self.api.regs, {"D418": (0x10,), "D438": (0x20,)})
        self.hold.unfreeze()
        self.assertEqual(self.api.regs, {"D418": (0x1A,), "D438": (0x2B,)})

    def test_the_mute_waits_for_a_play_already_running(self):
        order: list[object] = []
        self.api.flush = lambda timeout=5.0: order.append("flush")  # type: ignore[method-assign]
        self.api.write_regs = lambda base, *v: order.append("mute")  # type: ignore[method-assign]
        with patch.object(sid_hold, "time", FakeTime(sleep=lambda s: order.append("sleep"))):
            self._freeze(_tune())
        self.assertEqual(order, ["flush", "sleep", "mute", "flush"])

    def test_a_tune_that_would_play_on_is_left_alone(self):
        emu = fake_host_emu(silent_without_play=False)
        self.assertFalse(self.hold.freeze(emu, self.poll))
        self.poll.stop.assert_not_called()
        self.assertEqual(self.api.ops, [])

    def test_play_stood_still_from_one_write_landing_to_the_other(self):
        clock = [100.0]

        def land_what_is_queued(timeout=5.0):
            clock[0] += 0.25

        self.api.flush = land_what_is_queued  # type: ignore[method-assign]
        with patch.object(sid_hold, "time", FakeTime(time=lambda: clock[0], sleep=None)):
            self._freeze(_tune())
            clock[0] = 107.0
            self.assertEqual(self.hold.unfreeze(), 107.25 - 100.25)

    def test_a_lost_write_is_reported(self):
        lose_writes_to(self.api, 0xD418, times=1)
        with self.assertRaises(LinkError):
            self._freeze(_tune())
        self.hold.unfreeze()
        self.assertEqual(self.api.regs["D418"], (0x0F,))

    def test_a_lost_write_on_the_way_back_is_reported(self):
        self._freeze(_tune())
        lose_writes_to(self.api, 0xD418, times=1)
        with self.assertRaises(LinkError):
            self.hold.unfreeze()


class WaveformFreezeTest(unittest.TestCase):
    def _scene(self, **attrs) -> Any:
        api = FakeAPI()
        emulator = MagicMock()
        return bare_waveform_scene(
            **{
                "api": api,
                "_hold": MagicMock(spec=SidHold),
                "_host_emu": fake_host_emu(),
                "_poll": MagicMock(spec=PollThread),
                "_emulators": [emulator, MagicMock()],
                "_reg_lock": MagicMock(),
                "start_time": 100.0,
                "_sid_start_time": 99.0,
                "_silence_since": None,
                **attrs,
            }
        )

    def test_freeze_holds_the_tune_and_the_poll_that_follow_it_now(self):
        scene = self._scene()
        for held in (True, False):
            scene._hold.freeze.return_value = held
            self.assertIs(scene.freeze(), held)
        scene._hold.freeze.assert_called_with(scene._host_emu, scene._poll)

    def test_unfreeze_moves_every_clock_then_starts_the_poll(self):
        scene = self._scene(_silence_since=130.0)
        scene._hold.unfreeze.return_value = 10.25
        started_with: list[float] = []
        scene._poll.start.side_effect = lambda: started_with.append(scene._sid_start_time)
        scene.unfreeze(10.0)
        self.assertEqual(scene.start_time, 110.0)
        self.assertEqual(scene._silence_since, 140.0)
        # The host emulator follows PLAY, so it moves by what PLAY stood still.
        self.assertEqual(started_with, [109.25])
        for emulator in scene._emulators:
            emulator.advance_envelopes_through_pause.assert_called_once_with(10.25)

    def test_unfreeze_leaves_a_sounding_tune_unsilenced(self):
        scene = self._scene()
        scene._hold.unfreeze.return_value = 1.0
        scene.unfreeze(1.0)
        self.assertIsNone(scene._silence_since)


class EnvelopesThroughAPauseTest(unittest.TestCase):
    ATTACK_S = 0.5
    DECAY_S = 0.75

    def _voice_after(self, pause_s: float):
        regs = bytearray(25)
        regs[4], regs[5] = 0x11, 0xA9  # triangle + gate, sustain 0
        emu = SIDEmulator()
        emu.update_registers(bytes(regs))
        emu.advance_envelopes(self.ATTACK_S / 2)
        emu.advance_envelopes_through_pause(pause_s)
        return emu.voices[0]

    def test_a_note_caught_in_its_attack_has_died_away_by_the_resume(self):
        self.assertEqual(self._voice_after(10.0).envelope_level, 0.0)

    def test_the_decay_starts_when_the_attack_peaks(self):
        voice = self._voice_after(self.ATTACK_S / 2 + self.DECAY_S / 2)
        self.assertEqual(voice.envelope_state, "decay")
        self.assertAlmostEqual(voice.envelope_level, 0.5)

    def test_a_pause_shorter_than_the_attack_leaves_it_climbing(self):
        voice = self._voice_after(self.ATTACK_S / 4)
        self.assertEqual(voice.envelope_state, "attack")
        self.assertAlmostEqual(voice.envelope_level, 0.75)


class RealSceneTestCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        # Catch-up timing is asserted in test_waveform and test_music_features.
        self.enterContext(quiet_logging())
        self.enterContext(patch.object(sid_hold, "PLAY_RETURN_S", 0.0))

    def _write(self, sid: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        self.addCleanup(os.remove, path)
        with open(path, "wb") as f:
            f.write(sid)
        return path


class WaveformFreezeOnARealTuneTest(RealSceneTestCase):
    def _scene(self, **header):
        scene = waveform.WaveformScene(
            cast(C64Backend, self.api),
            None,
            file=self._write(_tune(play=_set_volume(0x1F), **header)),
            duration_s=60.0,
        )
        scene.setup()
        self.addCleanup(scene.teardown)
        self.assertFalse(scene.is_done)
        return scene

    def test_the_host_emulator_resumes_at_the_tick_it_stopped_at(self):
        scene = self._scene()
        self.assertTrue(scene.freeze())
        self.assertFalse(scene._poll.is_running())
        ticks = scene._ticks_done
        scene._hold._held_at -= 1000.0  # a long pause
        scene._sid_start_time -= 1000.0
        with patch.object(scene._poll, "start"):
            scene.unfreeze(1000.0)
        scene._poll_regs()
        self.assertLess(scene._ticks_done - ticks, 60)

    def test_a_freeze_after_a_subtune_cycle_holds_the_new_subtune(self):
        scene = self._scene(num_songs=2)
        self.assertIsNotNone(scene.cycle_style(cast(C64Backend, self.api)))
        self.assertTrue(scene.freeze())
        self.assertFalse(scene._poll.is_running())
        scene.unfreeze(0.0)
        self.assertTrue(scene._poll.is_running())

    def test_a_subtune_cycle_works_after_an_unfreeze(self):
        scene = self._scene(num_songs=2)
        scene.freeze()
        scene.unfreeze(0.0)
        self.assertEqual(scene.cycle_style(cast(C64Backend, self.api)), "song 2/2")
        self.assertEqual(self.api.cue_song_reinits, [2])
        self.assertTrue(scene._poll.is_running())


class SidFileAudioSourceFreezeTest(RealSceneTestCase):
    def _source(self, *, reactive: bool = True, tune: bytes | None = None) -> SidFileAudioSource:
        source = SidFileAudioSource(
            cast(C64Backend, self.api),
            self._write(tune or _tune(play=_set_volume(0x1F))),
            display_mode=MagicMock(is_bitmapped=False),
            reactive=reactive,
        )
        self.addCleanup(source.teardown)
        return source

    def test_the_tune_and_its_features_stop_and_carry_on(self):
        for reactive in (True, False):
            with self.subTest(reactive=reactive):
                source = self._source(reactive=reactive)
                source.setup()
                stream = source._features
                assert stream is not None and stream._poll is not None
                self.assertTrue(source.freeze())
                self.assertFalse(stream._poll.is_running())
                self.assertEqual(self.api.regs["D418"][0] & 0x0F, 0)
                source._hold._held_at -= 5.0
                started = stream._sid_start_time
                source.unfreeze(5.0)
                self.assertAlmostEqual(stream._sid_start_time - started, 5.0, delta=1.0)
                self.assertTrue(stream._poll.is_running())
                self.assertEqual(self.api.ops[-1], ("set_sid_play_enabled", True))

    def test_the_envelopes_run_on_through_the_pause(self):
        source = self._source()
        source.setup()
        source.freeze()
        stream = source._features
        assert stream is not None
        source._hold._held_at -= 5.0
        with (
            patch.object(stream, "_emulator") as emulator,
            patch.object(stream, "_poll"),
        ):
            source.unfreeze(5.0)
        advanced_by = emulator.advance_envelopes_through_pause.call_args.args[0]
        self.assertAlmostEqual(advanced_by, 5.0, delta=1.0)

    def test_without_the_stream_the_source_cannot_be_held(self):
        source = self._source()
        with patch.object(music_features.SidFeatureStream, "start", side_effect=RuntimeError("x")):
            source.setup()
        self.assertFalse(source.freeze())
        self.assertEqual([op for op in self.api.ops if op[0] == "set_sid_play_enabled"], [])


if __name__ == "__main__":
    unittest.main()
