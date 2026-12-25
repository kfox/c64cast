"""Host-side unit tests for MidiScene (c64cast/sid/midi_scene.py).

These exercise the pure logic — note→frequency math, voice allocation /
stealing, CC + pitch-wheel mapping, the SID register shadow + emulator feed,
the bitmap-oscilloscope info rows, config validation, and teardown — against
the shared FakeAPI. No MIDI hardware and no U64 are touched: `_open_port` is
patched out, and real `mido.Message` objects drive `_handle_msg` so
message-attribute access is covered.

Real-hardware behavior (sound out of the SID, the live oscilloscope on the
HDMI scaler) is covered separately by the Tier-2 smoke script, not here.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

# Typed as Any (mirroring midi_scene's own import guard) so pyright does not
# flag mido.Message access when the `midi` extra is absent; HAVE_MIDI gates the
# tests at runtime.
try:
    import mido as _mido

    mido: Any = _mido
    HAVE_MIDI = True
except ImportError:
    mido = None
    HAVE_MIDI = False

sys.path.insert(0, str(Path(__file__).parent))
from _fakes import (  # noqa: E402
    FakeAPI,
    FakeMidiDevices,
    FakeMidiPort,
    FakeTime,
    FrozenClock,
    sid_images,
    sid_is_audible,
    wait_for,
)

from c64cast import _midi  # noqa: E402
from c64cast._midi import MAX_DRAIN_WORK_S  # noqa: E402
from c64cast.hw.backend import TEENSYROM_PROFILE, ULTIMATE_PROFILE  # noqa: E402
from c64cast.hw.c64 import SID  # noqa: E402
from c64cast.sid import midi_scene, voice_scope  # noqa: E402
from c64cast.sid.midi_scene import MidiScene, _drain_budget_s, _note_to_sid_freq  # noqa: E402
from c64cast.sid.sidemu import primary_waveform  # noqa: E402
from c64cast.video.modes import DisplayMode  # noqa: E402

# Control-register byte index within the 7-byte voice block written by
# _program_voice (freq_lo, freq_hi, pw_lo, pw_hi, CONTROL, ad, sr).
_CTRL_IDX = 4

# Bitmap layout (bank 0): screen matrix at $0400, hires bitmap at $2000;
# 320 bytes per cell-row. The two info rows live at cell rows 22 (title) and
# 23 (meta); voice strips start at cell rows 0 / 7 / 14.
_SCREEN_BASE = 0x0400
_BITMAP_BASE = 0x2000
_TITLE_BITMAP = _BITMAP_BASE + 22 * 320
_TITLE_SCREEN = _SCREEN_BASE + 22 * 40
_META_BITMAP = _BITMAP_BASE + 23 * 320


def _bring_up_display(scene) -> None:
    """Run the bitmap bring-up pieces a full setup() would (VIC bank + charset
    + render buffers) without opening a MIDI port or starting threads."""
    scene._apply_vic_hires_bank()
    scene._alloc_scope_buffers()


def _make_scene(**kwargs) -> tuple[MidiScene, FakeAPI]:
    api = FakeAPI()
    scene = MidiScene(api, None, **kwargs)
    return scene, api


class _SpyMode:
    """Counts setup/teardown calls so we can assert MidiScene.teardown
    delegates to the base class (which calls display_mode.teardown) exactly
    once — a regression guard for the duplicated super().teardown() bug."""

    def __init__(self) -> None:
        self.setup_calls = 0
        self.teardown_calls = 0

    def setup(self, api) -> None:
        self.setup_calls += 1

    def teardown(self, api) -> None:
        self.teardown_calls += 1


class _FakePort:
    """Minimal mido-input stand-in: never yields a message, closes cleanly."""

    def __init__(self) -> None:
        self.closed = False

    def poll(self):
        return None

    def close(self) -> None:
        self.closed = True


class _ScriptedPort:
    """Hands out one queued batch of messages (mirroring a controller flood
    arriving at once), then nothing. The reader polls one message at a time."""

    def __init__(self, batch) -> None:
        self._pending = list(batch)
        self.closed = False

    def poll(self):
        return self._pending.pop(0) if self._pending else None

    def close(self) -> None:
        self.closed = True


@unittest.skipUnless(HAVE_MIDI, "mido not installed (midi extra)")
class _MidiTestCase(unittest.TestCase):
    """Base for all MidiScene tests; skipped wholesale when mido is
    unavailable (the scene + these tests both require the midi extra)."""


class NoteFreqTests(_MidiTestCase):
    def test_a4_reference_pitch(self):
        # A-4 (MIDI 69) = 440 Hz; reg = 440 * 2^24 / clock.
        self.assertEqual(_note_to_sid_freq(69, "NTSC"), 7217)
        self.assertEqual(_note_to_sid_freq(69, "PAL"), 7492)

    def test_clamps_to_16_bit(self):
        # Very high notes saturate the 16-bit frequency register.
        self.assertEqual(_note_to_sid_freq(127, "NTSC"), 0xFFFF)
        self.assertGreaterEqual(_note_to_sid_freq(0, "NTSC"), 0)

    def test_unrecognized_system_raises_rather_than_silently_picking_one(self):
        # cpu_clock() used to treat anything that is not "NTSC" as PAL, so a
        # typo'd system played every note ~3.7% flat with no diagnostic.
        with self.assertRaises(ValueError):
            _note_to_sid_freq(69, "bogus")


class VoiceAllocationTests(_MidiTestCase):
    def test_three_notes_use_three_distinct_voices(self):
        scene, _ = _make_scene()
        scene._note_on(60, 100)
        scene._note_on(64, 100)
        scene._note_on(67, 100)
        notes = [v.note for v in scene.voices]
        self.assertEqual(notes, [60, 64, 67])
        self.assertTrue(all(v.on for v in scene.voices))

    def test_fourth_note_steals_newest_keeps_pad(self):
        scene, _ = _make_scene()
        for n in (60, 64, 67):
            scene._note_on(n, 100)  # v0=60, v1=64, v2=67
        scene._note_on(72, 100)
        # The most-recently-started voice (v2=67) is stolen; the older pad
        # (60, 64) survives. 67 is suspended (still held).
        self.assertEqual({v.note for v in scene.voices if v.on}, {60, 64, 72})
        self.assertEqual([v.note for v in scene.voices], [60, 64, 72])
        self.assertEqual(scene._held, [60, 64, 67, 72])

    def test_steal_order_survives_a_zero_resolution_clock(self):
        # Allocation order must not depend on clock resolution: a coarse clock
        # gives a chord's note-ons one shared value, and `max()` would break the
        # tie toward the lowest index and steal the oldest pad voice. A frozen
        # clock is the strongest form of that condition.
        with mock.patch.object(midi_scene, "time", FrozenClock(1234.5)):
            scene, _ = _make_scene()
            for n in (60, 64, 67):
                scene._note_on(n, 100)
            scene._note_on(72, 100)
            self.assertEqual([v.note for v in scene.voices], [60, 64, 72])
            self.assertEqual({v.note for v in scene.voices if v.on}, {60, 64, 72})

    def test_suspended_note_resurfaces_on_release(self):
        # Hold a 3-note chord, tap a 4th (steals the newest = 67), release the
        # 4th — the suspended 67 must come back (no voice left silent).
        scene, _ = _make_scene()
        for n in (60, 64, 67):
            scene._note_on(n, 100)
        scene._note_on(72, 100)  # suspends 67 (newest voice)
        self.assertEqual({v.note for v in scene.voices if v.on}, {60, 64, 72})
        scene._note_off(72)  # 67 resurfaces
        self.assertEqual({v.note for v in scene.voices if v.on}, {60, 64, 67})
        self.assertTrue(all(v.on for v in scene.voices))

    def test_pad_plus_legato_melody_keeps_pad_voices_stable(self):
        # Regression for the reported glitch: hold a low F + C (pad), then play
        # an overlapping (legato) high F→G line repeatedly. The two pad voices
        # must NOT move/restart — only the third voice cycles.
        scene, _ = _make_scene()
        scene._note_on(41, 100)  # low F  -> v0
        scene._note_on(48, 100)  # C      -> v1
        for _ in range(3):
            scene._note_on(65, 100)  # high F -> v2
            scene._note_on(67, 100)  # G overlaps F -> steals v2 (F)
            scene._note_off(65)  # F lifts (already suspended)
            scene._note_off(67)  # G lifts -> v2 idle
            self.assertEqual(scene.voices[0].note, 41)
            self.assertEqual(scene.voices[1].note, 48)
            self.assertTrue(scene.voices[0].on and scene.voices[1].on)

    def test_hold_chord_play_melody_over_it(self):
        # Hold two notes, play single melody notes on top: the held pair stays,
        # the melody note takes the third voice and frees it on release.
        scene, _ = _make_scene()
        scene._note_on(48, 100)  # held bass
        scene._note_on(55, 100)  # held fifth
        for melody in (60, 62, 64):
            scene._note_on(melody, 100)
            self.assertEqual({v.note for v in scene.voices if v.on}, {48, 55, melody})
            scene._note_off(melody)
            self.assertEqual({v.note for v in scene.voices if v.on}, {48, 55})

    def test_releasing_suspended_note_is_silent_change(self):
        scene, api = _make_scene()
        for n in (60, 62, 64, 67):  # 67 steals v2(64); 64 suspended
            scene._note_on(n, 100)
        sounding = {v.note for v in scene.voices if v.on}
        self.assertNotIn(64, sounding)
        api.regs.clear()
        scene._note_off(64)  # release the suspended (silent) note
        self.assertEqual({v.note for v in scene.voices if v.on}, sounding)
        self.assertNotIn(64, scene._held)
        self.assertEqual(api.regs, {})  # no SID writes — it wasn't sounding

    def test_repeated_note_reuses_same_voice_and_retriggers(self):
        scene, _ = _make_scene()
        scene._note_on(60, 100)
        scene._note_on(60, 110)
        self.assertEqual(scene.voices[0].note, 60)
        self.assertEqual(scene.voices[0].velocity, 110)
        self.assertFalse(scene.voices[1].on)
        self.assertFalse(scene.voices[2].on)

    def test_note_off_ungates_and_clears_gate_bit(self):
        scene, api = _make_scene(waveform="pulse")
        scene._note_on(60, 100)
        ctrl_on = api.regs["D400"][_CTRL_IDX]
        self.assertEqual(ctrl_on, SID.WAVE_PULSE | SID.GATE)

        scene._note_off(60)
        self.assertFalse(scene.voices[0].on)
        ctrl_off = api.regs["D400"][_CTRL_IDX]
        self.assertEqual(ctrl_off, SID.WAVE_PULSE)  # gate bit cleared

    def test_note_off_for_unheld_note_is_noop(self):
        scene, _ = _make_scene()
        scene._note_on(60, 100)
        scene._note_off(72)  # never pressed
        self.assertTrue(scene.voices[0].on)


class HardRestartTests(_MidiTestCase):
    """The real SID re-attacks only on a gate 0→1 edge, so re-using an
    already-gated voice (re-press, steal, trill) must emit a gate-off first —
    otherwise the chip changes pitch but never re-triggers (silent note while
    the host-emulator waveform still moves)."""

    def _gate_off_op(self, scene, voice_idx):
        addr = f"{SID.voice_base(voice_idx) + SID.OFF_CONTROL:04X}"
        return ("write_memory", addr, f"{scene.waveform_bits:02X}")

    def test_re_press_emits_gate_off_edge_before_block(self):
        scene, api = _make_scene(waveform="pulse")
        scene._note_on(60, 100)  # fresh attack on idle v0 (gate 0→1)
        api.ops.clear()
        scene._note_on(60, 110)  # re-press same note → hard restart
        gate_off = self._gate_off_op(scene, 0)
        self.assertIn(gate_off, api.ops)
        block = next(i for i, o in enumerate(api.ops) if o[0] == "write_regs" and o[1] == "D400")
        self.assertLess(api.ops.index(gate_off), block)  # edge precedes block

    def test_steal_emits_gate_off_on_stolen_voice(self):
        scene, api = _make_scene(waveform="pulse")
        for n in (60, 64, 67):  # fills v0,v1,v2 (67 newest → v2)
            scene._note_on(n, 100)
        api.ops.clear()
        scene._note_on(72, 100)  # steals newest voice v2
        self.assertIn(self._gate_off_op(scene, 2), api.ops)

    def test_fresh_note_on_idle_voice_no_gate_off(self):
        scene, api = _make_scene(waveform="pulse")
        scene._note_on(60, 100)  # idle voice → single gate 0→1, no edge fix
        self.assertNotIn(self._gate_off_op(scene, 0), api.ops)


class ProgramVoiceTests(_MidiTestCase):
    def test_note_on_writes_full_voice_block(self):
        scene, api = _make_scene(waveform="sawtooth", pulse_width=2048, adsr=(0, 8, 12, 8))
        scene._note_on(60, 100)
        regs = api.regs["D400"]
        expected_freq = _note_to_sid_freq(60, "NTSC")
        self.assertEqual(
            regs,
            (
                expected_freq & 0xFF,
                (expected_freq >> 8) & 0xFF,
                2048 & 0xFF,
                (2048 >> 8) & 0x0F,
                SID.WAVE_SAWTOOTH | SID.GATE,
                (0 << 4) | 8,
                (12 << 4) | 8,
            ),
        )

    def test_voices_write_to_distinct_bases(self):
        scene, api = _make_scene()
        scene._note_on(60, 100)
        scene._note_on(64, 100)
        scene._note_on(67, 100)
        self.assertIn("D400", api.regs)  # voice 0
        self.assertIn("D407", api.regs)  # voice 1
        self.assertIn("D40E", api.regs)  # voice 2


class ControlChangeTests(_MidiTestCase):
    def test_cc7_sets_master_volume(self):
        scene, api = _make_scene()  # default filter_mode = lowpass (1)
        scene._control_change(7, 127)
        self.assertEqual(scene.master_volume, 15)
        self.assertEqual(api.memories["D418"], "0F")

    def test_cc7_preserves_the_mode_nibble_of_an_engaged_filter(self):
        scene, api = _make_scene(filter_cutoff=1024)
        scene._control_change(7, 127)
        self.assertEqual(api.memories["D418"], "1F")

    def test_cc1_modwheel_sweeps_pulse_width_on_all_voices(self):
        scene, api = _make_scene()
        scene._control_change(1, 127)
        self.assertEqual(scene.pulse_width, midi_scene._PW_MAX_AUDIBLE)
        pw = scene.pulse_width
        for base in ("D402", "D409", "D410"):  # base + OFF_PW_LO
            self.assertEqual(api.regs[base], (pw & 0xFF, (pw >> 8) & 0x0F))

    def test_cc1_modwheel_to_zero_stays_audible(self):
        # Regression: wheel-to-zero used to set pulse width to 0, which is
        # a silent 0%-duty pulse. It must now floor to an audible window.
        scene, _ = _make_scene()
        scene._control_change(1, 0)
        self.assertEqual(scene.pulse_width, midi_scene._PW_MIN_AUDIBLE)
        self.assertGreater(scene.pulse_width, 0)

    def test_cc1_modwheel_midpoint_near_square(self):
        scene, _ = _make_scene()
        scene._control_change(1, 64)
        # Mid-wheel should land near a 50% duty cycle (~2048).
        self.assertAlmostEqual(scene.pulse_width, 2048, delta=128)

    def test_cc74_sets_filter_cutoff(self):
        scene, api = _make_scene()
        scene._control_change(74, 127)
        expected_fc = (127 << 4) & 0x07FF
        self.assertEqual(scene.filter_cutoff, expected_fc)
        self.assertEqual(api.regs["D415"][:2], (expected_fc & 0x07, (expected_fc >> 3) & 0xFF))

    def test_cc74_engages_the_filter_below_open_and_bypasses_it_at_open(self):
        scene, api = _make_scene()
        for value, route_and_mode_vol in ((126, (0x07, 0x1F)), (127, (0x00, 0x0F))):
            with self.subTest(value=value):
                scene._control_change(74, value)
                self.assertEqual(api.regs["D415"][2:], route_and_mode_vol)

    def test_cc74_at_maximum_reads_open(self):
        scene, _ = _make_scene()
        for value, shown in ((126, "CUT 2016"), (127, "CUT OPEN")):
            with self.subTest(value=value):
                scene._control_change(74, value)
                self.assertIn(shown, scene._build_meta_line())

    def test_open_bandpass_and_highpass_stay_engaged(self):
        for mode, nibble in (("bandpass", 0x2), ("highpass", 0x4)):
            with self.subTest(mode=mode):
                scene, api = _make_scene(filter_mode=mode)
                scene._write_filter()
                self.assertEqual(api.regs["D415"][2:], (0x07, (nibble << 4) | 15))

    def test_unmapped_cc_is_ignored(self):
        scene, api = _make_scene()
        before = dict(api.memories)
        scene._control_change(99, 64)
        self.assertEqual(api.memories, before)

    def test_cc71_sets_resonance_and_routes_filter(self):
        scene, api = _make_scene()
        scene._control_change(midi_scene._CC_RESONANCE, 127)
        self.assertEqual(scene.filter_resonance, 15)
        # $D417 = (resonance << 4) | 0x07 (all 3 voices routed to the filter).
        self.assertEqual(api.regs["D415"][2:], ((15 << 4) | 0x07, 0x1F))

    def test_cc73_72_75_set_adsr(self):
        scene, api = _make_scene(adsr=(0, 8, 12, 8))
        scene._control_change(midi_scene._CC_ATTACK, 127)  # attack → 15
        scene._control_change(midi_scene._CC_DECAY, 0)  # decay → 0
        scene._control_change(midi_scene._CC_RELEASE, 64)  # release → 8
        self.assertEqual(scene.adsr[0], 15)
        self.assertEqual(scene.adsr[1], 0)
        self.assertEqual(scene.adsr[3], 8)
        # AD byte for voice 0 = (attack << 4) | decay.
        self.assertEqual(api.regs["D405"][0], (15 << 4) | 0)


class VelocityTests(_MidiTestCase):
    def test_velocity_drives_sustain_nibble(self):
        # Velocity → sustain (loudness): SR high nibble = velocity >> 3.
        scene, api = _make_scene(adsr=(0, 8, 12, 8))
        scene._note_on(60, 40)  # 40 >> 3 = 5
        sr = api.regs["D400"][6]
        self.assertEqual((sr >> 4) & 0xF, 5)
        self.assertEqual(sr & 0xF, 8)  # release unchanged
        scene._note_on(64, 120)  # 120 >> 3 = 15 (voice 1)
        self.assertEqual((api.regs["D407"][6] >> 4) & 0xF, 15)

    def test_release_keeps_release_nibble(self):
        scene, api = _make_scene(adsr=(0, 8, 12, 9))
        scene._note_on(60, 100)
        scene._note_off(60)
        # note_off clears the gate; release nibble (9) stays.
        ctrl = api.regs["D400"][4]
        self.assertEqual(ctrl & SID.GATE, 0)
        self.assertEqual(api.regs["D400"][6] & 0xF, 9)


class WaveformCycleTests(_MidiTestCase):
    def test_shift_cycles_waveform(self):
        scene, _ = _make_scene(waveform="pulse")
        # A uniform set cycles in lockstep (legacy single-waveform label).
        self.assertEqual(scene.cycle_style(scene.api), "waveform=sawtooth")
        self.assertEqual(scene.waveform, "sawtooth")
        self.assertEqual(scene.waveform_bits, SID.WAVE_SAWTOOTH)
        # The four singles come first, then combined waveforms (no wrap to
        # pulse at step 4 anymore — combos are now in the rotation).
        scene.cycle_style(scene.api)  # triangle
        scene.cycle_style(scene.api)  # noise
        label = scene.cycle_style(scene.api)  # pulse+triangle (first combo)
        self.assertEqual(scene.waveform, "pulse+triangle")
        self.assertEqual(scene.waveform_bits, SID.WAVE_PULSE | SID.WAVE_TRIANGLE)
        self.assertEqual(label, "waveform=pulse+triangle")
        self.assertEqual(scene.voice_wave_bits, [SID.WAVE_PULSE | SID.WAVE_TRIANGLE] * 3)

    def test_shift_preserves_per_voice_offsets(self):
        # Voices starting on different waveforms each advance one step and stay
        # distinct; the label switches to the per-voice form.
        scene, _ = _make_scene(voice_waveforms=["pulse", "sawtooth", "noise"])
        label = scene.cycle_style(scene.api)
        self.assertEqual(scene.voice_wave_names, ["sawtooth", "triangle", "pulse+triangle"])
        self.assertEqual(label, "waveforms=SAW/TRI/P+T")

    def test_shift_off_cycle_combos_advance_from_dominant_not_collapse(self):
        # Combos that aren't in _WAVEFORM_CYCLE (a noise combo, a 3-way) advance
        # from their dominant single waveform's slot instead of all resetting to
        # 'pulse' — so two distinct off-cycle voices stay distinct.
        scene, _ = _make_scene(
            voice_waveforms=["sawtooth+noise", "pulse+sawtooth+triangle", "triangle"]
        )
        scene.cycle_style(scene.api)
        # sawtooth+noise → dominant noise (idx 3) → next pulse+triangle;
        # pulse+sawtooth+triangle → dominant pulse (idx 0) → next sawtooth;
        # triangle (idx 2) → next noise.
        self.assertEqual(scene.voice_wave_names, ["pulse+triangle", "sawtooth", "noise"])
        self.assertEqual(len(set(scene.voice_wave_names)), 3)  # stayed distinct

    def test_cycle_reprograms_held_voice_with_new_waveform(self):
        scene, api = _make_scene(waveform="pulse")
        scene._note_on(60, 100)
        scene.cycle_style(scene.api)  # → sawtooth
        ctrl = api.regs["D400"][4]
        # Held voice keeps its gate but switches to the new waveform.
        self.assertEqual(ctrl, SID.WAVE_SAWTOOTH | SID.GATE)


class PitchWheelTests(_MidiTestCase):
    def test_pitch_bend_re_emits_frequency_for_gated_voices(self):
        scene, api = _make_scene()
        scene._note_on(60, 100)
        scene._pitchwheel(8192)  # full up = +2 semitones
        bent_freq = _note_to_sid_freq(62, "NTSC")
        self.assertEqual(api.regs["D400"], (bent_freq & 0xFF, (bent_freq >> 8) & 0xFF))

    def test_pitch_bend_skips_released_voices(self):
        scene, api = _make_scene()
        scene._note_on(60, 100)
        scene._note_off(60)
        api.regs.pop("D400", None)
        scene._pitchwheel(8192)
        # Voice 0 is released → no frequency re-emit.
        self.assertNotIn("D400", api.regs)

    def test_a_note_pressed_under_a_held_bend_sounds_bent(self):
        scene, api = _make_scene()
        scene._pitchwheel(8191)
        scene._note_on(60, 100)
        bent = _note_to_sid_freq(60 + 8191 / 8192.0 * 2.0, "NTSC")
        self.assertEqual(api.regs["D400"][:2], (bent & 0xFF, bent >> 8))

    def test_a_resurrected_note_keeps_the_held_bend(self):
        scene, api = _make_scene()
        for note in (60, 62, 64, 65):  # 65 steals voice 2, suspending 64
            scene._note_on(note, 100)
        scene._pitchwheel(-8192)
        scene._note_off(65)  # 64 resurrects on voice 2
        bent = _note_to_sid_freq(64 - 2.0, "NTSC")
        self.assertEqual(api.regs["D40E"][:2], (bent & 0xFF, bent >> 8))

    def test_multitimbral_bend_moves_only_its_channels_voice(self):
        scene, api = _make_scene(voice_mode="multitimbral")
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=0))
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=1))
        scene._handle_msg(mido.Message("pitchwheel", pitch=8191, channel=1))
        unbent = _note_to_sid_freq(60, "NTSC")
        bent = _note_to_sid_freq(60 + 8191 / 8192.0 * 2.0, "NTSC")
        self.assertEqual(api.regs["D400"][:2], (unbent & 0xFF, unbent >> 8))
        self.assertEqual(api.regs["D407"][:2], (bent & 0xFF, bent >> 8))

    def test_multitimbral_bend_on_an_unmapped_channel_is_ignored(self):
        scene, api = _make_scene(voice_mode="multitimbral")
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=0))
        scene._handle_msg(mido.Message("pitchwheel", pitch=8191, channel=9))
        unbent = _note_to_sid_freq(60, "NTSC")
        self.assertEqual(api.regs["D400"][:2], (unbent & 0xFF, unbent >> 8))


class HandleMsgDispatchTests(_MidiTestCase):
    def test_note_on_then_off_via_messages(self):
        scene, _ = _make_scene()
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100))
        self.assertTrue(scene.voices[0].on)
        scene._handle_msg(mido.Message("note_off", note=60, velocity=0))
        self.assertFalse(scene.voices[0].on)

    def test_note_on_velocity_zero_is_treated_as_note_off(self):
        scene, _ = _make_scene()
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100))
        scene._handle_msg(mido.Message("note_on", note=60, velocity=0))
        self.assertFalse(scene.voices[0].on)

    def test_control_change_message_routes(self):
        scene, api = _make_scene()
        scene._handle_msg(mido.Message("control_change", control=7, value=0))
        self.assertEqual(api.memories["D418"], "00")


class PerVoiceWaveformTests(_MidiTestCase):
    def test_parse_waveform_spec_single(self):
        bits, name = midi_scene.parse_waveform_spec("sawtooth")
        self.assertEqual(bits, SID.WAVE_SAWTOOTH)
        self.assertEqual(name, "sawtooth")

    def test_parse_waveform_spec_combo_is_canonical(self):
        # OR'd bits; canonical token order regardless of input order.
        bits, name = midi_scene.parse_waveform_spec("triangle+pulse")
        self.assertEqual(bits, SID.WAVE_PULSE | SID.WAVE_TRIANGLE)
        self.assertEqual(name, "pulse+triangle")

    def test_parse_waveform_spec_rejects_unknown(self):
        with self.assertRaises(ValueError):
            midi_scene.parse_waveform_spec("square")

    def test_per_voice_waveforms_each_voice_gets_its_own(self):
        scene, api = _make_scene(voice_waveforms=["pulse", "sawtooth", "triangle"])
        scene._note_on(60, 100)  # → voice 0
        scene._note_on(64, 100)  # → voice 1
        scene._note_on(67, 100)  # → voice 2
        self.assertEqual(api.regs["D400"][_CTRL_IDX], SID.WAVE_PULSE | SID.GATE)
        self.assertEqual(api.regs["D407"][_CTRL_IDX], SID.WAVE_SAWTOOTH | SID.GATE)
        self.assertEqual(api.regs["D40E"][_CTRL_IDX], SID.WAVE_TRIANGLE | SID.GATE)

    def test_combined_waveform_ors_the_bits(self):
        scene, api = _make_scene(voice_waveforms=["pulse+triangle", "sawtooth", "noise"])
        scene._note_on(60, 100)
        self.assertEqual(api.regs["D400"][_CTRL_IDX], SID.WAVE_PULSE | SID.WAVE_TRIANGLE | SID.GATE)

    def test_short_list_repeats_last_entry(self):
        scene, _ = _make_scene(voice_waveforms=["noise"])
        self.assertEqual(scene.voice_wave_names, ["noise", "noise", "noise"])

    def test_empty_list_falls_back_to_global_waveform(self):
        scene, _ = _make_scene(waveform="triangle")
        self.assertEqual(scene.voice_wave_names, ["triangle", "triangle", "triangle"])


class ProgramChangeTests(_MidiTestCase):
    # _PC_WAVEFORMS = (triangle, sawtooth, pulse, noise, pulse+triangle, ...)
    def test_shared_mode_sets_all_voices(self):
        scene, _ = _make_scene(waveform="pulse")
        scene._handle_msg(mido.Message("program_change", program=1))  # sawtooth
        self.assertEqual(scene.voice_wave_bits, [SID.WAVE_SAWTOOTH] * 3)
        self.assertEqual(scene.waveform, "sawtooth")

    def test_combo_program(self):
        scene, _ = _make_scene()
        scene._handle_msg(mido.Message("program_change", program=4))  # pulse+triangle
        self.assertEqual(scene.voice_wave_bits, [SID.WAVE_PULSE | SID.WAVE_TRIANGLE] * 3)

    def test_disabled_is_ignored(self):
        scene, _ = _make_scene(waveform="pulse", program_change=False)
        scene._handle_msg(mido.Message("program_change", program=3))  # noise
        self.assertEqual(scene.voice_wave_names, ["pulse", "pulse", "pulse"])

    def test_multitimbral_sets_only_the_channels_voice(self):
        scene, _ = _make_scene(voice_mode="multitimbral", waveform="pulse")
        # channel 1 (0-based) → voice 1; PC 3 = noise.
        scene._handle_msg(mido.Message("program_change", program=3, channel=1))
        self.assertEqual(scene.voice_wave_names, ["pulse", "noise", "pulse"])

    def _drive_reader_until(self, scene, batch, done, timeout_s=1.0):
        """Run one batch of messages through the real `_reader` thread.

        Every other test in this class hands its message straight to
        `_handle_msg`, so none of them can see whether the reader routes that
        type there at all."""
        scene._midi_port = _ScriptedPort(batch)
        stop = threading.Event()
        reader = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
        reader.start()
        deadline = time.time() + timeout_s
        while time.time() < deadline and not done():
            time.sleep(0.005)
        stop.set()
        reader.join(timeout=1.0)

    def test_the_reader_routes_program_change_to_the_dispatch(self):
        scene, _ = _make_scene(waveform="pulse")
        self._drive_reader_until(
            scene,
            [mido.Message("program_change", program=1)],  # sawtooth
            lambda: scene.waveform == "sawtooth",
        )
        self.assertEqual(scene.waveform, "sawtooth")
        self.assertEqual(scene.voice_wave_bits, [SID.WAVE_SAWTOOTH] * 3)

    def test_a_type_the_dispatch_does_not_handle_is_a_no_op(self):
        # The reader sends everything except the two coalesced controller types
        # to `_handle_msg`, so an unbranched type must fall through harmlessly
        # rather than raise on the reader thread.
        scene, api = _make_scene(waveform="pulse")
        self._drive_reader_until(
            scene,
            [mido.Message("aftertouch", value=64), mido.Message("program_change", program=1)],
            lambda: scene.waveform == "sawtooth",
        )
        self.assertEqual(scene.waveform, "sawtooth")
        self.assertTrue(api.ops, "the reader died before it reached the program change")


class MultitimbralTests(_MidiTestCase):
    def test_channels_route_to_fixed_voices(self):
        scene, _ = _make_scene(voice_mode="multitimbral")  # ch 1/2/3 → voice 0/1/2
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=0))
        scene._handle_msg(mido.Message("note_on", note=64, velocity=100, channel=2))
        self.assertEqual(scene.voices[0].note, 60)
        self.assertTrue(scene.voices[0].on)
        self.assertIsNone(scene.voices[1].note)
        self.assertEqual(scene.voices[2].note, 64)

    def test_unmapped_channel_is_ignored(self):
        scene, _ = _make_scene(voice_mode="multitimbral", voice_channels=[1, 2, 3])
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=9))
        self.assertTrue(all(not v.on for v in scene.voices))

    def test_monophonic_last_note_priority_and_lifo_resurrection(self):
        scene, _ = _make_scene(voice_mode="multitimbral")
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=0))
        scene._handle_msg(mido.Message("note_on", note=62, velocity=100, channel=0))
        self.assertEqual(scene.voices[0].note, 62)  # newest sounds
        scene._handle_msg(mido.Message("note_off", note=62, velocity=0, channel=0))
        self.assertTrue(scene.voices[0].on)  # held note resurrects
        self.assertEqual(scene.voices[0].note, 60)
        scene._handle_msg(mido.Message("note_off", note=60, velocity=0, channel=0))
        self.assertFalse(scene.voices[0].on)  # nothing held → idle


class ShadowEmulatorTests(_MidiTestCase):
    """The 25-byte $D400-$D418 register shadow + the host SIDEmulator it
    feeds — the data source for the oscilloscope (no py65 host emu)."""

    def test_note_on_updates_shadow_and_gates_emulator_voice(self):
        scene, _ = _make_scene(waveform="pulse")
        scene._note_on(60, 100)
        # Shadow voice 0 control byte = pulse waveform + gate.
        ctrl = scene._sid_shadow[0 * SID.BYTES_PER_VOICE + SID.OFF_CONTROL]
        self.assertEqual(ctrl, SID.WAVE_PULSE | SID.GATE)
        # Emulator mirrors it: voice 0 gated, freq matches the note, and the
        # gate edge put it into the attack phase.
        v = scene.emulator.voices[0]
        self.assertTrue(v.gated())
        self.assertEqual(v.freq, _note_to_sid_freq(60, scene.system))
        self.assertEqual(v.envelope_state, "attack")

    def test_note_off_releases_emulator_voice(self):
        scene, _ = _make_scene()
        scene._note_on(60, 100)
        scene._note_off(60)
        ctrl = scene._sid_shadow[0 * SID.BYTES_PER_VOICE + SID.OFF_CONTROL]
        self.assertEqual(ctrl & SID.GATE, 0)
        self.assertEqual(scene.emulator.voices[0].envelope_state, "release")

    def test_retrigger_reattacks_already_gated_voice(self):
        # Re-gating a still-gated voice (re-trigger / voice steal) shows no
        # off→on edge to update_registers, so MidiScene must flag a hard
        # re-attack — otherwise a plucked voice would flatline after decay.
        scene, _ = _make_scene()
        scene._note_on(60, 100)
        v = scene.emulator.voices[0]
        # Force it down into release-ish state then re-trigger the SAME voice
        # with a new note while it is still gated.
        v.envelope_level = 0.0
        v.envelope_state = "sustain"
        scene._note_on(60, 110)  # reuses voice 0 (note already playing)
        self.assertEqual(v.envelope_state, "attack")
        self.assertEqual(v.envelope_level, 0.0)

    def test_envelope_ticker_advances_held_note(self):
        scene, _ = _make_scene(adsr=(8, 8, 12, 8))  # slow-ish attack
        scene._note_on(60, 100)
        v = scene.emulator.voices[0]
        start = v.envelope_level
        scene._tick_envelopes()
        scene._tick_envelopes()
        self.assertGreater(v.envelope_level, start)


class PaintTests(_MidiTestCase):
    def test_process_frame_writes_voice_strips_and_info_rows(self):
        scene, api = _make_scene(waveform="pulse", master_volume=15)
        _bring_up_display(scene)
        scene._note_on(60, 100)
        self.assertTrue(scene.process_frame(0.0))
        # All three voice bitmap strips were drawn (cell rows 0 / 7 / 14).
        for cell_row in (0, 7, 14):
            self.assertIn(_BITMAP_BASE + cell_row * 320, api.regions)
        # Both info rows painted: bitmap glyphs + screen-RAM FG nibble.
        self.assertIn(_TITLE_BITMAP, set(api.regions))
        self.assertIn(_TITLE_SCREEN, api.regions)
        self.assertIn(_META_BITMAP, api.regions)
        # Title = per-voice waveform tags + master volume; controller row = live
        # CC values (the colored/gray strips convey per-voice activity).
        title = scene._build_title_line()
        self.assertIn("1:PUL", title)  # all three voices default to pulse
        self.assertIn("3:PUL", title)
        self.assertIn("VOL 15", title)
        ctl = scene._build_meta_line()
        self.assertIn("PW", ctl)
        self.assertIn("CUT", ctl)

    def test_voice_strip_grays_when_idle_colors_when_sounding(self):
        # A sounding voice paints its color; once released + decayed it repaints
        # gray. Change-detected via _voice_sounding.
        from c64cast.video.palette import C64_COLORS

        scene, api = _make_scene(voice_colors=["light green", "cyan", "yellow"])
        _bring_up_display(scene)
        scene._voice_sounding = [False, False, False]
        scene._note_on(60, 100)
        api.regions.clear()
        scene.process_frame(0.0)
        green = C64_COLORS["light green"]
        self.assertEqual(api.regions[_SCREEN_BASE], bytes([green << 4]) * 280)
        self.assertTrue(scene._voice_sounding[0])
        # Force the voice fully idle (released + envelope decayed) and re-render.
        scene._note_off(60)
        scene.emulator.voices[0].envelope_level = 0.0
        api.regions.clear()
        scene.process_frame(1.0)
        gray = C64_COLORS[voice_scope.IDLE_VOICE_COLOR]
        self.assertEqual(api.regions[_SCREEN_BASE], bytes([gray << 4]) * 280)
        self.assertFalse(scene._voice_sounding[0])

    def test_controller_line_reflects_cc_state(self):
        scene, _ = _make_scene()
        scene._control_change(midi_scene._CC_CUTOFF, 64)
        scene._control_change(midi_scene._CC_RESONANCE, 127)
        ctl = scene._build_meta_line()
        self.assertIn(f"RES {scene.filter_resonance:2d}", ctl)
        self.assertEqual(len(ctl), 40)  # _paint_text_row needs exactly 40

    def test_a_change_landing_mid_paint_is_painted_next_frame(self):
        scene, api = _make_scene()
        _bring_up_display(scene)
        build_title = scene._build_title_line

        def reader_changes_volume_mid_paint():
            line = build_title()
            scene._control_change(midi_scene._CC_VOLUME, 0)
            return line

        with mock.patch.object(scene, "_build_title_line", reader_changes_volume_mid_paint):
            scene.process_frame(0.0)
        api.regions.clear()
        scene.process_frame(1.0)
        self.assertIn(_TITLE_BITMAP, set(api.regions))

    def test_rows_painted_on_change_are_resent_after_a_lost_write(self):
        # c64cast#531: the info rows and strip colors are painted only when
        # they change, so after a write that may not have landed nothing else
        # would repaint them; a delivery_epoch move sends them again, once.
        scene, api = _make_scene()
        _bring_up_display(scene)
        scene._note_on(60, 100)
        scene.process_frame(0.0)
        scene.process_frame(1.0)
        api.regions.clear()
        api.delivery_epoch += 1
        scene.process_frame(2.0)
        for addr in (_TITLE_BITMAP, _TITLE_SCREEN, _META_BITMAP, _SCREEN_BASE):
            self.assertIn(addr, api.regions, hex(addr))
        api.regions.clear()
        scene.process_frame(3.0)
        self.assertNotIn(_TITLE_BITMAP, api.regions)
        self.assertNotIn(_SCREEN_BASE, api.regions)

    def test_info_rows_repaint_only_when_dirty(self):
        # The scope strips redraw every frame, but the change-detected text
        # rows repaint only on note/CC events — keeps DMA low.
        scene, api = _make_scene()
        _bring_up_display(scene)
        scene._note_on(60, 100)
        scene.process_frame(0.0)
        api.regions.clear()
        scene.process_frame(1.0)  # _dirty now False
        # Info rows NOT rewritten...
        self.assertNotIn(_TITLE_BITMAP, api.regions)
        self.assertNotIn(_TITLE_SCREEN, api.regions)
        self.assertNotIn(_META_BITMAP, api.regions)
        # ...but the scope strips are redrawn.
        self.assertIn(_BITMAP_BASE, api.regions)

    def test_default_knobs_take_fast_render_path(self):
        scene, _ = _make_scene()
        self.assertEqual(scene._voice_render_modes, ["fast", "fast", "fast"])
        self.assertTrue(scene._fast_path)

    def test_per_waveform_color_repaints_on_transition(self):
        scene, api = _make_scene(color_mode="per_waveform", waveform="pulse")
        _bring_up_display(scene)
        scene._note_on(60, 100)
        api.regions.clear()
        scene.process_frame(0.0)
        # Voice 0 went from "off" (-1) to pulse → its color cells repaint.
        self.assertEqual(scene._last_voice_wave[0], primary_waveform(SID.WAVE_PULSE | SID.GATE))
        self.assertIn(_SCREEN_BASE, api.regions)  # voice-0 FG nibble block


class ValidationTests(_MidiTestCase):
    def test_bad_waveform_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(waveform="square")

    def test_bad_adsr_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(adsr=(0, 8, 12))  # wrong length
        with self.assertRaises(ValueError):
            _make_scene(adsr=(0, 8, 12, 16))  # out of 0..15

    def test_out_of_range_scalars_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(pulse_width=5000)
        with self.assertRaises(ValueError):
            _make_scene(filter_cutoff=3000)
        with self.assertRaises(ValueError):
            _make_scene(master_volume=16)

    def test_bad_voice_mode_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(voice_mode="bogus")

    def test_bad_voice_waveform_token_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(voice_waveforms=["pulse+square"])

    def test_missing_midi_extra_raises(self):
        with mock.patch.object(midi_scene, "MIDI_AVAILABLE", False):
            with self.assertRaises(RuntimeError):
                _make_scene()

    def test_short_voice_colors_padded_to_three(self):
        scene, _ = _make_scene(voice_colors=["white"])
        self.assertEqual(len(scene.voice_color_names), SID.N_VOICES)

    def test_bad_scope_knobs_rejected(self):
        with self.assertRaises(ValueError):
            _make_scene(color_mode="rainbow")
        with self.assertRaises(ValueError):
            _make_scene(time_base="bogus")
        with self.assertRaises(ValueError):
            _make_scene(persistence="weird")
        with self.assertRaises(ValueError):
            _make_scene(scroll_columns=[1, 2])  # wrong length


class PortSelectionTests(_MidiTestCase):
    """_open_port name resolution (substring match / first-port / errors),
    exercised with mido patched so no real MIDI hardware is touched."""

    def _patch_mido(self, scene, names, opened):
        fake = mock.MagicMock()
        fake.get_input_names.return_value = names
        fake.open_input.side_effect = lambda n: opened.append(n) or _FakePort()
        # Port resolution lives in the shared c64cast._midi.open_input_port,
        # so the fake goes there, not on the scene's module.
        return mock.patch("c64cast._midi.mido", fake)

    def test_empty_port_picks_first(self):
        scene, _ = _make_scene(port="")
        opened: list[str] = []
        with self._patch_mido(scene, ["Port A", "Port B"], opened):
            scene._open_port()
        self.assertEqual(opened, ["Port A"])

    def test_no_ports_raises(self):
        scene, _ = _make_scene(port="")
        with self._patch_mido(scene, [], []):
            with self.assertRaises(RuntimeError):
                scene._open_port()

    def test_substring_match(self):
        scene, _ = _make_scene(port="keylab")
        opened: list[str] = []
        with self._patch_mido(scene, ["IAC Bus 1", "KeyLab mkII 49"], opened):
            scene._open_port()
        self.assertEqual(opened, ["KeyLab mkII 49"])

    def test_no_match_raises(self):
        scene, _ = _make_scene(port="nonexistent")
        with self._patch_mido(scene, ["IAC Bus 1"], []):
            with self.assertRaises(RuntimeError):
                scene._open_port()


class ReaderCoalescingTests(_MidiTestCase):
    """The reader must collapse a continuous-controller flood (wheel sweep)
    into a handful of SID writes instead of one-per-message, so normal
    controller use can't burst the DMA socket."""

    def _drain(self, scene, port) -> None:
        scene._midi_port = port
        stop = threading.Event()
        t = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
        t.start()
        deadline = time.time() + 1.0
        while time.time() < deadline and not any(
            op[0] == "write_regs" and op[1] == "D402" for op in scene.api.ops
        ):
            time.sleep(0.005)
        stop.set()
        t.join(timeout=1.0)

    def test_modwheel_flood_coalesced_to_few_writes(self):
        scene, api = _make_scene()
        # 256 mod-wheel messages (a fast sweep up and back down).
        batch = [
            mido.Message("control_change", control=1, value=v)
            for v in list(range(128)) + list(range(127, -1, -1))
        ]
        self._drain(scene, _ScriptedPort(batch))
        pw_writes = [op for op in api.ops if op[0] == "write_regs" and op[1] == "D402"]
        # 256 messages must NOT become 256 writes.
        self.assertGreaterEqual(len(pw_writes), 1)
        self.assertLessEqual(len(pw_writes), 5)

    def test_note_floods_are_still_applied_individually(self):
        # Notes are discrete musical events — they are NOT coalesced.
        scene, api = _make_scene()
        batch = []
        for _ in range(8):
            batch.append(mido.Message("note_on", note=60, velocity=100))
            batch.append(mido.Message("note_off", note=60))
        scene._midi_port = _ScriptedPort(batch)
        stop = threading.Event()
        t = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
        t.start()

        def voice_writes():
            return [op for op in api.ops if op[0] == "write_regs" and op[1] == "D400"]

        deadline = time.time() + 5.0
        while time.time() < deadline and len(voice_writes()) < 16:
            time.sleep(0.005)
        stop.set()
        t.join(timeout=1.0)
        # Each on/off reprograms voice 0 → ~16 writes, not collapsed to one.
        self.assertGreaterEqual(len(voice_writes()), 16)

    def test_coalescing_keeps_each_channels_bend(self):
        scene, api = _make_scene(voice_mode="multitimbral")
        batch = [
            mido.Message("note_on", note=60, velocity=100, channel=0),
            mido.Message("note_on", note=60, velocity=100, channel=1),
            mido.Message("pitchwheel", pitch=8191, channel=0),
            mido.Message("pitchwheel", pitch=-8192, channel=1),
        ]
        scene._midi_port = _ScriptedPort(batch)
        stop = threading.Event()
        t = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
        t.start()
        up = _note_to_sid_freq(60 + 8191 / 8192.0 * 2.0, "NTSC")
        down = _note_to_sid_freq(60 - 2.0, "NTSC")
        deadline = time.time() + 5.0
        while time.time() < deadline and api.regs.get("D407", (None,) * 2)[:2] != (
            down & 0xFF,
            down >> 8,
        ):
            time.sleep(0.005)
        stop.set()
        t.join(timeout=1.0)
        self.assertEqual(api.regs["D400"][:2], (up & 0xFF, up >> 8))
        self.assertEqual(api.regs["D407"][:2], (down & 0xFF, down >> 8))

    def test_shared_mode_coalescing_applies_the_last_bend_from_any_channel(self):
        scene, api = _make_scene()
        batch = [
            mido.Message("note_on", note=60, velocity=100, channel=0),
            mido.Message("pitchwheel", pitch=8191, channel=0),
            mido.Message("pitchwheel", pitch=-8192, channel=1),
            mido.Message("pitchwheel", pitch=0, channel=0),
        ]
        scene._midi_port = _ScriptedPort(batch)
        stop = threading.Event()
        t = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
        t.start()
        unbent = _note_to_sid_freq(60, "NTSC")
        deadline = time.time() + 5.0
        # A pass that runs past its drain budget splits the bends across two
        # flushes, so the wait is for the final value, not a write count.
        while time.time() < deadline and (
            sum(op[0] == "write_regs" and op[1] == "D400" for op in api.ops) < 2
            or api.regs["D400"][:2] != (unbent & 0xFF, unbent >> 8)
        ):
            time.sleep(0.005)
        stop.set()
        t.join(timeout=1.0)
        self.assertEqual(api.regs["D400"][:2], (unbent & 0xFF, unbent >> 8))


class _CostlyAPI(FakeAPI):
    """A FakeAPI whose link writes cost what its own profile says they cost.

    The stock FakeAPI answers every write instantly, which makes the drain's
    work budget invisible: the whole reason MidiScene sizes its own budget is
    that one `write_regs` on an Ultimate outlasts `poll_pending`'s default. The
    charge lands on a dict the test also reads `_midi.time.monotonic` from, so
    the drain's clock and the writes it is paying for share one timeline and
    the test spends none of it in real time.
    """

    def __init__(self, clock: dict[str, float]) -> None:
        super().__init__()
        self._clock = clock

    def _charge(self, nbytes: int) -> None:
        self._clock["now"] += self.profile.write_cost_s(nbytes)

    def write_memory(self, addr, data_hex):
        self._charge(len(data_hex) // 2)
        super().write_memory(addr, data_hex)

    def write_regs(self, base, *vals):
        self._charge(len(vals))
        super().write_regs(base, *vals)


class ReaderWorkBudgetTests(_MidiTestCase):
    """`poll_pending`'s default work budget is sized for a consumer whose
    per-message cost is microseconds. MidiScene is not one: `_handle_msg`
    reaches `_program_voice`, which blocks on the link inside the drain. So the
    scene sizes its own budget, and these pin both halves — the number, and the
    reader actually spending it."""

    def test_an_ultimate_write_already_outlasts_the_shared_default_budget(self):
        # The premise the per-caller budget exists for, against the two constants
        # that state it: they live in modules that know nothing of each other. If
        # the default budget ever passes the Ultimate's measured per-write floor,
        # MidiScene no longer needs a budget of its own.
        self.assertGreater(ULTIMATE_PROFILE.write_cost_floor_s, MAX_DRAIN_WORK_S)

    def test_a_cheap_link_keeps_the_shared_default_budget(self):
        # A TeensyROM write is 0.287 ms, so a chord of worst-case notes fits the
        # shared default. Per-caller sizing must never be tighter than that default.
        self.assertEqual(_drain_budget_s(TEENSYROM_PROFILE), MAX_DRAIN_WORK_S)

    def test_a_note_flood_retires_a_chord_per_pass_not_one_message(self):
        # With writes costing what the profile says, the default budget releases
        # the pass after message one. The scene's budget buys back a chord.
        clock = {"now": 1000.0}
        api = _CostlyAPI(clock)
        scene = MidiScene(api, None)
        batch = []
        for _ in range(_midi.MAX_MSGS_PER_DRAIN):
            batch.append(mido.Message("note_on", note=60, velocity=100))
            batch.append(mido.Message("note_off", note=60))
        scene._midi_port = _ScriptedPort(batch)

        per_pass: list[int] = []
        real_poll_pending = midi_scene.poll_pending

        def counting_poll_pending(port, stop, **kwargs):
            retired = 0
            for msg in real_poll_pending(port, stop, **kwargs):
                retired += 1
                yield msg
            per_pass.append(retired)

        stop = threading.Event()
        with (
            mock.patch.object(_midi, "time", FakeTime(monotonic=lambda: clock["now"])),
            mock.patch.object(midi_scene, "poll_pending", counting_poll_pending),
        ):
            reader = threading.Thread(target=scene._reader, args=(stop,), daemon=True)
            reader.start()
            deadline = time.time() + 2.0
            while time.time() < deadline and sum(per_pass) < len(batch):
                time.sleep(0.005)
            stop.set()
            reader.join(timeout=1.0)

        # Every message was retired, and the fullest pass carried a chord's worth.
        # One write per note message at 5.2 ms against a 31.2 ms budget retires 7
        # (the accumulated clock lands a hair under the product). The band is wide
        # enough not to depend on that last message, narrow enough to fail on 4
        # (a chord's budget halved) and on 13 (doubled).
        self.assertEqual(sum(per_pass), len(batch))
        self.assertGreaterEqual(max(per_pass), 5)
        self.assertLessEqual(max(per_pass), 9)


class UnpluggedControllerTests(_MidiTestCase):
    """rtmidi reports an unplugged controller only by dropping its port from
    the input list, so a key held at that moment never sends its note-off and
    its voice stays gated until something else lets go of it."""

    PORT = "Keys MIDI 1"
    VOICE_BASES = ("D400", "D407", "D40E")

    def _scene(self, **kwargs) -> tuple[MidiScene, FakeAPI]:
        scene, api = _make_scene(**kwargs)
        scene._opened_port_name = self.PORT
        return scene, api

    def _check(self, scene, names) -> None:
        with mock.patch.object(_midi, "mido") as fake:
            fake.get_input_names.return_value = names
            scene._port_watch.check()

    def _gated(self, api, voice: int) -> bool:
        return bool(api.regs[self.VOICE_BASES[voice]][_CTRL_IDX] & SID.GATE)

    def test_every_sounding_voice_is_gated_off_when_the_port_disappears(self):
        scene, api = self._scene()
        for note in (60, 64, 67):
            scene._handle_msg(mido.Message("note_on", note=note, velocity=100))
        with self.assertLogs("c64cast.sid.midi_scene", level="WARNING") as logs:
            self._check(scene, ["IAC Driver Bus 1"])
        self.assertEqual([self._gated(api, v) for v in range(SID.N_VOICES)], [False] * 3)
        self.assertFalse(any(v.on for v in scene.voices))
        self.assertIn(self.PORT, logs.output[0])

    def test_a_key_held_at_the_unplug_is_not_resurrected_by_a_later_release(self):
        scene, _api = self._scene()
        for note in (60, 64, 67):
            scene._note_on(note, 100)
        with self.assertLogs("c64cast.sid.midi_scene", level="WARNING"):
            self._check(scene, [])
        scene._note_on(72, 100)
        scene._note_off(72)
        self.assertFalse(any(v.on for v in scene.voices))

    def test_a_multitimbral_voice_is_released_too(self):
        scene, api = self._scene(voice_mode="multitimbral")
        scene._handle_msg(mido.Message("note_on", note=60, velocity=100, channel=1))
        with self.assertLogs("c64cast.sid.midi_scene", level="WARNING"):
            self._check(scene, [])
        self.assertFalse(self._gated(api, 1))
        self.assertEqual(scene._mt_held, [[], [], []])

    def test_a_present_port_releases_nothing(self):
        scene, api = self._scene()
        scene._note_on(60, 100)
        self._check(scene, [self.PORT])
        self.assertTrue(self._gated(api, 0))

    def test_the_running_scene_releases_on_its_own_and_again_on_its_next_lap(self):
        names = [self.PORT]
        released = threading.Event()
        with (
            mock.patch.object(_midi, "mido") as fake,
            mock.patch.object(_midi, "PORT_WATCH_INTERVAL_S", 0.01),
            mock.patch.object(
                MidiScene,
                "_release_all_voices",
                autospec=True,
                side_effect=lambda _scene: released.set(),
            ),
            self.assertLogs("c64cast.sid.midi_scene", level="WARNING") as logs,
        ):
            fake.get_input_names.side_effect = lambda: list(names)
            scene, _api = self._scene()
            for _lap in range(2):
                with mock.patch.object(
                    scene,
                    "_open_port",
                    side_effect=lambda: setattr(scene, "_midi_port", _FakePort()),
                ):
                    scene.setup()
                try:
                    names[:] = []
                    self.assertTrue(released.wait(2.0))
                finally:
                    scene.teardown()
                released.clear()
                names[:] = [self.PORT]
        self.assertEqual(len(logs.output), 2)


class ReplugTests(_MidiTestCase):
    """A keyboard unplugged and plugged back in mid-scene must not need a
    restart, on any platform: the reader reopens its port when it comes back."""

    PORT = "Keys MIDI 1"
    LOG = "c64cast.sid.midi_scene"

    def setUp(self):
        self.before = mido.Message("note_on", note=60, velocity=100)
        self.after = mido.Message("note_on", note=64, velocity=100)

    def _running_reader(self, devices: FakeMidiDevices, old: FakeMidiPort):
        scene, _api = _make_scene()
        scene._opened_port_name = self.PORT
        scene._midi_port = old
        seen: list[Any] = []
        scene._handle_msg = seen.append  # type: ignore[method-assign]
        patcher = devices.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        scene._reader_poll.start()
        self.addCleanup(scene._reader_poll.stop)
        self.assertTrue(wait_for(lambda: seen == [self.before]))
        return scene, seen

    def _replug(self, scene, devices: FakeMidiDevices) -> None:
        with self.assertLogs(self.LOG, level="WARNING"):
            devices.unplug(scene._port_watch)
        devices.replug(scene._port_watch)

    def test_the_reader_reads_the_reopened_port_and_teardown_closes_it(self):
        old, fresh = FakeMidiPort(self.before), FakeMidiPort(self.after)
        devices = FakeMidiDevices(self.PORT, [fresh])
        scene, seen = self._running_reader(devices, old)
        with self.assertLogs(self.LOG, level="INFO") as logs:
            self._replug(scene, devices)
            self.assertTrue(wait_for(lambda: seen == [self.before, self.after]), seen)
        self.assertIn("reconnected", logs.output[-1])
        self.assertEqual(devices.opened, [self.PORT])
        self.assertTrue(old.closed)
        self.assertFalse(old.polled_after_close)
        scene.teardown()
        self.assertTrue(fresh.closed)

    def test_teardown_closes_a_port_reopened_before_the_reader_stopped(self):
        old, fresh = FakeMidiPort(self.before), FakeMidiPort(self.after)
        devices = FakeMidiDevices(self.PORT, [fresh])
        scene, _seen = self._running_reader(devices, old)
        stop_reader = scene._reader_poll.stop

        def replug_then_stop_reader() -> None:
            with self.assertLogs(self.LOG, level="INFO"):
                self._replug(scene, devices)
                self.assertTrue(wait_for(lambda: scene._midi_port is fresh))
            stop_reader()

        scene._reader_poll.stop = replug_then_stop_reader  # type: ignore[method-assign]
        scene.teardown()
        self.assertTrue(fresh.closed)

    def test_a_failed_reopen_is_retried_on_the_next_return(self):
        old, fresh = FakeMidiPort(self.before), FakeMidiPort(self.after)
        devices = FakeMidiDevices(self.PORT, [OSError("gone again"), fresh])
        scene, seen = self._running_reader(devices, old)
        with self.assertLogs(self.LOG, level="WARNING") as logs:
            self._replug(scene, devices)
            self.assertTrue(wait_for(lambda: len(logs.output) == 1))
        self.assertIn("plug it in again to retry", logs.output[0])
        self.assertTrue(old.closed)
        self.assertIsNone(scene._midi_port)

        with self.assertLogs(self.LOG, level="INFO"):
            self._replug(scene, devices)
            self.assertTrue(wait_for(lambda: seen == [self.before, self.after]), seen)
        self.assertEqual(devices.opened, [self.PORT, self.PORT])
        self.assertIs(scene._midi_port, fresh)


class LifecycleTests(_MidiTestCase):
    def test_status_repaint_rate_is_capped(self):
        # The text status block is rate-capped below the 60 fps system
        # default so per-note screen pushes don't burst the DMA socket.
        scene, _ = _make_scene()
        fps = scene.target_fps
        assert fps is not None
        self.assertLessEqual(fps, 30.0)

    def test_teardown_delegates_to_base_exactly_once(self):
        # Scene.teardown is the only thing that touches display_mode, so counting
        # its invocations proves the chain runs once (it was called twice).
        scene, api = _make_scene()
        spy = _SpyMode()
        scene.display_mode = cast(DisplayMode, spy)
        scene.teardown()
        self.assertEqual(spy.teardown_calls, 1)
        # SID is silenced on the way out so the next scene starts clean.
        self.assertIn("SILENCE", api.regs)

    def test_a_failing_silence_does_not_starve_the_display_restore(self):
        def link_down(*args, **kwargs) -> None:
            raise RuntimeError("DMA link down")

        scene, api = _make_scene()
        scene._apply_vic_hires_bank()
        self.assertEqual(api.memories.get("D018"), "18")
        api.silence_sid = link_down  # type: ignore[method-assign]
        with self.assertLogs("c64cast.sid.midi_scene", level="ERROR"):
            scene.teardown()
        self.assertEqual(api.memories.get("D018"), "14")

    def test_the_midi_port_closes_before_the_sid_is_silenced(self):
        order: list[str] = []
        scene, api = _make_scene()
        scene._midi_port = SimpleNamespace(close=lambda: order.append("port close"))
        api.silence_sid = lambda: order.append("SID silence")  # type: ignore[method-assign]

        scene.teardown()

        self.assertEqual(order, ["port close", "SID silence"])

    def test_teardown_leaves_d018_on_the_char_mode_default(self):
        # The scope ran in hires ($18). Teardown hands the next scene the
        # char-mode matrix pointer, not the bitmap layout it was using.
        scene, api = _make_scene()
        scene._apply_vic_hires_bank()
        self.assertEqual(api.memories.get("D018"), "18")
        scene.teardown()
        # The literal is the point: comparing against VIC.D018_CHAR_DEFAULT
        # compares teardown's write to the constant it wrote it from, which
        # stayed green with that constant set to the hires $18. $14 = matrix at
        # bank+$0400, chargen at +$1000, bitmap bit clear; test_voice_scope pins
        # the constant to it.
        self.assertEqual(api.memories.get("D018"), "14")

    def test_the_scene_ends_at_duration_s(self):
        scene, _ = _make_scene()
        scene.duration_s = 40.0
        with mock.patch.object(
            scene,
            "_open_port",
            side_effect=lambda: setattr(scene, "_midi_port", _FakePort()),
        ):
            scene.setup()
        try:
            self.assertTrue(scene.process_frame(scene.start_time + 39.0))
            self.assertFalse(scene.process_frame(scene.start_time + 40.0))
        finally:
            scene.teardown()

    def test_setup_programs_sid_and_starts_reader(self):
        scene, api = _make_scene(filter_mode="lowpass", master_volume=15)
        # Avoid touching real MIDI hardware: install a stub port.
        with mock.patch.object(
            scene,
            "_open_port",
            side_effect=lambda: setattr(scene, "_midi_port", _FakePort()),
        ):
            scene.setup()
        try:
            # Global SID program: the open lowpass is bypassed, so $D417 routes
            # no voice and $D418 carries only the master volume.
            self.assertEqual(api.regs["D415"], (0x07, 0xFF, 0x00, 0x0F))
            # Per-voice pre-program ran (pw + waveform, gate off) for all 3.
            for base in ("D402", "D409", "D410"):
                self.assertIn(base, api.regs)
            self.assertTrue(scene._reader_poll.is_running())
        finally:
            scene.teardown()
        self.assertFalse(scene._reader_poll.is_running())

    def test_setup_drains_every_envelope_before_raising_the_volume(self):
        # A blank scene's $D418 DAC leaves the voices at sustain 15 / release 15
        # (a 24 s tail) under a muted $D418; raising the volume first plays it.
        scene, api = _make_scene(adsr=(0, 8, 12, 8), master_volume=15)
        with (
            mock.patch.object(
                midi_scene.time, "sleep", side_effect=lambda s: api.ops.append(("sleep", s))
            ),
            mock.patch.object(
                scene, "_open_port", side_effect=lambda: setattr(scene, "_midi_port", _FakePort())
            ),
        ):
            scene.setup()
        self.addCleanup(scene.teardown)

        volume_at = next(i for i, op in enumerate(api.ops) if op[:2] == ("write_regs", "D415"))
        before = api.ops[:volume_at]
        sleeps = [i for i, op in enumerate(before) if op[0] == "sleep"]
        self.assertTrue(sleeps, "no envelope drain before $D418")
        self.assertGreaterEqual(before[sleeps[-1]][1], 0.04)
        for base in ("D402", "D409", "D410"):
            drained = [
                i
                for i, op in enumerate(before)
                if op[:2] == ("write_regs", base)
                and not op[2][2] & SID.GATE
                and op[2][4] & 0x0F == 0
            ]
            self.assertTrue(drained and drained[0] < sleeps[-1], base)

    def _lap(self, scene) -> None:
        with mock.patch.object(
            scene,
            "_open_port",
            side_effect=lambda: setattr(scene, "_midi_port", _FakePort()),
        ):
            scene.setup()
        self.addCleanup(scene.teardown)

    def test_a_relapped_scene_does_not_resurrect_notes_held_at_its_last_teardown(self):
        # A looping playlist tears a scene down and sets the same instance up
        # again; note-offs sent between the two never reach a reader.
        scene, _ = _make_scene()
        self._lap(scene)
        for note in (60, 62, 64):
            scene._note_on(note, 100)
        scene.teardown()
        self._lap(scene)
        scene._note_on(67, 100)
        scene._note_off(67)
        self.assertEqual([v.on for v in scene.voices], [False, False, False])
        for idx in range(SID.N_VOICES):
            ctrl = scene._sid_shadow[idx * SID.BYTES_PER_VOICE + SID.OFF_CONTROL]
            self.assertFalse(ctrl & SID.GATE, idx)

    def test_a_relapped_scene_starts_unbent(self):
        scene, api = _make_scene()
        self._lap(scene)
        scene._pitchwheel(8191)
        scene.teardown()
        self._lap(scene)
        scene._note_on(60, 100)
        unbent = _note_to_sid_freq(60, "NTSC")
        self.assertEqual(api.regs["D400"][:2], (unbent & 0xFF, unbent >> 8))


class FreezeTests(_MidiTestCase):
    """A paused scene plays on unheard, so a resume sounds as if there had been
    no pause."""

    CHORD = [
        lambda: mido.Message("note_on", note=60, velocity=100),
        lambda: mido.Message("note_on", note=64, velocity=80),
    ]
    WHILE_PAUSED = [
        lambda: mido.Message("note_off", note=60),
        lambda: mido.Message("note_on", note=67, velocity=127),
        lambda: mido.Message("note_on", note=67, velocity=90),
        lambda: mido.Message("control_change", control=7, value=80),
        lambda: mido.Message("control_change", control=1, value=30),
        lambda: mido.Message("control_change", control=74, value=50),
        lambda: mido.Message("control_change", control=71, value=90),
        lambda: mido.Message("control_change", control=72, value=20),
        lambda: mido.Message("program_change", program=1),
        lambda: mido.Message("pitchwheel", pitch=4000),
    ]

    def _held_chord(self, **kwargs) -> tuple[MidiScene, FakeAPI]:
        scene, api = _make_scene(**kwargs)
        scene._preprogram_voices()
        scene._program_global_sid()
        for message in self.CHORD:
            scene._handle_msg(message())
        return scene, api

    def test_a_freeze_cuts_a_held_chord_and_leaves_its_gates_on(self):
        scene, api = self._held_chord()
        self.assertTrue(sid_is_audible(list(sid_images(api))[-1]))
        self.assertTrue(scene.freeze())
        chip = list(sid_images(api))[-1]
        self.assertFalse(sid_is_audible(chip))
        self.assertEqual([chip[c] & SID.GATE for c in (0x04, 0x0B, 0x12)], [1, 1, 0])

    def test_nothing_played_during_the_pause_is_heard(self):
        for message in self.WHILE_PAUSED:
            with self.subTest(message=message()):
                scene, api = self._held_chord()
                scene.freeze()
                before = len(list(sid_images(api)))
                scene._handle_msg(message())
                paused = list(sid_images(api))[before:]
                self.assertTrue(paused, "the message never reached the chip")
                self.assertFalse(any(map(sid_is_audible, paused)))

    def test_a_lost_port_during_the_pause_stays_silent(self):
        scene, api = self._held_chord()
        scene.freeze()
        scene._release_all_voices()
        self.assertFalse(sid_is_audible(list(sid_images(api))[-1]))
        scene.unfreeze(1.0)
        chip = list(sid_images(api))[-1]
        self.assertFalse(any(chip[c] & SID.GATE for c in (0x04, 0x0B, 0x12)))

    def test_a_resume_leaves_the_chip_as_if_there_had_been_no_pause(self):
        paused, paused_api = self._held_chord()
        played, played_api = self._held_chord()
        paused.freeze()
        for message in self.WHILE_PAUSED:
            paused._handle_msg(message())
            played._handle_msg(message())
        paused.unfreeze(5.0)
        self.assertEqual(list(sid_images(paused_api))[-1], list(sid_images(played_api))[-1])
        self.assertEqual({v.note for v in paused.voices if v.on}, {64, 67})

    def test_a_resume_does_not_count_the_pause_against_the_duration(self):
        scene, _ = _make_scene()
        _bring_up_display(scene)
        scene.start_time = 100.0
        scene.duration_s = 30.0
        scene.freeze()
        scene.unfreeze(50.0)
        self.assertTrue(scene.process_frame(179.0))
        self.assertFalse(scene.process_frame(180.0))

    def test_a_note_landing_with_the_freeze_is_not_left_sounding(self):
        scene, api = _make_scene()
        write_regs = api.write_regs
        freezer = threading.Thread(target=scene.freeze)

        def freeze_mid_write(base, *values):
            if not freezer.ident:
                freezer.start()
                freezer.join(timeout=0.1)
            write_regs(base, *values)

        api.write_regs = freeze_mid_write
        scene._note_on(60, 100)
        freezer.join()
        self.assertFalse(sid_is_audible(list(sid_images(api))[-1]))

    def _lap(self, scene, port) -> None:
        with mock.patch.object(
            scene, "_open_port", side_effect=lambda: setattr(scene, "_midi_port", port)
        ):
            scene.setup()
        self.addCleanup(scene.teardown)

    def test_the_reader_drains_the_port_while_frozen(self):
        scene, _ = _make_scene()
        port = FakeMidiPort()
        self._lap(scene, port)
        scene.freeze()
        port.feed(mido.Message("note_on", note=60, velocity=100))
        self.assertTrue(wait_for(lambda: scene.voices[0].on))
        self.assertEqual(len(port._queue), 0)

    def test_a_scene_torn_down_while_frozen_sounds_on_its_next_lap(self):
        scene, api = _make_scene()
        for _ in range(2):
            self._lap(scene, _FakePort())
            scene._note_on(60, 100)
            self.assertTrue(sid_is_audible(list(sid_images(api))[-1]))
            scene.freeze()
            scene.teardown()


if __name__ == "__main__":
    unittest.main()
