"""Tests for the SID emulator + WaveformScene (no real U64, no real SID file
playback)."""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
from __future__ import annotations

import os
import random
import shutil
import tempfile
import time
import unittest
from dataclasses import replace
from typing import cast
from unittest.mock import MagicMock, Mock, patch

import numpy as np
from _fakes import (
    FakeAPI,
    FrozenClock,
    bare_waveform_scene,
    fake_host_emu,
    make_psid,
    make_websid,
    quiet_logging,
    unspendable_budget,
)

from c64cast.sid import sid_host_emu, waveform
from c64cast.sid.sid_host_emu import (
    RATE_PROBE_TICKS,
    FootprintSample,
    HostEmuBudget,
    PlacementFootprints,
)
from c64cast.sid.sidemu import (
    ACCUMULATOR_RANGE,
    ENV_SILENCE_EPS,
    WAVE_NOISE,
    WAVE_PULSE,
    WAVE_SAWTOOTH,
    WAVE_TRIANGLE,
    SIDEmulator,
    Voice,
    primary_waveform,
)
from c64cast.sid.waveform import parse_sid_header


def _make_sid_header(
    magic=b"PSID",
    version=2,
    num_songs=4,
    start_song=1,
    name=b"TEST",
    author=b"AUTHOR",
    released=b"2026",
    flags=0x0000,
    load_addr=None,
    data_offset=None,
):
    h = bytearray(124)
    h[0:4] = magic
    h[4:6] = version.to_bytes(2, "big")
    if data_offset is not None:
        h[6:8] = data_offset.to_bytes(2, "big")
    if load_addr is not None:
        h[8:10] = load_addr.to_bytes(2, "big")
    h[14:16] = num_songs.to_bytes(2, "big")
    h[16:18] = start_song.to_bytes(2, "big")
    h[22 : 22 + len(name)] = name
    h[54 : 54 + len(author)] = author
    h[86 : 86 + len(released)] = released
    h[0x76:0x78] = flags.to_bytes(2, "big")
    return bytes(h)


class SidHeaderTest(unittest.TestCase):
    def test_parses_basic_psid(self):
        h = parse_sid_header(_make_sid_header())
        self.assertEqual(h.magic, "PSID")
        self.assertEqual(h.num_songs, 4)
        self.assertEqual(h.start_song, 1)
        self.assertEqual(h.name, "TEST")

    def test_parses_rsid(self):
        h = parse_sid_header(_make_sid_header(magic=b"RSID"))
        self.assertEqual(h.magic, "RSID")

    def test_rejects_non_sid(self):
        with self.assertRaises(ValueError):
            parse_sid_header(b"NOPE" + bytes(120))

    def test_rejects_short(self):
        with self.assertRaises(ValueError):
            parse_sid_header(b"PSID")

    def test_v2_flags_decode_clock_and_model(self):
        # flags bits 2-3 = clock (01=PAL, 10=NTSC), bits 4-5 = primary
        # SID model (01=6581, 10=8580). Encoded in the *low* byte of the
        # 2-byte big-endian flags field at offset 0x76.
        # PAL 6581 → flags_lo = (1<<2) | (1<<4) = 0x14.
        h = parse_sid_header(_make_sid_header(flags=0x0014))
        self.assertEqual(h.clock, "PAL")
        self.assertEqual(h.sid_model, "6581")
        # NTSC 8580 → flags_lo = (2<<2) | (2<<4) = 0x28.
        h = parse_sid_header(_make_sid_header(flags=0x0028))
        self.assertEqual(h.clock, "NTSC")
        self.assertEqual(h.sid_model, "8580")
        # Both clocks + both models → 0x3C.
        h = parse_sid_header(_make_sid_header(flags=0x003C))
        self.assertEqual(h.clock, "PAL+NTSC")
        self.assertEqual(h.sid_model, "6581+8580")
        # Unknown (zero flags) → "?" for both.
        h = parse_sid_header(_make_sid_header(flags=0x0000))
        self.assertEqual(h.clock, "?")
        self.assertEqual(h.sid_model, "?")

    def test_control_bytes_in_text_fields_become_spaces(self):
        # The three text fields are free-form bytes: a file can carry C0, DEL
        # or C1 bytes into the display rows and the log records.
        h = parse_sid_header(
            _make_sid_header(name=b"A\x01B", author=b"C\x7fD", released=b"1985 \x9b HOBBY")
        )
        self.assertEqual(h.name, "A B")
        self.assertEqual(h.author, "C D")
        self.assertEqual(h.released, "1985   HOBBY")

    def test_accented_latin1_letters_survive(self):
        # Composer names legitimately carry ISO-8859-1 accents; stripping
        # controls must not fold the text to 7-bit ASCII.
        h = parse_sid_header(_make_sid_header(author="Jørn Lavoll".encode("latin-1")))
        self.assertEqual(h.author, "Jørn Lavoll")

    def test_v1_header_leaves_flags_none(self):
        # A 118-byte v1 header has no flags field — clock + sid_model must
        # be None rather than guessed.
        v1 = _make_sid_header(version=1)[:118]
        h = parse_sid_header(v1)
        self.assertEqual(h.version, 1)
        self.assertIsNone(h.clock)
        self.assertIsNone(h.sid_model)


class DisplayLayoutTest(unittest.TestCase):
    """_choose_display_layout picks the VIC bank whose display regions clear
    the payload + runtime footprint; refuses when no bank is free."""

    def _layout(self, lo, hi, footprint=None):
        from c64cast.sid.waveform import _choose_display_layout

        fp = footprint if footprint is not None else bytearray(65536)
        return _choose_display_layout(lo, hi, fp)

    def test_default_bank0_when_clear(self):
        from c64cast.hw.c64 import CIA2, D018_HIRES_PAGE_A, VIC_BANK_0

        s, b, d, d018 = self._layout(0x1000, 0x1800)
        self.assertEqual(
            (s, b, d, d018),
            (VIC_BANK_0.SCREEN, VIC_BANK_0.BITMAP, CIA2.PORT_A_BANK_0, D018_HIRES_PAGE_A),
        )

    def test_bank2_when_payload_overlaps_bank0_bitmap(self):
        from c64cast.hw.c64 import CIA2, D018_HIRES_PAGE_A, VIC_BANK_2

        s, b, d, d018 = self._layout(0x1000, 0x2F00)  # crosses $2000
        self.assertEqual(
            (s, b, d, d018),
            (VIC_BANK_2.SCREEN, VIC_BANK_2.BITMAP, CIA2.PORT_A_BANK_2, D018_HIRES_PAGE_A),
        )

    def test_bank2_when_footprint_dirties_bank0(self):
        # Payload clears bank 0, but the tune writes $2000 at runtime.
        from c64cast.hw.c64 import CIA2

        fp = bytearray(65536)
        fp[0x2000] = 1
        _, _, d, _ = self._layout(0x1000, 0x1800, fp)
        self.assertEqual(d, CIA2.PORT_A_BANK_2)

    def test_bank1_when_banks_0_and_2_blocked(self):
        # Times of Lore subtunes 2-11: payload covers bank 0's bitmap, and
        # the PLAY footprint reads bank 2's $B400 — only bank 1 is free.
        from c64cast.hw.c64 import CIA2
        from c64cast.sid.waveform import _BANK1_BITMAP, _BANK1_SCREEN, D018_BANK1

        fp = bytearray(65536)
        fp[0xB400] = 1  # bank 2 PLAY read (song data)
        s, b, d, d018 = self._layout(0x1D00, 0x5089, fp)  # payload covers bank 0
        self.assertEqual(
            (s, b, d, d018), (_BANK1_SCREEN, _BANK1_BITMAP, CIA2.PORT_A_BANK_1, D018_BANK1)
        )

    def test_raises_when_all_banks_blocked(self):
        # Payload spans banks 0, 1 and 2 displays → no free bank.
        with self.assertRaisesRegex(ValueError, "no free VIC bank"):
            self._layout(0x2700, 0xCF8F)

    def test_any_display_bank_fits_payload(self):
        from c64cast.sid.waveform import _any_display_bank_fits_payload

        self.assertTrue(_any_display_bank_fits_payload(0x1000, 0x2F00))  # bank2
        self.assertFalse(_any_display_bank_fits_payload(0x2700, 0xCF8F))  # none


class UnifiedDisplayLayoutTest(unittest.TestCase):
    """_choose_unified_display_layout pins ONE bank free for the UNION of
    every subtune's PLAY footprint (so SHIFT-cycling never relocates), or
    returns None when no single bank fits all subtunes. The per-song
    footprints are stubbed so the logic is tested without the host emulator."""

    def _run(self, per_song, lo, hi):
        """per_song: {song -> [addrs]} accessed during PLAY."""
        import c64cast.sid.waveform as wf

        def fake_fp(_sid, song=0, **kw):
            fp = bytearray(65536)
            for a in per_song.get(song, ()):
                fp[a] = 1
            return FootprintSample(fp, True)

        with patch.object(wf, "ram_play_access_footprint", fake_fp):
            return wf._choose_unified_display_layout(
                b"", lo, hi, len(per_song), unspendable_budget()
            )

    def test_tol_like_union_pins_bank1(self):
        # Song 1 footprint clears bank 2; songs 2-11 read bank 2's $B400.
        # The union blocks bank 2, payload blocks bank 0 → bank 1 for ALL.
        from c64cast.hw.c64 import CIA2
        from c64cast.sid.waveform import _BANK1_BITMAP, _BANK1_SCREEN, D018_BANK1

        per_song = {1: ()}
        for s in range(2, 12):
            per_song[s] = (0xB400,)
        layout = self._run(per_song, 0x1D00, 0x5089)  # payload covers bank 0
        self.assertEqual(layout, (_BANK1_SCREEN, _BANK1_BITMAP, CIA2.PORT_A_BANK_1, D018_BANK1))

    def test_incomplete_subtune_footprint_refuses_to_pin_a_bank(self):
        # The pin suppresses the per-subtune re-check in _cycle_pick_candidate,
        # so a union built from a prefix of one subtune's behavior would paint
        # the bitmap over live song data; a partial sample drops back to the
        # per-subtune choice instead.
        import c64cast.sid.waveform as wf

        def truncated_fp(_sid, song=0, **kw):
            return FootprintSample(bytearray(65536), song != 2)

        with (
            patch.object(wf, "ram_play_access_footprint", truncated_fp),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            layout = wf._choose_unified_display_layout(b"", 0x1000, 0x1100, 4, unspendable_budget())
        self.assertIsNone(layout)
        self.assertIn("only a partial sample", "\n".join(logs.output))

    def test_union_prefers_earliest_free_bank(self):
        # Nothing dirty + tiny payload → union leaves bank 0 free → bank 0
        # (the unified bank must respect the same preference order).
        from c64cast.hw.c64 import CIA2

        layout = self._run({1: (), 2: ()}, 0x1000, 0x1800)
        assert layout is not None
        self.assertEqual(layout[2], CIA2.PORT_A_BANK_0)

    def test_returns_none_when_no_single_bank_fits_union(self):
        # One subtune dirties bank 2's display, another dirties bank 1's —
        # with the payload covering bank 0, the union blocks every bank.
        from c64cast.hw.c64 import VIC_BANK_2
        from c64cast.sid.waveform import _BANK1_BITMAP

        per_song = {1: (VIC_BANK_2.BITMAP,), 2: (_BANK1_BITMAP,)}
        self.assertIsNone(self._run(per_song, 0x1D00, 0x5089))


class PlayBankForFootprintsTest(unittest.TestCase):
    """_play_bank_for_footprints: $36 only when PLAY reads RAM the tune wrote
    under BASIC ROM (Times of Lore), not when it reads BASIC ROM as data."""

    def _call(self, write, access):
        from c64cast.sid.waveform import _play_bank_for_footprints

        return _play_bank_for_footprints(write, access)

    def test_play_reads_written_ram_under_rom_needs_basic_out(self):
        from c64cast.hw.c64 import CPU

        write = bytearray(65536)
        access = bytearray(65536)
        write[0xB400] = 1  # INIT wrote song data here
        access[0xB400] = 1  # PLAY reads it back
        self.assertEqual(self._call(write, access), CPU.PORT_BASIC_OUT)

    def test_play_reads_basic_rom_as_data_keeps_default(self):
        # PLAY reads $A100 but nothing wrote there → it's the ROM itself
        # (Galway's Comic Bakery table); keep BASIC mapped ($37 = None here).
        write = bytearray(65536)
        access = bytearray(65536)
        access[0xA100] = 1
        self.assertIsNone(self._call(write, access))

    def test_no_access_under_rom_keeps_default(self):
        write = bytearray(65536)
        access = bytearray(65536)
        write[0x5000] = 1  # all below BASIC ROM
        access[0x5000] = 1
        self.assertIsNone(self._call(write, access))


class EndOfTuneDetectionTest(unittest.TestCase):
    """WaveformScene._check_end_of_tune state machine — isolated from the
    SID-loading __init__ via __new__ so it needs no hardware or SID file."""

    def _scene(self):
        return bare_waveform_scene(_ever_sounded=False, _silence_since=None, name="test")

    def test_never_ends_before_first_sound(self):
        s = self._scene()
        # Silent from t=0 but the tune never sounded → must not end.
        for t in range(0, 30):
            self.assertFalse(s._check_end_of_tune(float(t), [0.0, 0.0, 0.0]))

    def test_ends_after_sustained_silence_post_sound(self):
        s = self._scene()
        self.assertFalse(s._check_end_of_tune(0.0, [0.5, 0.0, 0.0]))  # sounds
        self.assertFalse(s._check_end_of_tune(1.0, [0.0, 0.0, 0.0]))  # silence starts
        self.assertFalse(s._check_end_of_tune(1.0 + 3.0, [0.0, 0.0, 0.0]))
        self.assertTrue(s._check_end_of_tune(1.0 + s.END_SILENCE_S, [0.0, 0.0, 0.0]))

    def test_brief_rest_does_not_end(self):
        s = self._scene()
        s._check_end_of_tune(0.0, [0.5, 0.0, 0.0])  # sounds
        s._check_end_of_tune(1.0, [0.0, 0.0, 0.0])  # rest starts
        # A note returns before END_SILENCE_S → window resets.
        self.assertFalse(s._check_end_of_tune(3.0, [0.4, 0.0, 0.0]))
        self.assertIsNone(s._silence_since)
        # Long silence after must restart the clock, not reuse the old one.
        s._check_end_of_tune(4.0, [0.0, 0.0, 0.0])
        self.assertFalse(s._check_end_of_tune(4.0 + s.END_SILENCE_S - 0.1, [0.0, 0.0, 0.0]))


class SidEmulatorTest(unittest.TestCase):
    def _zero_regs(self):
        return bytes(25)

    def _voice_regs(self, voice_idx, freq=0x1C32, pw=0x0800, control=0x41, ad=0x00, sr=0xF0):
        regs = bytearray(25)
        base = voice_idx * 7
        regs[base + 0] = freq & 0xFF
        regs[base + 1] = (freq >> 8) & 0xFF
        regs[base + 2] = pw & 0xFF
        regs[base + 3] = (pw >> 8) & 0x0F
        regs[base + 4] = control
        regs[base + 5] = ad
        regs[base + 6] = sr
        return bytes(regs)

    def test_silence_when_no_waveform(self):
        emu = SIDEmulator()
        emu.update_registers(self._zero_regs())
        s = emu.voice_samples(0, 320)
        self.assertTrue(np.all(s == 0.0))

    def test_silence_when_envelope_zero(self):
        emu = SIDEmulator()
        # Pulse wave, gate ON but envelope_level starts at 0; no advance.
        emu.update_registers(self._voice_regs(0))
        s = emu.voice_samples(0, 320)
        self.assertTrue(np.all(s == 0.0), "envelope=0 must zero the output regardless of wave bits")

    def test_gate_edge_triggers_attack(self):
        emu = SIDEmulator()
        emu.update_registers(self._voice_regs(0, control=0x40))  # pulse, no gate
        self.assertEqual(emu.voices[0].envelope_state, "release")
        emu.update_registers(self._voice_regs(0, control=0x41))  # pulse + gate
        self.assertEqual(emu.voices[0].envelope_state, "attack")
        emu.update_registers(self._voice_regs(0, control=0x40))  # release
        self.assertEqual(emu.voices[0].envelope_state, "release")

    def test_one_tick_gate_pulse_seen_tickwise_sounds(self):
        # A gate that pulses ON for a single PLAY tick must raise the envelope,
        # and feeding every tick catches the attack edge; ad=0x00 means the 2 ms
        # attack completes within one 1/60 s tick.
        emu = SIDEmulator()
        on = self._voice_regs(0, control=0x41, ad=0x00, sr=0xF0)
        off = self._voice_regs(0, control=0x40, ad=0x00, sr=0xF0)
        emu.update_registers(on)
        emu.advance_envelopes(1 / 60)
        self.assertGreater(
            emu.voices[0].envelope_level, 0.0, "tick-wise feed must catch the gate-on edge"
        )
        # The subsequent gate-off edge is also seen (no missed transition).
        emu.update_registers(off)
        self.assertEqual(emu.voices[0].envelope_state, "release")

    def test_one_tick_gate_pulse_missed_if_only_final_snapshot(self):
        # Reading only the latest snapshot, as the render thread did, saw only
        # the OFF when both edges fell between two frames, so attack never
        # triggered and the voice stuck flat.
        emu = SIDEmulator()
        off = self._voice_regs(0, control=0x40, ad=0x00, sr=0xF0)
        emu.update_registers(off)  # never saw the gate-on snapshot
        emu.advance_envelopes(1 / 60)
        self.assertEqual(emu.voices[0].envelope_level, 0.0)

    def _decay_plucked_to_zero(self, emu, regs):
        # advance_envelopes runs one state transition per call: attack→decay,
        # then decay→sustain(=0). Two calls land a sustain=0 voice at 0.
        emu.update_registers(regs)
        emu.advance_envelopes(0.01)  # attack completes → decay
        emu.advance_envelopes(0.5)  # decay reaches sustain=0
        self.assertEqual(emu.voices[0].envelope_level, 0.0)

    def test_retrigger_mask_reattacks_plucked_voice(self):
        # A plucked voice (sustain=0) held gate-high decays to 0 and stays flat;
        # a hard restart the shadow cannot show arrives via the retrigger mask.
        emu = SIDEmulator()
        plucked = self._voice_regs(0, control=0x41, ad=0x00, sr=0x00)  # sus=0
        self._decay_plucked_to_zero(emu, plucked)
        # Same registers (no gate edge) but retrigger flagged for voice 0.
        emu.update_registers(plucked, retrigger=(True, False, False))
        self.assertEqual(emu.voices[0].envelope_state, "attack")
        emu.advance_envelopes(0.005)  # past the 2ms attack
        self.assertGreater(
            emu.voices[0].envelope_level, 0.0, "retrigger mask must re-attack the plucked voice"
        )

    def test_retrigger_mask_none_is_noop(self):
        # Without a mask, behavior is unchanged (held gate, no re-attack).
        emu = SIDEmulator()
        plucked = self._voice_regs(0, control=0x41, ad=0x00, sr=0x00)
        self._decay_plucked_to_zero(emu, plucked)
        emu.update_registers(plucked)  # no retrigger arg
        self.assertEqual(emu.voices[0].envelope_state, "sustain")
        emu.advance_envelopes(0.005)
        self.assertEqual(emu.voices[0].envelope_level, 0.0)

    def test_attack_then_decay_then_sustain(self):
        # AD = 0x09 means attack=0 (2ms), decay=9 (750ms).
        # SR = 0xF0 means sustain=15 (1.0), release=0 (6ms).
        emu = SIDEmulator()
        emu.update_registers(self._voice_regs(0, control=0x41, ad=0x09, sr=0xF0))
        emu.advance_envelopes(0.005)  # 5ms — past 2ms attack
        v = emu.voices[0]
        self.assertEqual(v.envelope_state, "decay")
        # Sustain is 15/15 = 1.0; decay should clamp at sustain immediately.
        self.assertAlmostEqual(v.envelope_level, 1.0, places=2)

    def test_release_decays_to_silence_at_the_release_nibble_rate(self):
        # Nothing exercised the note-off branch: replacing it with `pass` left
        # all 5379 tests green, so a wrong nibble, a wrong table or a missing
        # decrement would have held every note-off at full amplitude forever.
        def release_from_sustain(sr):
            emu = SIDEmulator()
            # AD = 0x00: 2 ms attack, 6 ms decay — both done in one step.
            emu.update_registers(self._voice_regs(0, control=0x41, ad=0x00, sr=sr))
            # One step completes attack (state → decay), the next clamps at
            # the 15/15 sustain level.
            emu.advance_envelopes(0.05)
            emu.advance_envelopes(0.05)
            v = emu.voices[0]
            self.assertEqual(v.envelope_state, "sustain")
            self.assertAlmostEqual(v.envelope_level, 1.0, places=6)
            emu.update_registers(self._voice_regs(0, control=0x40, ad=0x00, sr=sr))
            self.assertEqual(v.envelope_state, "release")
            return emu, v

        # sr low nibble 0 → DECAY_TIMES_S[0] = 6 ms: one 3 ms step takes the
        # level halfway down, a second lands on the floor.
        emu, v = release_from_sustain(0xF0)
        emu.advance_envelopes(0.003)
        self.assertLess(v.envelope_level, 1.0, "release must fall after gate-off")
        self.assertGreater(v.envelope_level, 0.0)
        halfway = v.envelope_level
        emu.advance_envelopes(0.010)
        self.assertEqual(v.envelope_level, 0.0, "release must clamp at exactly zero")

        # The rate comes from the SR *low* nibble: 15 → DECAY_TIMES_S[15] = 24 s,
        # so the same 3 ms step barely moves. A decay-table or high-nibble
        # mix-up changes this number, not just the direction.
        slow_emu, slow_v = release_from_sustain(0xFF)
        slow_emu.advance_envelopes(0.003)
        self.assertGreater(
            slow_v.envelope_level, halfway, "a larger release nibble must decay slower"
        )

    def test_silence_when_frequency_is_zero(self):
        # A player writing a zero frequency for a rest while leaving the waveform
        # bits set froze the phase accumulator, so every sample took the same
        # phase and the strip drew a DC-offset flat line pinned near the top for
        # the whole release tail. voice_scope already counted freq 0 as silent.
        emu = SIDEmulator()
        emu.update_registers(self._voice_regs(0, freq=0, control=0x21, ad=0x00, sr=0xF0))
        emu.advance_envelopes(0.05)
        self.assertGreater(emu.voices[0].envelope_level, 0.0, "the envelope really is live")
        self.assertTrue(emu.voices[0].is_silent())
        s = emu.voice_samples(0, 64)
        self.assertTrue(np.all(s == 0.0), "a zero-frequency voice must draw the resting line")

    def test_is_audible_holds_a_gated_voice_whatever_its_envelope(self):
        # The scope scenes gray a voice's strip when this answers False, so a
        # freshly gated voice whose attack has not started yet must still count
        # as sounding — otherwise every note-on flickers gray for one frame.
        self.assertTrue(Voice(control=0x41, envelope_level=0.0).is_audible())

    def test_is_audible_follows_a_released_voice_down_through_the_epsilon(self):
        # Gated off, the answer is the decay tail against one shared floor.
        self.assertTrue(Voice(control=0x40, envelope_level=ENV_SILENCE_EPS * 2).is_audible())
        self.assertFalse(Voice(control=0x40, envelope_level=ENV_SILENCE_EPS).is_audible())
        self.assertFalse(Voice(control=0x40, envelope_level=0.0).is_audible())

    def test_is_audible_takes_a_caller_supplied_floor(self):
        # A caller wanting a different floor passes one rather than keeping a
        # second copy of the default next to a comment claiming they match.
        v = Voice(control=0x40, envelope_level=0.5)
        self.assertTrue(v.is_audible())
        self.assertFalse(v.is_audible(0.9))

    def test_system_string_is_normalized_case_insensitively(self):
        # [ultimate64].system is validated case-insensitively and documented as
        # accepting "ntsc", but a bare `system == "NTSC"` gave those spellings
        # the PAL clock — 3.7% low, which also feeds the play-rate probe.
        from c64cast.hw.c64 import CLOCK_NTSC, CLOCK_PAL

        self.assertEqual(SIDEmulator(system="ntsc").clock, CLOCK_NTSC)
        self.assertEqual(SIDEmulator(system="NTSC").clock, CLOCK_NTSC)
        self.assertEqual(SIDEmulator(system=" pal ").clock, CLOCK_PAL)
        with self.assertRaises(ValueError):
            SIDEmulator(system="secam")

    def test_both_waveform_scalings_derive_from_one_shape(self):
        # The four shapes share one unit-ramp helper; these are the two scalings
        # spelled out from first principles, so a change has to be deliberate.
        emu = SIDEmulator()
        emu.voices[0].pulse_width = 0x0800  # 50% duty
        phases = np.array([0.0, 0.125, 0.25, 0.5, 0.75, 0.9999], dtype=np.float64)
        expected = {
            WAVE_SAWTOOTH: phases,
            WAVE_TRIANGLE: np.array([0.0, 0.25, 0.5, 1.0, 0.5, 0.0002], dtype=np.float64),
            WAVE_PULSE: np.array([1.0, 1.0, 1.0, 0.0, 0.0, 0.0], dtype=np.float64),
        }
        for bit, unit in expected.items():
            with self.subTest(bit=bit):
                np.testing.assert_allclose(emu._waveform_unit(bit, phases, 0), unit, atol=1e-4)
        noise = emu._waveform_unit(WAVE_NOISE, phases, 0)
        self.assertEqual(len(noise), len(phases))
        self.assertTrue(np.all((noise >= 0.0) & (noise < 1.0)))

        # The single-waveform trace is that ramp scaled to [-1, 1], read back
        # through voice_samples so the render path's scaling is what is pinned.
        emu.update_registers(self._voice_regs(0, freq=0x0100, control=0x21, ad=0x00, sr=0xF0))
        emu.advance_envelopes(0.05)
        v = emu.voices[0]
        self.assertAlmostEqual(v.envelope_level, 1.0, places=6)
        v.accumulator = 0.0
        trace = emu.voice_samples(0, 8, time_window_s=1.0)
        step = v.freq * emu.clock * 1.0 / 8
        want_phases = (np.arange(8) * step % ACCUMULATOR_RANGE) / float(ACCUMULATOR_RANGE)
        np.testing.assert_allclose(trace, (want_phases * 2.0 - 1.0), atol=1e-6)

    def test_pulse_waveform_two_levels(self):
        emu = SIDEmulator()
        emu.update_registers(
            self._voice_regs(0, freq=0x1C32, pw=0x0800, control=0x41, ad=0x09, sr=0xF0)
        )
        emu.advance_envelopes(0.01)
        s = emu.voice_samples(0, 320)
        # Pulse is binary; with envelope at 1.0 we expect samples to be
        # exactly +1 or -1 (modulo float precision).
        unique = np.unique(np.round(s, 5))
        self.assertEqual(set(unique.tolist()), {-1.0, 1.0})

    def test_sawtooth_monotonic_within_cycle(self):
        emu = SIDEmulator()
        # Sawtooth, gate on, instant envelope to full.
        emu.update_registers(
            self._voice_regs(
                0,
                freq=0x0100,  # very low freq
                control=0x21,
                ad=0x00,
                sr=0xF0,
            )
        )
        emu.advance_envelopes(0.01)
        s = emu.voice_samples(0, 64)
        # At very low freq, 64 samples should be a small portion of one cycle
        # → mostly monotonically rising (with one wrap at the cycle edge maybe).
        rising = np.sum(np.diff(s) > 0)
        self.assertGreater(rising, 50, "sawtooth at very low freq should be mostly rising")

    def test_priority_noise_over_pulse(self):
        # 0xC0 = noise + pulse. primary_waveform (used for coloring + the
        # silent check) picks noise.
        self.assertEqual(primary_waveform(0xC0), WAVE_NOISE)
        self.assertEqual(primary_waveform(0x30), WAVE_SAWTOOTH)
        self.assertEqual(primary_waveform(0x10), WAVE_TRIANGLE)
        self.assertEqual(primary_waveform(0x00), 0)

    def test_combined_waveform_ands_oscillator_outputs(self):
        # pulse+triangle (0x60) wires two oscillator outputs onto the shared
        # bus → bitwise-AND. The trace is distinct from pure pulse, stays in
        # [-1, 1], and skews low (the sparse "metallic" combined-wave shape).
        def trace(control):
            emu = SIDEmulator()
            emu.update_registers(
                self._voice_regs(0, freq=0x0400, pw=0x0800, control=control, ad=0x00, sr=0xF0)
            )
            emu.advance_envelopes(0.01)
            return emu.voice_samples(0, 256)

        combined = trace(0x61)  # pulse + triangle + gate
        pulse = trace(0x41)  # pulse + gate
        self.assertGreaterEqual(combined.min(), -1.0001)
        self.assertLessEqual(combined.max(), 1.0001)
        self.assertFalse(np.array_equal(combined, pulse))
        # 50%-duty pulse averages ~0; the AND skews the combination toward the
        # low rail.
        self.assertLess(combined.mean(), pulse.mean())

    def test_single_waveform_uses_clean_bipolar_path(self):
        # A single-bit control keeps the clean bipolar shape, not the AND-skewed
        # combined path: a triangle spans nearly the full [-1, 1] range.
        emu = SIDEmulator()
        emu.update_registers(self._voice_regs(0, freq=0x1C32, control=0x11, ad=0x00, sr=0xF0))
        emu.advance_envelopes(0.01)
        s = emu.voice_samples(0, 320)
        self.assertGreater(s.max(), 0.9)
        self.assertLess(s.min(), -0.9)


class LayoutHelpersTest(unittest.TestCase):
    def test_lr_normal_fit(self):
        from c64cast.sid.waveform import _layout_lr

        line = _layout_lr("LEFT", "RIGHT")
        self.assertEqual(len(line), 40)
        self.assertTrue(line.startswith("LEFT"))
        self.assertTrue(line.endswith("RIGHT"))

    def test_lr_truncates_long_inputs(self):
        from c64cast.sid.waveform import _layout_lr

        line = _layout_lr("A" * 40, "B" * 40)
        self.assertEqual(len(line), 40)
        # Right is capped at half width first.
        self.assertTrue("B" in line)
        # At least one space between left and right.
        self.assertIn(" ", line)

    def test_lcr_centers_balanced(self):
        from c64cast.sid.voice_scope import _layout_lcr

        line = _layout_lcr("1985", "6581", "PAL")
        self.assertEqual(len(line), 40)
        self.assertTrue(line.startswith("1985"))
        self.assertTrue(line.endswith("PAL"))
        # Center substring lies roughly in the middle.
        idx = line.index("6581")
        self.assertGreater(idx, 8)
        self.assertLess(idx, 32)

    def test_lcr_collision_avoidance(self):
        # Long left field must push the center right, not overlap.
        from c64cast.sid.voice_scope import _layout_lcr

        line = _layout_lcr("A" * 25, "MID", "END")
        self.assertEqual(len(line), 40)
        # Left ends at col 25; center must start at col >= 26.
        left_end = 25
        center_idx = line.find("MID")
        self.assertGreaterEqual(center_idx, left_end + 1)

    def test_mirror_glyph_h_reverses_row_bits(self):
        # Mirroring a glyph horizontally reverses the bit order of each row byte,
        # turning the ROM left-arrow into a right-arrow: a set MSB maps to a set
        # LSB, a palindromic row is unchanged, and mirroring twice is identity.
        from c64cast.sid.voice_scope import _mirror_glyph_h

        glyph = bytes([0b10000000, 0b00000001, 0b00011000, 0b11110000, 0, 0, 0, 0])
        mirrored = _mirror_glyph_h(glyph)
        self.assertEqual(
            mirrored, bytes([0b00000001, 0b10000000, 0b00011000, 0b00001111, 0, 0, 0, 0])
        )
        self.assertEqual(_mirror_glyph_h(mirrored), glyph)


def _write_sid_to_tempfile() -> str:
    # delete=False so the test owns cleanup via os.unlink; context manager
    # would close + unlink immediately.
    with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
        f.write(_make_sid_header())
        f.write(bytes(2048))
        return f.name


class WaveformSceneTest(unittest.TestCase):
    """The test SIDs here have zero-filled bring-up addresses (the
    fixture only writes a v1 header for parse_sid_header coverage), so
    they wouldn't survive the real SidHostEmu's parse_psid_for_player
    validation (play_addr=0 is refused). Patch SidHostEmu to a MagicMock
    for all WaveformScene tests — actual host-emulator behavior is
    covered in test_sid_host_emu.py."""

    def setUp(self):
        self.sid_path = _write_sid_to_tempfile()
        patcher = patch("c64cast.sid.waveform.SidHostEmu")
        self.addCleanup(patcher.stop)
        self.mock_host_emu_cls = patcher.start()
        # Every flag the scene consults, answered healthy in one place — see
        # fake_host_emu for what each bare MagicMock attribute would read as.
        self.mock_host_emu_cls.return_value = fake_host_emu()
        # These header-only synthetic SIDs have play_addr=0, which the real
        # ram_write_footprint rejects; stub it to an empty avoid bitmap.
        fp = patch(
            "c64cast.sid.waveform.ram_write_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(fp.stop)
        fp.start()
        # ram_play_access_footprint picks the display bank; stubbed for the
        # same reason.
        afp = patch(
            "c64cast.sid.waveform.ram_play_access_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(afp.stop)
        afp.start()
        # setup()'s own footprinting goes through analyze_placement, which builds
        # its own real emulators inside sid_host_emu and so is not covered by
        # the two stubs above.
        ap = patch(
            "c64cast.sid.waveform.analyze_placement",
            return_value=PlacementFootprints(
                avoid=bytearray(65536),
                display=bytearray(65536),
                play_bank=None,
                trusted=True,
            ),
        )
        self.addCleanup(ap.stop)
        ap.start()

    def tearDown(self):
        os.unlink(self.sid_path)

    def test_constructs_host_emulator(self):
        """SidHostEmu must be built with the SID bytes + resolved song —
        not just constructed with default args. Guards against future
        refactors silently dropping the song= forwarding."""
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=2)
        # The first construction is the scene's real host emu; later ones are the
        # throwaway rate probe in _detect_play_rate_hz.
        self.assertGreaterEqual(self.mock_host_emu_cls.call_count, 1)
        call = self.mock_host_emu_cls.call_args_list[0]
        self.assertEqual(call.args[0], scene.sid_bytes)
        self.assertEqual(call.kwargs.get("song", call.args[1] if len(call.args) > 1 else None), 2)

    def test_cia_multispeed_rate_drives_poll_rate(self):
        """A CIA-timed tune (host emu reports a faster play_rate_hz) makes the
        scene tick the host emulator at that rate so the scope tracks the
        audio — not the fixed video rate."""
        from c64cast.sid.waveform import WaveformScene

        self.mock_host_emu_cls.return_value.play_rate_hz.return_value = 90.0
        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        self.assertAlmostEqual(scene._reg_poll_hz, 90.0)
        self.assertAlmostEqual(scene._poll_dt, 1.0 / 90.0)

    def test_explicit_reg_poll_hz_overrides_auto_rate(self):
        """An explicit reg_poll_hz pins the RATE, and only the rate: the probe
        still runs, because what a PLAY pass costs belongs to the tune and the
        host rather than to whoever chose the tick rate. Pinning 400 Hz does
        not make a 10 ms pass affordable, and the poll-period floor is sized
        against that cost."""
        from c64cast.sid.waveform import WaveformScene

        self.mock_host_emu_cls.return_value.play_rate_hz.return_value = 90.0
        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            song=1,
            duration_s=10.0,
            system="NTSC",
            reg_poll_hz=25.0,
        )
        self.assertAlmostEqual(scene._reg_poll_hz, 25.0, msg="the pinned rate wins")

        # A mocked probe's tick_play is free, so asserting `pass_cost_s is not
        # None` would stay green with the pricing deleted. The clock is driven so
        # a pass costs 100 ms against the pinned rate's 40 ms period.
        with (
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.1)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            scene._resolve_poll_rate()
        self.assertIn("one PLAY pass costs 100.0 ms", logs.output[0])
        self.assertAlmostEqual(scene._poll_dt, 1.0 / 25.0, msg="the song still advances at 25 Hz")
        self.assertGreater(
            scene._poll_period,
            scene._poll_dt,
            "a pinned rate does not make an expensive pass affordable",
        )

    def test_setup_charges_the_rate_probe_to_the_tunes_one_analysis_budget(self):
        """The probe's INIT and its 64 PLAY passes are host emulation this
        tune's analysis performs, so they belong on the budget setup() already
        opened for the footprint runs. Drawing a second ANALYSIS_BUDGET_S let
        one setup() block the render thread for 12 s against the 6 s that
        constant says bounds the whole of one tune's analysis."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        self.mock_host_emu_cls.reset_mock()
        with (
            patch(
                "c64cast.sid.waveform.analyze_placement",
                return_value=PlacementFootprints(
                    avoid=bytearray(65536),
                    display=bytearray(65536),
                    play_bank=None,
                    trusted=True,
                ),
            ) as placement,
            patch("c64cast.sid.waveform.PollThread"),
        ):
            scene.setup()

        analysis_budget = placement.call_args.kwargs["budget"]
        # Assert on what the probe was *constructed* with rather than what setup()
        # passed: _probe_play_rate once shadowed its budget with a fresh one.
        probe_budgets = [
            call.kwargs["budget"]
            for call in self.mock_host_emu_cls.call_args_list
            if "budget" in call.kwargs
        ]
        self.assertTrue(probe_budgets, "setup() built no budgeted host emulator")
        for budget in probe_budgets:
            self.assertIs(
                budget,
                analysis_budget,
                "every host emulation setup() performs rides its one analysis budget",
            )

    def test_a_slow_launch_does_not_cost_a_multispeed_tune_its_rate(self):
        """The analysis budget is a wall-clock deadline. Launching a tune on the
        C64 takes seconds, and a probe made after it found the deadline passed
        and fell back to the video rate: Times of Lore's scope ran at half speed
        beside the right-speed song."""
        from c64cast.sid.waveform import WaveformScene

        emu = self.mock_host_emu_cls.return_value
        emu.play_rate_hz.side_effect = lambda video_hz, clock_hz: (
            120.0 if emu.tick_play.call_count > 0 else video_hz
        )
        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        clock = FrozenClock(0.0, "monotonic")

        def build_unrun_emu(*args, **kwargs):
            emu.tick_play.reset_mock()
            return emu

        def slow_launch(*args, **kwargs):
            clock.advance(60.0)

        self.mock_host_emu_cls.side_effect = build_unrun_emu
        with (
            patch(
                "c64cast.sid.waveform.HostEmuBudget",
                lambda: HostEmuBudget(clock=clock.monotonic),
            ),
            patch.object(scene.api, "run_sid_player", side_effect=slow_launch),
            patch("c64cast.sid.waveform.PollThread"),
        ):
            scene.setup()
        self.assertAlmostEqual(scene._reg_poll_hz, 120.0)

    def test_setup_ticks_a_vsync_tune_at_the_rate_the_launch_settled(self):
        """The probe runs before the launch, which is what decides whether a PAL
        tune's PLAY is retuned."""
        from c64cast.sid.waveform import WaveformScene

        self.mock_host_emu_cls.return_value.play_rate_hz.side_effect = lambda video_hz, clock_hz: (
            video_hz
        )
        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        with (
            patch.object(scene.api, "sid_vsync_play_rate_hz", return_value=50.0),
            patch("c64cast.sid.waveform.PollThread"),
        ):
            scene.setup()
        self.assertAlmostEqual(scene._reg_poll_hz, 50.0)

    def test_setup_re_arms_the_catchup_warning_for_the_tune_it_just_picked(self):
        """setup()'s pool re-pick can load a different tune, whose PLAY may be
        affordable where the last one's was not. A latch held across the pick
        reports the previous tune's verdict for the rest of the scene."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        scene._catchup_warned = True
        with patch("c64cast.sid.waveform.PollThread"):
            scene.setup()
        self.assertFalse(scene._catchup_warned)

    def test_rate_probe_ticks_play_before_reading_rate(self):
        """Regression: a multispeed tune that programs CIA #1 Timer A from its
        PLAY routine (not INIT) — Galway's Times of Lore — must be detected as
        multispeed even when the rate is resolved right after a fresh INIT,
        which is what cycle_style() and a pool re-pick do. Before the fix the
        cycle path read play_rate_hz on an INIT-only host emu, saw the vsync
        default, and ticked the scope at HALF the song's real rate — voices
        came in progressively later than the audio (warped + delayed scope).
        _detect_play_rate_hz must run PLAY on its probe before reading."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        emu = self.mock_host_emu_cls.return_value
        emu.reset_mock()  # drop the construction-time PLAY pre-flight ticks
        # play_rate_hz reports the vsync rate until PLAY has run, then the
        # true 2x rate — mirroring a Timer A latch written on the first PLAY.
        emu.play_rate_hz.side_effect = lambda video_hz, clock_hz: (
            120.0 if emu.tick_play.call_count > 0 else video_hz
        )
        detected, _pass_cost_s = scene._detect_play_rate_hz()
        self.assertAlmostEqual(detected, 120.0, msg="probe must run PLAY before reading rate")
        self.assertGreaterEqual(emu.tick_play.call_count, 1)

    def test_rate_probe_vsync_tune_returns_video_rate(self):
        """A genuine vsync tune writes no Timer A, so the probe runs all its
        passes and returns the video rate (no false multispeed)."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        emu = self.mock_host_emu_cls.return_value
        emu.reset_mock()
        emu.play_rate_hz.side_effect = None
        emu.play_rate_hz.return_value = 60.0  # never reports multispeed
        self.assertAlmostEqual(scene._detect_play_rate_hz()[0], 60.0)
        # Probe exhausts its budget looking for a Timer A write that never
        # comes (bounded by RATE_PROBE_TICKS).
        self.assertEqual(emu.tick_play.call_count, RATE_PROBE_TICKS)

    def test_rate_probe_stops_when_its_own_budget_is_spent(self):
        """RATE_PROBE_TICKS bounds the pass count, not the seconds, and this
        probe runs from __init__, setup() and every SHIFT. A tune whose PLAY is
        too expensive to emulate falls back to the vsync default rather than
        spending 64 passes of the worst case on the render thread."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        emu = self.mock_host_emu_cls.return_value
        emu.reset_mock()
        emu.play_rate_hz.side_effect = None
        emu.play_rate_hz.return_value = 60.0
        with patch("c64cast.sid.waveform.HostEmuBudget", lambda *a, **kw: HostEmuBudget(0.0)):
            self.assertAlmostEqual(scene._detect_play_rate_hz()[0], 60.0)
        emu.tick_play.assert_not_called()

    def test_default_target_fps_is_half_video_rate(self):
        """WaveformScene defaults to HALF the system video rate (30 NTSC /
        25 PAL) so the per-frame bitmap-strip DMA stays under the ceiling —
        full rate (~170 writes/s) power-cycles the U64 on bank-2 tunes
        (HW-verified). The host-emu poll rate stays at the full video rate."""
        from c64cast.sid.waveform import WaveformScene

        ntsc = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        assert ntsc.target_fps is not None  # narrows Scene's float | None
        self.assertAlmostEqual(ntsc.target_fps, 30.0)
        self.assertAlmostEqual(ntsc._frame_time_s, 1.0 / 30.0)
        # _video_hz is the rate PLAY is really called at: PLAY rides the kernal
        # jiffy IRQ, which the KERNAL runs at ~60 Hz on BOTH standards, and only
        # [ultimate64].sid_play_rate retunes CIA #1 Timer A.
        self.assertAlmostEqual(ntsc._video_hz, 60.0, places=1)
        pal = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="PAL"
        )
        assert pal.target_fps is not None
        self.assertAlmostEqual(pal.target_fps, 25.0)
        self.assertAlmostEqual(pal._video_hz, 60.0, places=1)

    def test_explicit_target_fps_overrides_half_rate_default(self):
        """An explicit target_fps (CLI/TOML) still wins over the half-rate
        default."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            song=1,
            duration_s=10.0,
            system="NTSC",
            target_fps=60.0,
        )
        assert scene.target_fps is not None
        self.assertAlmostEqual(scene.target_fps, 60.0)

    def test_accepts_sid_overlapping_bank0_relocates_to_bank2(self):
        """A SID whose payload overlaps bank 0's bitmap ($2000-$3F3F) but
        leaves bank 2 free is now ACCEPTED — the display relocates to bank 2
        ($8400/$A000, $DD00=$95) instead of being refused. Model it with a
        2 KB payload at $2700 (the old LN2-style refusal case)."""
        from c64cast.hw.c64 import CIA2, VIC_BANK_2
        from c64cast.sid.waveform import WaveformScene

        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(_make_sid_header(load_addr=0x2700, data_offset=124))
            f.write(bytes(2048))
            overlap_sid = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(
                api, audio=None, file=overlap_sid, song=1, duration_s=10.0
            )  # must NOT raise
            scene.setup()
            self.addCleanup(scene.teardown)  # setup() starts the register poll thread
            self.assertEqual(scene._dd00, CIA2.PORT_A_BANK_2)
            self.assertEqual(scene._bitmap_base, VIC_BANK_2.BITMAP)
            self.assertEqual(scene._screen_base, VIC_BANK_2.SCREEN)
        finally:
            os.unlink(overlap_sid)

    def test_a_relocated_display_is_off_before_bank_0_shows_the_tune(self):
        from c64cast.sid.waveform import WaveformScene

        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(_make_sid_header(load_addr=0x2700, data_offset=124))
            f.write(bytes(2048))
            overlap_sid = f.name
        self.addCleanup(os.unlink, overlap_sid)
        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=overlap_sid, song=1, duration_s=10.0)
        scene.setup()
        self.addCleanup(scene.teardown)  # setup() starts the register poll thread
        self.assertEqual(api.memories["DD00"], "95")
        api.ops.clear()
        with patch("c64cast.sid.voice_scope.time.sleep") as settle:
            settle.side_effect = lambda _s: api.ops.append(("settle",))
            scene.teardown()
        # $2B is bitmap mode with the display enable (bit 4) clear.
        off = api.ops.index(("write_memory", "D011", "2b"))
        settled = api.ops.index(("settle",))
        bank_0 = api.ops.index(("write_memory", "DD00", "97"))
        self.assertLess(off, settled)
        self.assertLess(settled, bank_0)

    def test_rejects_sid_spanning_both_banks_display(self):
        """A SID whose payload overlaps the display regions of BOTH bank 0
        and bank 2 (e.g. $2700 through past $A000) leaves no free VIC bank
        and is refused with the new no-free-bank message."""
        from c64cast.sid.waveform import WaveformScene

        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            # $2700 .. $BF40 spans bank 0 bitmap ($2000) and bank 2 bitmap
            # ($A000) -> no candidate bank is free.
            f.write(_make_sid_header(load_addr=0x2700, data_offset=124))
            f.write(bytes(0xBF40 - 0x2700))
            overlap_sid = f.name
        try:
            api = FakeAPI()
            # The candidate walk logs a per-candidate "skipping" warning before
            # raising; assertLogs asserts it and keeps it off the console.
            with self.assertLogs("c64cast.sid.waveform", level="WARNING"):
                with self.assertRaisesRegex(ValueError, r"every candidate VIC bank"):
                    WaveformScene(api, audio=None, file=overlap_sid, song=1, duration_s=10.0)
        finally:
            os.unlink(overlap_sid)

    def test_accepts_sid_just_past_bitmap_area(self):
        """Boundary check: a SID loading at $3F40 (the byte AFTER the
        bitmap, $2000+8000) should NOT trigger the validation. Catches
        off-by-one regressions in the overlap math."""
        from c64cast.sid.waveform import WaveformScene

        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(_make_sid_header(load_addr=0x3F40, data_offset=124))
            f.write(bytes(2048))
            ok_sid = f.name
        try:
            api = FakeAPI()
            WaveformScene(api, audio=None, file=ok_sid, song=1, duration_s=10.0)
        finally:
            os.unlink(ok_sid)

    def test_setup_hires_uploads_bitmap_and_calls_run_sid_player(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=2, duration_s=10.0)
        scene.setup()
        try:
            self.assertIsNotNone(api.sid_played, "run_sid_player must be called from setup()")
            assert api.sid_played is not None
            self.assertEqual(api.sid_played[1], 2, "explicit song must be forwarded")
            # Scope-first: setup() defers the audio start so the scope is painted
            # before the first note, then releases it via begin_sid_audio.
            self.assertTrue(api.sid_deferred, "run_sid_player must be called with defer_audio=True")
            self.assertTrue(api.sid_audio_began, "begin_sid_audio must be called after setup_hires")
            # Bitmap area zeroed in setup, hires VIC regs poked.
            self.assertEqual(api.memories.get("D018"), "18")
            self.assertEqual(api.memories.get("D011"), "3b")
            self.assertEqual(len(api.regions[0x2000]), 8000)
        finally:
            scene.teardown()

    def test_setup_hires_paints_text_rows(self):
        # Hires setup must write the title-row + metadata-row strips into
        # the bitmap (320 bytes each at cell rows 22 and 23).
        from c64cast.hw.c64 import SCREEN
        from c64cast.sid.waveform import META_ROW, TITLE_ROW, WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=2, duration_s=10.0)
        scene.setup()
        try:
            title_addr = SCREEN.BITMAP + TITLE_ROW * 320
            meta_addr = SCREEN.BITMAP + META_ROW * 320
            self.assertIn(title_addr, api.regions, "title row bitmap must be uploaded")
            self.assertIn(meta_addr, api.regions, "metadata row bitmap must be uploaded")
            self.assertEqual(len(api.regions[title_addr]), 320)
            self.assertEqual(len(api.regions[meta_addr]), 320)
            title_color_addr = SCREEN.RAM + TITLE_ROW * 40
            meta_color_addr = SCREEN.RAM + META_ROW * 40
            self.assertIn(title_color_addr, api.regions)
            self.assertIn(meta_color_addr, api.regions)
        finally:
            scene.teardown()

    def test_cycle_style_repaints_metadata_row_hires(self):
        # SHIFT-cycling the subtune re-pushes the metadata row, which carries the
        # song number; the title row stays fixed across subtunes.
        from c64cast.hw.c64 import SCREEN
        from c64cast.sid.waveform import META_ROW, WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            meta_addr = SCREEN.BITMAP + META_ROW * 320
            before = api.regions[meta_addr]
            scene.cycle_style(api)
            after = api.regions[meta_addr]
            self.assertNotEqual(
                before, after, "metadata row bitmap must change when the song number is repainted"
            )
        finally:
            scene.teardown()

    def test_song_number_is_zero_padded(self):
        # With a 2-digit num_songs the rendered song number is zero-padded, so
        # the SHIFT-update window stays a constant width.
        from c64cast.sid.waveform import WaveformScene

        # Build a SID with num_songs=11 so the pad width is 2.
        wide = bytearray(_make_sid_header(num_songs=11, start_song=3))
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(wide)
            f.write(bytes(2048))
            wide_path = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(api, audio=None, file=wide_path, song=3, duration_s=10.0)
            line = scene._build_metadata_line()
            self.assertIn("SONG 03/11", line)
        finally:
            os.unlink(wide_path)

    def test_title_line_is_name_and_composer(self):
        # The title row carries the song title (left) and composer (right),
        # with no song number (that moved to the metadata row).
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        line = scene._build_title_line()
        self.assertEqual(len(line), 40)
        self.assertTrue(line.startswith("TEST"))
        self.assertTrue(line.rstrip().endswith("AUTHOR"))
        self.assertNotIn("SONG", line)

    def test_clock_display_matches_system_no_arrow(self):
        # A SID composed for NTSC, played on an NTSC system, shows the native
        # standard alone (no mismatch arrow).
        from c64cast.sid.waveform import _SYSTEM_MISMATCH_ARROW, WaveformScene

        # flags: clock NTSC (bits 2-3 = 10), model 8580 (bits 4-5 = 10) → 0x28.
        hdr = _make_sid_header(flags=0x0028)
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(hdr)
            f.write(bytes(2048))
            path = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(
                api, audio=None, file=path, song=1, duration_s=10.0, system="NTSC"
            )
            self.assertEqual(scene._build_clock_display(), "NTSC 8580")
            self.assertNotIn(_SYSTEM_MISMATCH_ARROW, scene._build_clock_display())
        finally:
            os.unlink(path)

    def test_clock_display_shows_arrow_on_system_mismatch(self):
        # A PAL-composed SID played on an NTSC system shows "PAL<arrow>NTSC" so
        # the mismatch is visible; the arrow is the mirror-glyph sentinel.
        from c64cast.sid.waveform import _SYSTEM_MISMATCH_ARROW, WaveformScene

        # flags: clock PAL (bits 2-3 = 01), model 6581 (bits 4-5 = 01) → 0x14.
        hdr = _make_sid_header(flags=0x0014)
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(hdr)
            f.write(bytes(2048))
            path = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(
                api, audio=None, file=path, song=1, duration_s=10.0, system="NTSC"
            )
            self.assertEqual(scene._build_clock_display(), f"PAL{_SYSTEM_MISMATCH_ARROW}NTSC 6581")
        finally:
            os.unlink(path)

    def test_copyright_control_byte_paints_no_arrow(self):
        from c64cast.sid.waveform import _SYSTEM_MISMATCH_ARROW, WaveformScene

        # flags: clock NTSC (bits 2-3 = 10), model 8580 (bits 4-5 = 10) → 0x28.
        hdr = _make_sid_header(flags=0x0028, released=b"1985 \x01 HOBBY")
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(hdr)
            f.write(bytes(2048))
            path = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(
                api, audio=None, file=path, song=1, duration_s=10.0, system="NTSC"
            )
            line = scene._build_metadata_line()
            self.assertIn("1985", line)
            self.assertNotIn(_SYSTEM_MISMATCH_ARROW, line)
        finally:
            os.unlink(path)

    def test_invalid_color_mode_raises(self):
        from c64cast.sid.waveform import WaveformScene

        with self.assertRaises(ValueError):
            WaveformScene(
                MagicMock(), audio=None, file=self.sid_path, color_mode="rainbow_per_pixel"
            )

    def test_song_out_of_range_raises(self):
        from c64cast.sid.waveform import WaveformScene

        # Header set num_songs=4, so song=99 must fail. The candidate walk logs
        # a "song 99 out of range" warning before raising.
        with self.assertLogs("c64cast.sid.waveform", level="WARNING"):
            with self.assertRaises(ValueError):
                WaveformScene(FakeAPI(), audio=None, file=self.sid_path, song=99)

    def test_song_defaults_to_header_start_song(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(FakeAPI(), audio=None, file=self.sid_path, song=0)
        # Header start_song was 1.
        self.assertEqual(scene.song, 1)

    def test_process_frame_writes_bitmap(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        regs = bytearray(25)
        regs[0] = 0x32  # voice 1 freq lo
        regs[1] = 0x1C
        regs[2] = 0x00
        regs[3] = 0x08  # pw
        regs[4] = 0x41  # pulse + gate
        regs[5] = 0x09
        regs[6] = 0xF0
        api.canned_regs = bytes(regs)

        scene = WaveformScene(api, audio=None, file=self.sid_path, duration_s=2.0)
        scene.setup()
        # Simulate the poll thread populating the reg snapshot.
        with scene._reg_lock:
            scene._reg_buf = api.canned_regs
        scene.emulator.update_registers(api.canned_regs)
        scene.emulator.advance_envelopes(0.01)

        api.regions.clear()
        still_active = scene.process_frame(scene.start_time + 0.1)
        scene.teardown()
        self.assertTrue(still_active)
        # Voice 1's bitmap slice should have non-zero bytes (the trace).
        v1_slice = api.regions.get(0x2000)
        self.assertIsNotNone(v1_slice)
        assert v1_slice is not None
        self.assertGreater(sum(v1_slice), 0, "voice with pulse + envelope should paint pixels")

    def test_duration_ends_scene(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, duration_s=0.05)
        scene.setup()
        try:
            self.assertTrue(scene.process_frame(scene.start_time + 0.01))
            self.assertFalse(
                scene.process_frame(scene.start_time + 1.0), "scene must end after duration_s"
            )
        finally:
            scene.teardown()

    def test_teardown_silences_and_restores(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path)
        scene.setup()
        scene.teardown()
        self.assertIn("SILENCE", api.regs)
        self.assertIn("RESTORE_IRQ", api.regs)
        self.assertIn("RESTORE_PLAY_RATE", api.regs)

    def test_teardown_leaves_the_bitmap_pointer_on_the_bitmap(self):
        # The VIC draws the bitmap until the next scene writes $D011.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path)
        scene.setup()
        self.addCleanup(scene.teardown)  # setup() starts the register poll thread
        self.assertEqual(api.memories.get("D018"), "18")
        scene.teardown()
        self.assertEqual(api.memories.get("D018"), "18")

    def test_a_failing_irq_restore_does_not_starve_the_silence_and_display(self):
        # Every restore in this teardown once shared a single try, so the first
        # raise abandoned all of them.
        from c64cast.sid.waveform import WaveformScene

        def link_down(*args, **kwargs) -> None:
            raise RuntimeError("DMA link down")

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path)
        scene.setup()
        api.restore_kernal_irq_vector = link_down  # type: ignore[method-assign]
        api.memories["DD00"] = "95"
        with self.assertLogs("c64cast.sid.waveform", level="ERROR"):
            scene.teardown()
        self.assertIn("SILENCE", api.regs)
        self.assertEqual(api.memories["DD00"], "97")

    def test_a_failing_irq_restore_does_not_starve_the_cycle_pre_silence(self):
        # _cycle_silence_current's two halves also shared one try: a failed
        # vector restore skipped the silencing, which is the lingering audio
        # through the (CPU-bound) candidate footprinting that the method exists
        # to prevent.
        from c64cast.sid.waveform import WaveformScene

        def link_down(*args, **kwargs) -> None:
            raise RuntimeError("DMA link down")

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path)
        scene.setup()
        self.addCleanup(scene.teardown)  # setup() starts the register poll thread
        healthy = api.restore_kernal_irq_vector
        # Registered after the teardown cleanup, so LIFO undoes the break
        # first: a teardown still running against `link_down` would log its
        # own failure outside any assertLogs.
        self.addCleanup(setattr, api, "restore_kernal_irq_vector", healthy)
        api.restore_kernal_irq_vector = link_down  # type: ignore[method-assign]
        api.regs.pop("SILENCE", None)
        with self.assertLogs("c64cast.sid.waveform", level="ERROR"):
            scene._cycle_silence_current()
        self.assertIn("SILENCE", api.regs)

    def test_teardown_silences_extra_chips_before_config_restore(self):
        # A 2SID tune on the U2+ emulated-stereo-SID surface: teardown must zero
        # the chip at $D420 BEFORE the config restore re-points that side at its
        # home base. A side moved home mid-note keeps ringing where no write can
        # reach it, and a machine reset does not clear the emulation's voice
        # state (HW-verified).
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI.u2plus()
        api.config_store["Audio Output Settings"] = {
            "SID Left": "Enabled",
            "SID Left Base": "Snoop $D400",
            "SID Right": "Enabled",
            "SID Right Base": "Snoop $D680",
            "Vol EmuSid1": " 0 dB",
            "Vol EmuSid2": " 0 dB",
            "Pan EmuSid1": "Center",
            "Pan EmuSid2": "Center",
        }
        orig_put = api.put_config_item

        def put_and_log(category, item, value, **kw):
            api.ops.append(("put_config_item", category, item, value))
            return orig_put(category, item, value, **kw)

        api.put_config_item = put_and_log
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(make_psid(second_sid_addr=0xD420, payload=bytes(2048)))
            path = f.name
        self.addCleanup(os.unlink, path)

        scene = WaveformScene(api, audio=None, file=path)
        # This 2SID tune on an undeclared machine warns about the second chip,
        # incidental here and asserted by
        # test_multi_sid_on_an_undeclared_machine_warns_about_the_second_chip.
        with quiet_logging():
            scene.setup()
        api.ops.clear()  # only the teardown ordering is under test
        scene.teardown()

        self.assertEqual(api.regs["D420"], tuple(bytes(25)))
        zero_fill = next(
            i for i, op in enumerate(api.ops) if op[0] == "write_regs" and op[1] == "D420"
        )
        restore = next(
            i
            for i, op in enumerate(api.ops)
            if op[0] == "put_config_item" and op[2] == "SID Right Base"
        )
        self.assertLess(zero_fill, restore)
        # Teardown must NOT poke BLNSW ($00CC) to stop the cursor blink: the
        # editor's input-wait loop overwrites that address on every pass, so it
        # never holds. The BASIC clear loop is the only thing that stops it.
        self.assertNotIn("SUPPRESS_BLINK", api.regs)

    def test_emusid_sides_are_set_to_the_requested_model(self):
        # The U2+ branch matches chip models rather than reporting that it
        # cannot: the side snooping the tune's chip is told which chip to be.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI.u2plus()
        api.config_store["Audio Output Settings"] = {
            "SID Left": "Enabled",
            "SID Left Base": "Snoop $D400",
            "SID Left Filter Curve": "6581",
            "SID Left Combined Waveforms": "6581",
            "SID Right": "Disabled",
            "Vol EmuSid1": " 0 dB",
            "Pan EmuSid1": "Center",
        }
        scene = WaveformScene(api, audio=None, file=self.sid_path, sid_model="8580")
        scene.setup()
        category = api.config_store["Audio Output Settings"]
        self.assertEqual(category["SID Left Filter Curve"], "8580")
        self.assertEqual(category["SID Left Combined Waveforms"], "8580")
        scene.teardown()
        self.assertEqual(category["SID Left Filter Curve"], "6581")
        self.assertEqual(category["SID Left Combined Waveforms"], "6581")

    def _2sid_scene_messages(self, api) -> str:
        """Run a 2SID tune through setup() on a bare link and collect every
        SID-hardware message it produces."""
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(make_psid(second_sid_addr=0xD420, payload=bytes(2048)))
            path = f.name
        self.addCleanup(os.unlink, path)
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(api, audio=None, file=path)
        with self.assertLogs("c64cast.sid", level="INFO") as cm:
            scene.setup()
        self.addCleanup(scene.teardown)  # setup() starts the register poll thread
        return " ".join(r.getMessage() for r in cm.records)

    def test_multi_sid_on_a_bare_link_does_not_claim_the_second_chip_is_lost(self):
        # A machine with an internal dual-SID mod answers at the tune's second
        # address, so warning that nothing plays there would be a false claim.
        from dataclasses import replace

        api = FakeAPI()  # bare: no config API at all
        api.profile = replace(api.profile, host_sid_chips=((0xD400, "6581"), (0xD420, "8580")))
        messages = self._2sid_scene_messages(api)
        self.assertNotIn("multi-SID tune by mistake", messages)
        self.assertIn("$D420 → host SID (8580 declared)", messages)

    def test_multi_sid_on_an_undeclared_machine_warns_about_the_second_chip(self):
        messages = self._2sid_scene_messages(FakeAPI())  # bare: nothing declared
        self.assertIn("not declared to have one at $D420", messages)
        self.assertIn("host_sid_chips", messages)

    def _host_emu_per_song(self):
        """Give each SidHostEmu construction its own mock, tagged with the song
        it was built for. The class-level `return_value` default hands every
        call the same object, which cannot tell "rebuilt for the new song"
        apart from "still the old one"."""

        def build(_sid_bytes, song=0, **_kwargs):
            return fake_host_emu(song_built_for=song)

        self.mock_host_emu_cls.side_effect = build

    def test_cycle_hard_relaunch_keeps_a_later_live_duration(self):
        # The hard-relaunch path re-applies the explicit duration too, and has
        # to record it as the scene's own: otherwise a live DURATION set back
        # to the configured value reads as unchanged and the next cycle
        # restores the earlier live one.
        from c64cast.hw.c64 import CPU
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        self._host_emu_per_song()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            api.cue_song_reinits.clear()
            with (
                patch(
                    "c64cast.sid.waveform._play_bank_for_footprints",
                    return_value=CPU.PORT_BASIC_OUT,
                ),
                patch(
                    "c64cast.sid.waveform.analyze_placement",
                    return_value=PlacementFootprints(
                        avoid=bytearray(65536),
                        display=bytearray(65536),
                        play_bank=CPU.PORT_BASIC_OUT,
                        trusted=True,
                    ),
                ),
            ):
                scene.duration_s = 42.0
                scene.cycle_style(api)
                self.assertEqual(api.cue_song_reinits, [], "the first cycle is the hard relaunch")
                self.assertAlmostEqual(scene.duration_s, 42.0)
                scene.duration_s = 10.0
                scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 10.0)
        finally:
            scene.teardown()

    def test_cycle_hard_relaunch_rebuilds_the_host_emulator_on_the_new_song(self):
        # The $37→$36 crossing (Times of Lore song 1 → 2) is the one cycle path
        # that re-runs the full player: it re-enters setup() with _prepared set,
        # and setup() constructs no host emulator, so the scope kept rendering
        # the PREVIOUS subtune's registers under the new song's audio.
        #
        # Every scene test stubs both footprint helpers to all-zero 64 KB
        # buffers, so _play_bank_for_footprints always returns None and both
        # needs-BASIC-out flags are always False: patch that helper itself.
        from c64cast.hw.c64 import CPU
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        self._host_emu_per_song()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            self.assertFalse(scene._current_needs_basic_out)
            self.assertEqual(scene._host_emu.song_built_for, 1)
            api.sid_played = None
            api.cue_song_reinits.clear()
            api.ops.clear()
            # From here on every subtune reads live data under BASIC ROM. The cue
            # path derives the bank itself and setup() takes it from
            # analyze_placement, so both seams have to say $36.
            with (
                patch(
                    "c64cast.sid.waveform._play_bank_for_footprints",
                    return_value=CPU.PORT_BASIC_OUT,
                ),
                patch(
                    "c64cast.sid.waveform.analyze_placement",
                    return_value=PlacementFootprints(
                        avoid=bytearray(65536),
                        display=bytearray(65536),
                        play_bank=CPU.PORT_BASIC_OUT,
                        trusted=True,
                    ),
                ),
            ):
                label = scene.cycle_style(api)
            self.assertEqual(label, "song 2/4")
            self.assertEqual(scene.song, 2)
            # The emulator driving the scope has to be the one built for song 2.
            self.assertEqual(scene._host_emu.song_built_for, 2)
            # ...and it really was the hard-relaunch path, not the cue.
            self.assertEqual(api.cue_song_reinits, [])
            self.assertIsNotNone(api.sid_played, "hard relaunch re-runs the full SID player")
            assert api.sid_played is not None
            self.assertEqual(api.sid_played[1], 2)
            cleared = [op for op in api.ops if op[0] == "write_memory_file" and op[1] == "0002"]
            self.assertTrue(cleared, "hard relaunch clears low RAM before re-running the player")
            self.assertTrue(scene._current_needs_basic_out)
        finally:
            scene.teardown()

    def test_cycle_candidate_walk_is_bounded_by_the_candidate_cap(self):
        # `num_songs` is a raw 16-bit header field nothing bounds, and every
        # rejected candidate costs a full ram_play_access_footprint on the main
        # render thread with audio already silenced: a tune declaring 65535
        # subtunes whose PLAY blocks every VIC bank turned one SHIFT press into
        # hours of frozen show.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            # No pinned bank, and no candidate is renderable, so the walk
            # takes its worst case: every iteration footprints and rejects.
            scene._unified_layout = None
            n = 65535
            with (
                patch(
                    "c64cast.sid.waveform.ram_play_access_footprint",
                    return_value=FootprintSample(bytearray(65536), True),
                ) as fp,
                patch(
                    "c64cast.sid.waveform._choose_display_layout",
                    side_effect=ValueError("no free bank"),
                ),
                self.assertLogs("c64cast.sid.waveform", level="INFO"),
            ):
                new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(
                    n, unspendable_budget()
                )
            self.assertEqual(fp.call_count, WaveformScene._MAX_CYCLE_CANDIDATES)
            # All rejected: SHIFT still changes the song, keeping the bank.
            self.assertEqual(new_song, 2)
            self.assertIsNone(layout)
            self.assertIsNone(access_fp)
        finally:
            scene.teardown()

    def test_cycle_candidate_walk_skips_a_subtune_with_a_partial_footprint(self):
        # Taking `.ram` off the sample and dropping `.complete` feeds a prefix to
        # _choose_display_layout. A prefix under-reports what the subtune is live
        # in, so the bank it clears may be RAM the tune reads every PLAY.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            scene._unified_layout = None

            # Song 2's footprint is a prefix; song 3's is whole.
            def per_song(_sid_bytes, song=0, **_kw):
                return FootprintSample(bytearray(65536), song != 2)

            with (
                patch("c64cast.sid.waveform.ram_play_access_footprint", per_song),
                self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
            ):
                new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(
                    4, unspendable_budget()
                )
            self.assertEqual(new_song, 3, "the prefix-sampled subtune must be passed over")
            self.assertIsNotNone(layout)
            self.assertIsNotNone(access_fp)
            self.assertIn("only a partial sample", "\n".join(logs.output))
        finally:
            scene.teardown()

    def _pinned_scene(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        self.addCleanup(scene.teardown)
        scene._unified_layout = (0x0400, 0x2000, 0, 0)
        return scene

    @staticmethod
    def _prefix_for(*songs):
        def per_song(_sid_bytes, song=0, **_kw):
            return FootprintSample(bytearray(65536), song not in songs)

        return per_song

    def test_a_pinned_bank_prefers_a_whole_sample_and_holds_the_prefix_back(self):
        # With `_unified_layout` set, nothing is placed from the per-subtune
        # sample — the bank was pinned over the union at setup() — so the skip's
        # reason does not apply and the prefix candidate is usable. It is still
        # the last choice: a whole sample yields a measured PLAY $01 bank and a
        # prefix leaves the address heuristic to guess.
        scene = self._pinned_scene()
        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2)),
            quiet_logging(),
        ):
            new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(
                4, unspendable_budget()
            )
        self.assertEqual(new_song, 3, "song 2's prefix is held back, not taken")
        self.assertEqual(layout, scene._unified_layout)
        assert access_fp is not None
        self.assertTrue(access_fp.complete)

    def test_a_held_back_prefix_is_used_when_nothing_better_turns_up(self):
        # Every candidate a prefix: the held-back one beats the all-rejected
        # fallback, which takes the first candidate with layout=None.
        scene = self._pinned_scene()
        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2, 3, 4)),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(
                4, unspendable_budget()
            )
        self.assertEqual(new_song, 2, "the first prefix candidate, held back and then used")
        self.assertEqual(layout, scene._unified_layout, "the pin still applies")
        assert access_fp is not None
        self.assertFalse(access_fp.complete, "the sample is handed on with its verdict")
        self.assertIn("on a partial PLAY footprint", "\n".join(logs.output))

    def test_every_passed_over_prefix_candidate_is_named(self):
        # Under a pin these were `continue`d with no log line, so an operator saw
        # footprint time spent on candidates the log never mentioned, while
        # every other rejection in this walk names itself and its reason.
        scene = self._pinned_scene()
        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2, 3, 4)),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            new_song, _duration, _layout, _fp = scene._cycle_pick_candidate(4, unspendable_budget())
        self.assertEqual(new_song, 2)
        joined = "\n".join(logs.output)
        for passed_over in (3, 4):
            self.assertIn(f"passing over song {passed_over}/4", joined)
        self.assertNotIn(
            "passing over song 2/4", joined, "the one taken is named by the held-back line"
        )

    def test_a_named_pass_over_does_not_claim_the_bank_was_unsafe(self):
        # The pinned pass-over and the unpinned skip are different decisions: the
        # skip's reason is that a bank chosen from a prefix may be RAM the
        # subtune is live in, which does not apply under a pin.
        scene = self._pinned_scene()
        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2, 3, 4)),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            scene._cycle_pick_candidate(4, unspendable_budget())
        joined = "\n".join(logs.output)
        self.assertNotIn("isn't safe", joined)
        self.assertIn("playable under the pinned bank", joined)

    def test_the_candidate_cap_is_not_reported_as_an_exhausted_pool(self):
        # _MAX_CYCLE_CANDIDATES caps the walk at 16, so a tune with more subtunes
        # can end the loop with candidates never sampled; claiming "no later
        # candidate offered a whole one" there asserts something about subtunes
        # nothing looked at.
        from c64cast.sid.waveform import _held_back_reason

        self.assertEqual(
            _held_back_reason(False, 16, 20), "the walk stopped after 16 of 19 candidates"
        )
        self.assertEqual(_held_back_reason(False, 3, 4), "no later candidate offered a whole one")
        self.assertEqual(_held_back_reason(True, 1, 4), "the analysis budget ran out first")

    def test_a_capped_walk_says_how_far_it_got(self):
        scene = self._pinned_scene()
        with (
            patch.object(type(scene), "_MAX_CYCLE_CANDIDATES", 2),
            patch(
                "c64cast.sid.waveform.ram_play_access_footprint",
                lambda _b, song=0, **_kw: FootprintSample(bytearray(65536), False),
            ),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            new_song, _duration, layout, _fp = scene._cycle_pick_candidate(8, unspendable_budget())
        self.assertEqual(new_song, 2)
        self.assertEqual(layout, scene._unified_layout)
        joined = "\n".join(logs.output)
        self.assertIn("the walk stopped after 2 of 7 candidates", joined)
        self.assertNotIn("no later candidate", joined)

    def test_a_spent_budget_still_uses_the_held_back_candidate(self):
        # The pass most likely to be holding one back, and the one a `for ... else`
        # would have skipped: the budget-expired branch breaks out of the loop.
        # A spent budget is itself what truncates a sample into the prefix that
        # got the candidate held, and the alternative is the all-rejected
        # fallback, which has no layout and no sample at all.
        from c64cast.sid.sid_host_emu import HostEmuBudget

        scene = self._pinned_scene()
        # Expires after the first candidate is sampled, so candidate 2 is held
        # back and candidate 3 is never reached.
        reads = {"n": 0}

        def clock():
            reads["n"] += 1
            return 0.0 if reads["n"] <= 2 else 100.0

        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2, 3, 4)),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(
                4, HostEmuBudget(1.0, clock=clock)
            )
        self.assertEqual(new_song, 2)
        self.assertEqual(layout, scene._unified_layout, "not the layout-less fallback")
        assert access_fp is not None
        joined = "\n".join(logs.output)
        self.assertIn("the analysis budget ran out first", joined)
        self.assertIn("keeping its pinned display bank", joined)

    def test_a_prefix_access_footprint_drops_the_play_bank_and_says_which_one(self):
        # A held-back candidate that gets used means the $01 bank decision is
        # what has to refuse the prefix; it reported "write footprint" for both
        # sides before the access side could reach it.
        scene = self._pinned_scene()
        with (
            patch("c64cast.sid.waveform.ram_play_access_footprint", self._prefix_for(2, 3, 4)),
            patch(
                "c64cast.sid.waveform.ram_write_footprint",
                return_value=FootprintSample(bytearray(65536), True),
            ),
            self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
        ):
            scene.cycle_style(scene.api)
        self.assertIn("PLAY-access footprint is only a partial sample", "\n".join(logs.output))

    def test_a_failed_cue_does_not_announce_the_tune_it_did_not_reach(self):
        # The truncation notice fires after the cue commits: both `_cycle_cue`
        # and `_cycle_hard_relaunch` can still bail out with `is_done` set, and
        # the warning would then name the wrong song for a scene that is over.
        from c64cast.sid.waveform import WaveformScene

        def truncated(_sid_bytes, song=0, **_kwargs):
            return fake_host_emu(init_truncation="it reached its cycle/step cap")

        self.mock_host_emu_cls.side_effect = truncated
        # The constructor loads the file, so song 1's own notice fires there
        # rather than in setup(); it is asserted in WaveformInitTruncationTest.
        with quiet_logging():
            scene = WaveformScene(
                FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0
            )
            scene.setup()
        self.addCleanup(scene.teardown)

        def link_down(*_args, **_kwargs):
            raise RuntimeError("link down")

        with (
            patch.object(scene.api, "cue_song_reinit", link_down),
            # WARNING, not ERROR: the notice this test says is absent is a WARNING,
            # and a capture starting at ERROR could not see it either way.
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            self.assertIsNone(scene.cycle_style(scene.api))
        joined = "\n".join(logs.output)
        self.assertIn("cue_song_reinit failed", joined)
        self.assertNotIn("INIT did not run to completion", joined)
        self.assertTrue(scene.is_done)

    def test_both_footprints_partial_names_both(self):
        # A prefix on the write side must not hide the access side.
        from c64cast.sid.waveform import _partial_footprint_names

        self.assertEqual(_partial_footprint_names(False, True), "write")
        self.assertEqual(_partial_footprint_names(True, False), "PLAY-access")
        self.assertEqual(_partial_footprint_names(False, False), "write and PLAY-access")

    def test_cycle_keeps_the_default_play_bank_when_the_write_footprint_is_partial(self):
        # cycle_style's own write-footprint run read `.ram` and dropped
        # `.complete`, then derived the PLAY $01 bank from it. Getting $36 wrong
        # on a cue is a silent tune, and a prefix can create or destroy the
        # under-BASIC-ROM intersection either way, so None is the honest answer.
        from c64cast.hw.c64 import CPU
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            with (
                patch(
                    "c64cast.sid.waveform.ram_play_access_footprint",
                    return_value=FootprintSample(bytearray(65536), True),
                ),
                patch(
                    "c64cast.sid.waveform.ram_write_footprint",
                    return_value=FootprintSample(bytearray(65536), False),
                ),
                patch(
                    "c64cast.sid.waveform._play_bank_for_footprints",
                    return_value=CPU.PORT_BASIC_OUT,
                ) as bank_of,
                self.assertLogs("c64cast.sid.waveform", level="INFO") as logs,
            ):
                scene.cycle_style(api)
            bank_of.assert_not_called()
            self.assertEqual(api.cue_song_reinit_play_banks, [None])
            self.assertIn("keeping the default PLAY $01 bank", "\n".join(logs.output))
        finally:
            scene.teardown()

    def test_cycle_candidate_walk_stops_when_the_shared_budget_is_spent(self):
        # _MAX_CYCLE_CANDIDATES bounds the candidate COUNT, and each rejected
        # candidate drawing its own wall-clock deadline is 16 of them on the
        # render thread with the audio silenced. One budget across the walk is
        # what bounds the freeze; when it is gone the walk takes the first.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            scene._unified_layout = None
            spent = HostEmuBudget(0.0)
            with (
                patch(
                    "c64cast.sid.waveform.ram_play_access_footprint",
                    return_value=FootprintSample(bytearray(65536), True),
                ) as fp,
                self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
            ):
                new_song, _duration, layout, access_fp = scene._cycle_pick_candidate(65535, spent)
            fp.assert_not_called()
            self.assertIn("candidate search gave up", "\n".join(logs.output))
            self.assertEqual(new_song, 2)
            self.assertIsNone(layout)
            self.assertIsNone(access_fp)
        finally:
            scene.teardown()

    def test_cycle_refuses_a_subtune_whose_play_never_completes(self):
        # INIT and PLAY are separate entry points per subtune, so a pre-flight
        # gate that runs only at first load lets song 1 vouch for song N and a
        # subtune whose PLAY spins is cued onto the real machine.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        self._host_emu_per_song()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            api.cue_song_reinits.clear()
            api.sid_played = None

            def spinning(_sid_bytes, song=0, **_kwargs):
                emu = MagicMock()
                emu.regs.return_value = bytes(25)
                emu.last_routine_capped = True  # every PLAY pass bails
                emu.play_rate_hz.return_value = 60.0
                return emu

            self.mock_host_emu_cls.side_effect = spinning
            with self.assertLogs("c64cast.sid.waveform", level="ERROR") as logs:
                self.assertIsNone(scene.cycle_style(api))
            self.assertIn("never completes", "\n".join(logs.output))
            self.assertEqual(api.cue_song_reinits, [], "a refused subtune must not be cued")
            self.assertIsNone(api.sid_played)
            self.assertTrue(scene.is_done)
        finally:
            scene.teardown()

    def test_cycle_style_advances_song(self):
        # Header sets num_songs=4, start_song=1. Cycle should go 1→2.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            # Drop the setup-time recording; only the cycle is under test.
            api.sid_played = None
            api.cue_song_reinits.clear()
            # Drop the setup-time host-emu constructions.
            self.mock_host_emu_cls.reset_mock()
            label = scene.cycle_style(api)
            self.assertEqual(scene.song, 2)
            self.assertEqual(label, "song 2/4")
            # Fast path: the cycle cues the in-place re-INIT stub rather than
            # re-calling run_sid_player (a run_prg → VIC reset → flicker).
            self.assertEqual(api.cue_song_reinits, [2])
            self.assertIsNone(api.sid_played, "cycle must NOT re-run the full SID player")
            # The host emulator is rebuilt on the new song, and every construction
            # this cycle (the rebuild plus the rate probe) targets it.
            self.assertGreaterEqual(
                self.mock_host_emu_cls.call_count, 1, "host emulator must be rebuilt on cycle"
            )
            for call in self.mock_host_emu_cls.call_args_list:
                self.assertEqual(call.kwargs.get("song"), 2)
        finally:
            scene.teardown()

    def test_cycle_style_does_not_re_setup_vic(self):
        # The cycle must preserve VIC state: the old cycle_style called
        # _setup_hires, re-writing the bitmap zero-fill and the per-voice color
        # strips on every SHIFT.
        from c64cast.hw.c64 import SCREEN
        from c64cast.sid.voice_scope import BITMAP_STRIPS
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            cache_invalidations_before = api.cache_invalidations
            voice_color_addrs = []
            for top, _bot in BITMAP_STRIPS:
                addr = SCREEN.RAM + (top // 8) * 40
                voice_color_addrs.append(addr)
                self.assertIn(addr, api.regions)
            # Clear so we can detect any new writes the cycle makes.
            api.regions.pop(SCREEN.BITMAP, None)
            for addr in voice_color_addrs:
                api.regions.pop(addr, None)

            scene.cycle_style(api)
            self.assertEqual(
                api.cache_invalidations,
                cache_invalidations_before,
                "cycle must not invalidate_cache — VIC state "
                "is preserved across the in-place re-INIT",
            )
            self.assertNotIn(SCREEN.BITMAP, api.regions, "cycle must not re-zero the bitmap")
            for addr in voice_color_addrs:
                self.assertNotIn(addr, api.regions, "cycle must not re-paint voice color strips")
        finally:
            scene.teardown()

    def test_cycle_style_wraps_at_last_song(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        # Header has num_songs=4; start at 4 → wrap to 1.
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=4, duration_s=10.0)
        scene.setup()
        try:
            label = scene.cycle_style(api)
            self.assertEqual(scene.song, 1)
            self.assertEqual(label, "song 1/4")
        finally:
            scene.teardown()

    def test_cycle_style_single_song_returns_none(self):
        # Build a SID with num_songs=1 and verify cycle_style is a no-op.
        from c64cast.sid.waveform import WaveformScene

        single = bytearray(_make_sid_header(num_songs=1, start_song=1))
        with tempfile.NamedTemporaryFile("wb", suffix=".sid", delete=False) as f:
            f.write(single)
            f.write(bytes(2048))
            single_path = f.name
        try:
            api = FakeAPI()
            scene = WaveformScene(api, audio=None, file=single_path, song=1, duration_s=10.0)
            scene.setup()
            try:
                api.sid_played = None
                self.assertIsNone(scene.cycle_style(api))
                self.assertEqual(scene.song, 1)
                self.assertIsNone(api.sid_played)
            finally:
                scene.teardown()
        finally:
            os.unlink(single_path)

    def test_cycle_style_resets_duration_timer(self):
        # The new song should get its full duration_s — start_time must
        # be reset so the duration check in process_frame starts over.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            # Pretend the prior song nearly ran its full duration.
            scene.start_time -= 9.5
            old_start = scene.start_time
            scene.cycle_style(api)
            self.assertGreater(
                scene.start_time,
                old_start + 5.0,
                "cycle must reset start_time so the new song gets its full duration",
            )
        finally:
            scene.teardown()

    def test_cycle_style_starts_the_scope_when_the_backend_cued_the_subtune(self):
        api = FakeAPI()
        scene = waveform.WaveformScene(api, None, file=self.sid_path, song=1, duration_s=10.0)
        scene.setup()
        try:
            cued_at = time.time() - 0.5
            with patch.object(api, "sid_audio_start_time", return_value=cued_at):
                scene.cycle_style(api)
            self.assertEqual(scene._sid_start_time, cued_at)
        finally:
            scene.teardown()

    def test_cycle_style_relookups_songlengths(self):
        # When duration_s wasn't explicit and a SongLengths DB is present,
        # the new song's duration must be re-resolved from the DB.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        # First lookup (__init__ for song=1) → 120s; second (cycle to 2) → 45s.
        fake_db.lookup.side_effect = [120.0, 45.0]
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db)
        self.assertAlmostEqual(scene.duration_s, 120.0)
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertAlmostEqual(
                scene.duration_s,
                45.0,
                msg="cycle must re-resolve duration from the SongLengths DB for the new song",
            )
            # The DB was queried at init and at the cycle, each with the current song.
            self.assertEqual(fake_db.lookup.call_count, 2)
            self.assertEqual(fake_db.lookup.call_args_list[1].args[1], 2)
        finally:
            scene.teardown()

    def test_no_db_uses_fallback_duration_silently(self):
        # No songlengths DB at all is the expected, common state (no HVSC
        # unpacked) — must NOT warn, just fall back quietly.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        with self.assertNoLogs("c64cast.sid.waveform", level="WARNING"):
            scene = WaveformScene(api, audio=None, file=self.sid_path, song=1)
        self.assertAlmostEqual(scene.duration_s, WaveformScene.FALLBACK_DURATION_S)

    def test_db_miss_warns_and_uses_fallback_duration(self):
        # A DB is configured/detected but has no entry for this tune — that's
        # the surprising case worth flagging, unlike having no DB at all.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = None
        with self.assertLogs("c64cast.sid.waveform", level="WARNING") as cap:
            scene = WaveformScene(
                api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db
            )
        self.assertAlmostEqual(scene.duration_s, WaveformScene.FALLBACK_DURATION_S)
        self.assertTrue(any("not found in songlengths DB" in m for m in cap.output))

    def test_cycle_style_explicit_duration_survives_cycle(self):
        # A user-set duration_s must NOT be overwritten by a re-lookup —
        # explicit user intent wins, same as __init__'s precedence.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = 99.0
        scene = WaveformScene(
            api, audio=None, file=self.sid_path, song=1, duration_s=42.0, songlengths_db=fake_db
        )
        self.assertAlmostEqual(scene.duration_s, 42.0)
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 42.0)
        finally:
            scene.teardown()

    def test_cycle_style_keeps_a_duration_set_live(self):
        # The live menu's DURATION sets scene.duration_s mid-play. A cycle's
        # per-song re-lookup overwrote it with the DB length, though the same
        # value saved to the config would have held for every subtune.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = 99.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene = WaveformScene(
                api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db
            )
        self.assertAlmostEqual(scene.duration_s, 99.0)
        scene.setup()
        try:
            scene.duration_s = 42.0
            scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 42.0)
        finally:
            scene.teardown()

    def test_cycle_style_keeps_a_second_duration_set_live(self):
        # The first live DURATION becomes the explicit one. A second one, set
        # after that, has to hold through the next cycle too, not fall back to
        # the first.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = 99.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene = WaveformScene(
                api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db
            )
        scene.setup()
        try:
            scene.duration_s = 42.0
            scene.cycle_style(api)
            scene.duration_s = 17.0
            scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 17.0)
        finally:
            scene.teardown()

    def test_cycle_style_keeps_a_duration_set_live_over_a_configured_one(self):
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, duration_s=120.0)
        scene.setup()
        try:
            scene.duration_s = 42.0
            scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 42.0)
        finally:
            scene.teardown()

    def test_cycle_style_keeps_a_live_duration_equal_to_the_last_derived_one(self):
        # A cycle that re-applies the explicit value has to record it as the
        # scene's own, or a later live DURATION that happens to equal the song
        # length the scene derived before reads as unchanged and reverts.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = 99.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene = WaveformScene(
                api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db
            )
        scene.setup()
        try:
            scene.duration_s = 42.0
            scene.cycle_style(api)
            scene.duration_s = 99.0
            scene.cycle_style(api)
            self.assertAlmostEqual(scene.duration_s, 99.0)
        finally:
            scene.teardown()

    def test_cycle_style_skips_short_subtune(self):
        # Header num_songs=4. From song=1, song 2 is a 2s SFX (skip),
        # song 3 is a 60s tune (take). Cycle should land on song 3.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        # Init lookup for song 1, then cycle queries: song 2 (skip), song 3.
        fake_db.lookup.side_effect = [120.0, 2.0, 60.0]
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db)
        scene.setup()
        try:
            with self.assertLogs("c64cast.sid.waveform", level="INFO") as cap:
                label = scene.cycle_style(api)
            self.assertEqual(scene.song, 3, "cycle must skip the short song and land on 3")
            self.assertEqual(label, "song 3/4")
            self.assertAlmostEqual(scene.duration_s, 60.0)
            # The skip log surfaces the SFX, so the operator sees the two-song jump.
            self.assertTrue(
                any("skipping song 2/4" in line and "2.0s" in line for line in cap.output),
                f"expected skip log, got {cap.output!r}",
            )
        finally:
            scene.teardown()

    def test_cycle_style_no_skip_without_db(self):
        # No SongLengths DB means we have no basis to call anything "short"
        # — cycle must take the immediate next song regardless of length.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(
            api, audio=None, file=self.sid_path, song=1, duration_s=10.0
        )  # explicit so __init__ skips DB
        self.assertIsNone(scene.songlengths_db)
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertEqual(scene.song, 2, "no DB → no skip; advance one slot")
        finally:
            scene.teardown()

    def test_cycle_style_no_skip_when_duration_explicit(self):
        # An explicit duration_s is the user saying "play each subtune for exactly
        # this long", so the cycle must not skip short subtunes.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        # If the skip logic ran, it would query the DB.
        fake_db.lookup.return_value = 2.0
        scene = WaveformScene(
            api, audio=None, file=self.sid_path, song=1, duration_s=10.0, songlengths_db=fake_db
        )
        # __init__ doesn't lookup when duration_s is explicit.
        fake_db.lookup.reset_mock()
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertEqual(scene.song, 2)
            self.assertAlmostEqual(scene.duration_s, 10.0, msg="explicit duration_s must survive")
            fake_db.lookup.assert_not_called()
        finally:
            scene.teardown()

    def test_cycle_style_no_skip_on_db_miss(self):
        # DB returns None for the candidate (no entry) → we have no basis
        # to call it short, so take it. (A miss is not the same as short.)
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.side_effect = [None, None]  # init + cycle, both miss
        with self.assertLogs("c64cast.sid.waveform", level="WARNING"):
            scene = WaveformScene(
                api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db
            )
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertEqual(scene.song, 2, "DB miss must not trigger skip")
        finally:
            scene.teardown()

    def test_cycle_style_all_short_falls_through(self):
        # Every other subtune is below threshold, so the cycle lands on the first
        # candidate anyway and keeps the prior duration_s.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        # Init: song 1 → 30s. Cycle: every candidate (2, 3, 4) returns 1s.
        fake_db.lookup.side_effect = [30.0, 1.0, 1.0, 1.0]
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=1, songlengths_db=fake_db)
        self.assertAlmostEqual(scene.duration_s, 30.0)
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertEqual(scene.song, 2, "all-short → land on first candidate (2)")
            # Cycle queried each of the other 3 songs (n-1 attempts).
            self.assertEqual(fake_db.lookup.call_count, 4)
            # Prior duration kept: the all-short fall-through is too rare to
            # special-case.
            self.assertAlmostEqual(scene.duration_s, 30.0)
        finally:
            scene.teardown()

    def test_init_honors_short_start_song(self):
        # Startup is exempt from the skip logic: an SFX pinned as the start song
        # plays. Skip only applies on a SHIFT cycle.
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        fake_db = MagicMock()
        fake_db.lookup.return_value = 1.5  # short, but explicitly chosen
        scene = WaveformScene(api, audio=None, file=self.sid_path, song=2, songlengths_db=fake_db)
        self.assertEqual(scene.song, 2)
        self.assertAlmostEqual(
            scene.duration_s,
            1.5,
            msg="startup must honor the configured song's length, no matter how short",
        )


class WaveformPollCatchupTest(unittest.TestCase):
    """_poll_regs derives the host emulator's PLAY-tick count from wall-clock
    elapsed since the real SID started, not from poll-wakeup count — so the
    scope catches up through the _setup_hires gap and doesn't drift behind
    the audio. These tests drive _poll_regs directly with a controlled clock
    and a stubbed host emulator + emulator."""

    def setUp(self):
        self.sid_path = _write_sid_to_tempfile()
        patcher = patch("c64cast.sid.waveform.SidHostEmu")
        self.addCleanup(patcher.stop)
        cls = patcher.start()
        cls.return_value = fake_host_emu()

    def tearDown(self):
        os.unlink(self.sid_path)

    def _scene(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, song=1, duration_s=10.0, system="NTSC"
        )
        # Fresh controllable stubs for the poll path.
        scene._host_emu = MagicMock()
        scene._host_emu.regs.return_value = bytes(25)
        scene._host_emu.retriggers.return_value = (False, False, False)
        scene.emulator = MagicMock()
        # _poll_regs feeds every chip's emulator; for a single-SID tune that's
        # just the primary. Point the list at the same stub the test asserts on.
        scene._emulators = [scene.emulator]
        scene._reg_poll_hz = 60.0
        scene._poll_dt = 1.0 / 60.0
        # Pinned, not inherited from __init__: the constructor floors its value
        # against a PLAY pass timed on the real clock, which would make every
        # batch bound here depend on how fast the machine was at construction.
        scene._poll_period = 1.0 / 60.0
        scene._ticks_done = 0
        return scene

    def test_catches_up_to_wallclock_target(self):
        scene = self._scene()
        # 5 frames of elapsed time at 60 Hz → 5 PLAY ticks expected. Monotonic
        # is frozen so the batch's time bound can't race the tick count.
        scene._sid_start_time = 1000.0
        with (
            patch.object(waveform, "time", FrozenClock(1000.0 + 5 / 60.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic")),
        ):
            scene._poll_regs()
        self.assertEqual(scene._host_emu.tick_play.call_count, 5)
        self.assertEqual(scene._ticks_done, 5)
        # Envelope advanced once per caught-up tick, each by the fixed dt.
        self.assertEqual(scene.emulator.advance_envelopes.call_count, 5)
        scene.emulator.advance_envelopes.assert_called_with(scene._poll_dt)

    def test_the_batch_is_followed_by_a_look_at_what_the_machine_rolled(self):
        for readable in (True, False):
            with self.subTest(supports_read=readable):
                scene = self._scene()
                scene._sid_start_time = 1000.0
                profile = replace(scene.api.profile, supports_read=readable)
                with (
                    patch.object(scene.api, "profile", profile),
                    patch.object(waveform, "time", FrozenClock(1000.0 + 5 / 60.0)),
                    patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic")),
                ):
                    scene._poll_regs()
                follow = cast(Mock, scene._host_emu.follow_machine_rolls)
                self.assertEqual(
                    follow.call_args_list,
                    [((scene.api.read_memory, scene._reg_poll_hz),)] if readable else [],
                )

    def test_no_ticks_when_not_yet_due(self):
        scene = self._scene()
        scene._ticks_done = 10
        scene._sid_start_time = 1000.0
        # Only ~10 frames elapsed but we've already done 10 ticks.
        with patch.object(waveform, "time", FrozenClock(1000.0 + 10 / 60.0)):
            scene._poll_regs()
        scene._host_emu.tick_play.assert_not_called()
        self.assertEqual(scene._ticks_done, 10)

    def test_catchup_is_capped(self):
        scene = self._scene()
        # A long stall, thousands of frames behind: catch-up is bounded to
        # _MAX_CATCHUP_TICKS per wakeup and resyncs over later ones. The batch's
        # other bound is wall clock, frozen here so the count is what is tested.
        scene._sid_start_time = 1000.0
        with (  # 6000 frames @ 60 Hz behind
            patch.object(waveform, "time", FrozenClock(1000.0 + 100.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic")),
        ):
            scene._poll_regs()
        self.assertEqual(scene._host_emu.tick_play.call_count, scene._MAX_CATCHUP_TICKS)
        self.assertEqual(scene._ticks_done, scene._MAX_CATCHUP_TICKS)

    def test_catchup_stops_at_half_a_poll_period_when_play_is_expensive(self):
        # _MAX_CATCHUP_TICKS is a COUNT and the tune sets what a tick costs: a
        # PLAY staying legally under the host emulator's per-pass cap measured
        # 15.8 ms, making the 120-tick batch 1.9 s on a thread whose period is
        # 1/60 s.
        scene = self._scene()
        scene._sid_start_time = 1000.0
        with (  # 6000 frames behind, 5 ms of host time per monotonic reading
            patch.object(waveform, "time", FrozenClock(1000.0 + 100.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.005)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            scene._poll_regs()
        # Half of a 1/60 s period is 8.3 ms, so the second tick ends the batch
        # — far short of the 120 the count alone would have allowed.
        self.assertEqual(scene._host_emu.tick_play.call_count, 2)
        self.assertEqual(scene._ticks_done, 2)
        self.assertIn("can't keep up", "\n".join(logs.output))

    def test_a_full_batch_that_used_its_whole_bound_still_warns(self):
        # The pass count cannot express this: exactly one tick was due, it ran,
        # and it outlasted the batch's whole time bound. Warning only on a SHORT
        # batch left the 400 Hz multispeed case reported as healthy.
        scene = self._scene()
        scene._sid_start_time = 1000.0
        with (  # exactly one tick due, and it costs 500 ms
            patch.object(waveform, "time", FrozenClock(1000.0 + 1 / 60.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.5)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            scene._poll_regs()
        self.assertEqual(scene._host_emu.tick_play.call_count, 1)
        self.assertEqual(scene._ticks_done, 1, "the batch ran every pass it was asked for")
        self.assertIn("can't keep up", "\n".join(logs.output))

    def test_a_backlog_that_clears_at_once_is_not_reported_as_lag(self):
        # The scope starts a third of a second behind the chip.
        scene = self._scene()
        scene._reg_poll_hz = 208.0
        scene._poll_dt = scene._poll_period = 1 / 208.0
        scene._sid_start_time = 1000.0
        with (
            patch.object(waveform, "time", FrozenClock(1000.33)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.00019)),
            self.assertNoLogs("c64cast.sid.waveform", level="WARNING"),
        ):
            scene._poll_regs()
        self.assertEqual(scene._ticks_done, 13)

    def test_a_batch_that_loses_ground_to_its_own_run_time_is_reported_as_lag(self):
        # 4 ticks are 10 ms of song, and the thread sleeps 8 ms after the 4 ms
        # they take to run.
        scene = self._scene()
        scene._reg_poll_hz, scene._poll_dt, scene._poll_period = 400.0, 0.0025, 0.008
        scene._sid_start_time = 1000.0
        with (
            patch.object(waveform, "time", FrozenClock(1000.025)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.0011)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            scene._poll_regs()
        self.assertEqual(scene._ticks_done, 4)
        self.assertIn("can't keep up", "\n".join(logs.output))

    def test_the_catchup_warning_is_reached_again_for_the_next_subtune(self):
        """The warning is one-shot per *tune*, not per scene. A SHIFT cycle
        loads a subtune with its own INIT/PLAY pair, and the verdict has to be
        reached again: the old latch made a scene that warned on song 1 silent
        about every later subtune, including one whose PLAY is worse."""
        scene = self._scene()

        def poll_one_expensive_pass():
            scene._sid_start_time = 1000.0
            with (
                patch.object(waveform, "time", FrozenClock(1000.0 + 1 / 60.0)),
                patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.5)),
            ):
                scene._poll_regs()

        with self.assertLogs("c64cast.sid.waveform", level="WARNING") as first:
            poll_one_expensive_pass()
        self.assertIn("can't keep up", "\n".join(first.output))

        # Same tune, same expensive PLAY: silent, which is what the latch is for.
        with self.assertNoLogs("c64cast.sid.waveform", level="WARNING"):
            poll_one_expensive_pass()

        with (
            patch("c64cast.sid.waveform.PollThread"),
            patch.object(waveform, "time", FrozenClock(1000.0)),
        ):
            scene._cycle_reset_render_state()
        with self.assertLogs("c64cast.sid.waveform", level="WARNING") as after:
            poll_one_expensive_pass()
        self.assertIn("can't keep up", "\n".join(after.output))

    def test_poll_period_is_stretched_when_one_pass_costs_more_than_the_rate_allows(self):
        # The tune sets the PLAY rate and what a pass costs, so it can set a poll
        # period smaller than one indivisible pass: the batch's time bound then
        # bounds nothing and the thread runs back to back, taking the render
        # thread's CPU with it under the GIL. The wakeup period stretches; the
        # per-tick song dt must not, or the ADSR envelopes advance wrongly.
        scene = self._scene()
        with (
            patch.object(scene, "_detect_play_rate_hz", return_value=(60.0, 0.05)),
            patch("c64cast.sid.waveform.PollThread") as poll_cls,
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            scene._resolve_poll_rate()
        self.assertAlmostEqual(scene._poll_dt, 1.0 / 60.0, msg="song time per tick is unchanged")
        # A 50 ms pass may fill half a wakeup, so the wakeup is 100 ms.
        self.assertAlmostEqual(scene._poll_period, 0.1)
        # ...and the thread has to actually wake at it. A stretched period that
        # nothing sleeps on is the same bug in a different place.
        self.assertAlmostEqual(poll_cls.call_args.kwargs["period"], 0.1)
        self.assertIn("one PLAY pass costs", "\n".join(logs.output))

    def test_poll_period_matches_the_tick_rate_when_passes_are_cheap(self):
        scene = self._scene()
        with (
            patch.object(scene, "_detect_play_rate_hz", return_value=(60.0, 0.0005)),
            self.assertNoLogs("c64cast.sid.waveform", level="WARNING"),
        ):
            scene._resolve_poll_rate()
        self.assertAlmostEqual(scene._poll_period, scene._poll_dt)

    def test_the_catchup_bound_is_sized_off_the_wakeup_period_not_the_tick_rate(self):
        # The stretched wakeup period is what makes one PLAY pass fit inside the
        # batch's allowance. Sizing the allowance off the per-tick song dt leaves
        # it at its old, too-small value: the thread sleeps longer but the batch
        # is still cut off after a pass or two.
        scene = self._scene()
        scene._poll_period = 1.0  # one pass is expensive; the wakeup is slow
        scene._sid_start_time = 1000.0
        with (  # 6000 frames behind, 5 ms of host time per monotonic reading
            patch.object(waveform, "time", FrozenClock(1000.0 + 100.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.005)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING"),
        ):
            scene._poll_regs()
        # Half of the 1/60 s TICK dt is 8.3 ms, which the sibling test above
        # pins at exactly two passes. Half of the 1 s WAKEUP period is not.
        self.assertGreater(
            scene._host_emu.tick_play.call_count,
            2,
            "the batch must be sized off the period the thread actually sleeps",
        )

    def test_catchup_lag_is_reported_once_not_per_wakeup(self):
        scene = self._scene()
        scene._sid_start_time = 1000.0
        with (
            patch.object(waveform, "time", FrozenClock(1000.0 + 100.0)),
            patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.005)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            for _ in range(4):
                scene._poll_regs()
        self.assertEqual(len(logs.output), 1, "the condition lasts all scene; the log must not")


class WaveformPoolPickTest(unittest.TestCase):
    """`file =` spec accepts directories / globs / comma combinations.
    Single-file specs stay deterministic; multi-file pools pick a random
    candidate per setup() and skip SIDs that fail payload validation."""

    def setUp(self):
        # The synthetic SIDs here would not survive the real host emulator.
        patcher = patch("c64cast.sid.waveform.SidHostEmu")
        self.addCleanup(patcher.stop)
        self.mock_host_emu_cls = patcher.start()
        self.mock_host_emu_cls.return_value = fake_host_emu()
        fp = patch(
            "c64cast.sid.waveform.ram_write_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(fp.stop)
        fp.start()
        # ram_play_access_footprint picks the display bank; stubbed for the
        # same reason.
        afp = patch(
            "c64cast.sid.waveform.ram_play_access_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(afp.stop)
        afp.start()
        # setup()'s own footprinting goes through analyze_placement, which builds
        # its own real emulators inside sid_host_emu and so is not covered by
        # the two stubs above.
        ap = patch(
            "c64cast.sid.waveform.analyze_placement",
            return_value=PlacementFootprints(
                avoid=bytearray(65536),
                display=bytearray(65536),
                play_bank=None,
                trusted=True,
            ),
        )
        self.addCleanup(ap.stop)
        ap.start()
        self.tmpdir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

    def _write_sid(self, filename: str, **header_kwargs) -> str:
        path = os.path.join(self.tmpdir, filename)
        with open(path, "wb") as f:
            f.write(_make_sid_header(**header_kwargs))
            f.write(bytes(2048))
        return path

    def test_the_pool_walk_shares_one_analysis_budget(self):
        # Each candidate costs an INIT plus a 50-pass PLAY pre-flight, and the
        # tune prices both: a directory of crafted tunes measured ~1.1 s per
        # candidate, so _MAX_PICK_ATTEMPTS of them blocked the constructing
        # thread for ~8.8 s. A budget per candidate is no bound on the walk.
        #
        # The discriminator is a clock the test advances by 5 s per emulator
        # built, against a 6 s budget: shared, the first candidate is refused
        # for spinning and the second for the budget being gone. Per candidate,
        # the second would draw a fresh 6 s and be refused for spinning too, so
        # the two messages appearing together is the proof.
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        self._write_sid("two.sid", name=b"TWO")
        now = [0.0]
        emu = self.mock_host_emu_cls.return_value
        emu.last_routine_capped = True  # every pass looks non-terminating

        def build_emu(*_args, **_kwargs):
            now[0] += 5.0
            return emu

        self.mock_host_emu_cls.side_effect = build_emu
        with (
            patch(
                "c64cast.sid.waveform.HostEmuBudget",
                lambda *a, **kw: HostEmuBudget(6.0, clock=lambda: now[0]),
            ),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
            self.assertRaisesRegex(ValueError, "none could be loaded"),
        ):
            WaveformScene(FakeAPI(), audio=None, file=self.tmpdir, duration_s=10.0)
        joined = "\n".join(logs.output)
        self.assertIn("spins on a raster", joined, "the first candidate is judged on its own")
        self.assertIn(
            "could not be pre-flighted",
            joined,
            "the second candidate inherits what the first spent",
        )

    def test_a_candidate_refused_on_the_budget_says_so_rather_than_blaming_the_tune(self):
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        scene_cls = WaveformScene
        with (
            patch("c64cast.sid.waveform.HostEmuBudget", lambda *a, **kw: HostEmuBudget(0.0)),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
            self.assertRaises(ValueError),
        ):
            scene_cls(FakeAPI(), audio=None, file=self.tmpdir, duration_s=10.0)
        joined = "\n".join(logs.output)
        self.assertIn("could not be pre-flighted", joined)
        self.assertNotIn("spins on a raster", joined)

    def test_directory_spec_picks_from_pool(self):
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("alpha.sid", name=b"ALPHA")
        self._write_sid("beta.sid", name=b"BETA")
        api = FakeAPI()
        # Force the seed so the pick is deterministic for the assertion;
        # behavior under any seed is "lands on one of the candidates".
        random.seed(0)
        scene = WaveformScene(api, audio=None, file=self.tmpdir, duration_s=10.0)
        self.assertIn(os.path.basename(scene._sid_file), {"alpha.sid", "beta.sid"})
        # Pool is preserved for re-pick at setup().
        self.assertEqual(len(scene._candidates), 2)

    def test_glob_spec_picks_from_matches(self):
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("a.sid")
        self._write_sid("b.sid")
        # Drop a non-matching file in the same dir to confirm the glob
        # filters extensions even when the OS would happily list it.
        with open(os.path.join(self.tmpdir, "ignore.txt"), "w", encoding="utf-8") as f:
            f.write("")
        api = FakeAPI()
        random.seed(0)
        scene = WaveformScene(
            api, audio=None, file=os.path.join(self.tmpdir, "*.sid"), duration_s=10.0
        )
        self.assertTrue(scene._sid_file.endswith(".sid"))
        self.assertEqual(len(scene._candidates), 2)

    def test_comma_spec_unions_entries(self):
        from c64cast.sid.waveform import WaveformScene

        p1 = self._write_sid("solo.sid")
        # A second dir with two more sids — the comma-combined spec should
        # pick from all 3 candidates.
        d2 = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d2, ignore_errors=True))
        with open(os.path.join(d2, "x.sid"), "wb") as f:
            f.write(_make_sid_header())
            f.write(bytes(2048))
        with open(os.path.join(d2, "y.sid"), "wb") as f:
            f.write(_make_sid_header())
            f.write(bytes(2048))
        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=f"{p1}, {d2}", duration_s=10.0)
        self.assertEqual(len(scene._candidates), 3)

    def test_init_retries_when_first_pick_overlaps_bitmap(self):
        """A pool containing one invalid + one valid SID must NOT raise —
        the invalid candidate gets skipped at pick time, valid one wins."""
        from c64cast.sid.waveform import WaveformScene

        # Bad: load_addr at $2700 collides with the hires bitmap area.
        self._write_sid("bad.sid", load_addr=0x2700, data_offset=124)
        # Good: load_addr at $1000 sits below the bitmap area.
        self._write_sid("good.sid", load_addr=0x1000, data_offset=124)
        api = FakeAPI()
        # Seed so the bad SID is attempted first: under seed 1 the shuffle of
        # [bad, good] puts bad first, and without the retry loop this raises.
        random.seed(1)
        scene = WaveformScene(api, audio=None, file=self.tmpdir, duration_s=10.0)
        self.assertTrue(scene._sid_file.endswith("good.sid"))

    def test_init_raises_when_every_candidate_invalid(self):
        from c64cast.sid.waveform import WaveformScene

        # Both candidates span bank 0's AND bank 2's display ($2700 past
        # $A000), so neither can host the display -> all rejected -> raise.
        big = bytes(0xBF40 - 0x2700)
        for fn in ("bad1.sid", "bad2.sid"):
            with open(os.path.join(self.tmpdir, fn), "wb") as f:
                f.write(_make_sid_header(load_addr=0x2700, data_offset=124))
                f.write(big)
        api = FakeAPI()
        # Each invalid candidate logs a "skipping" warning before the final
        # raise; assertLogs asserts it and keeps it off the console.
        with self.assertLogs("c64cast.sid.waveform", level="WARNING"):
            with self.assertRaisesRegex(ValueError, "none could be loaded"):
                WaveformScene(api, audio=None, file=self.tmpdir, duration_s=10.0)

    def _write_psid(self, filename: str, **psid_kwargs) -> str:
        path = os.path.join(self.tmpdir, filename)
        with open(path, "wb") as f:
            f.write(make_psid(payload=bytes(2048), **psid_kwargs))
        return path

    def _scene_on(self, *, chips=(), mode="prefer", **profile_kwargs):
        """A scene over the pool directory whose backend declares `chips` and
        runs `[hardware].host_sid_tune_match` = `mode`."""
        from c64cast.hw.backend import HardwareProfile
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        api.profile = HardwareProfile(
            name="Fake TR",
            family="fake",
            host_sid_chips=chips,
            host_sid_tune_match=mode,
            **profile_kwargs,
        )
        return WaveformScene(api, audio=None, file=self.tmpdir, duration_s=10.0)

    def test_pool_prefers_a_tune_the_declared_chips_can_play(self):
        # One 6581 tune, four 8580 tunes: without the bias the 6581 is picked
        # one time in five, so landing on it under every seed is the bias.
        self._write_psid("match.sid", model="6581")
        for i in range(4):
            self._write_psid(f"miss{i}.sid", model="8580")
        for seed in range(6):
            random.seed(seed)
            scene = self._scene_on(chips=((0xD400, "6581"),))
            self.assertEqual(os.path.basename(scene._sid_file), "match.sid")

    def test_pool_skips_a_2sid_tune_on_a_single_sid_machine(self):
        # The declared chip table describes the whole machine, so a tune
        # driving $D420 has half its voices landing on nothing.
        self._write_psid("mono.sid", model="6581")
        for i in range(4):
            self._write_psid(f"stereo{i}.sid", model="6581", second_sid_addr=0xD420)
        for seed in range(6):
            random.seed(seed)
            scene = self._scene_on(chips=((0xD400, "6581"),))
            self.assertEqual(os.path.basename(scene._sid_file), "mono.sid")

    def test_pool_judges_a_websid_tune_by_its_whole_list(self):
        # The machine lacks only the eighth SID, whose entry is the last one a
        # websid header can hold.
        seven_bases = tuple(range(0xD400, 0xD4E0, 0x20))
        too_wide = os.path.join(self.tmpdir, "eight.sid")
        with open(too_wide, "wb") as f:
            f.write(make_websid([addr_byte << 8 for addr_byte in range(0x42, 0x50, 2)]))
        fits = self._write_psid("mono.sid", model="6581")
        scene = self._scene_on(chips=tuple((base, "6581") for base in seven_bases))
        self.assertEqual(scene._order_by_host_fit([too_wide, fits]), [fits, too_wide])

    def test_off_leaves_the_pool_alone(self):
        self._write_psid("match.sid", model="6581")
        for i in range(4):
            self._write_psid(f"miss{i}.sid", model="8580")
        picked = set()
        for seed in range(6):
            random.seed(seed)
            scene = self._scene_on(chips=((0xD400, "6581"),), mode="off")
            picked.add(os.path.basename(scene._sid_file))
        self.assertTrue(picked - {"match.sid"}, "off must not bias the pool")

    def test_an_assumed_host_model_does_not_narrow_the_pool(self):
        # Dropping tunes out of someone's directory on the strength of the
        # NTSC/PAL guess is not a trade worth making.
        self._write_psid("match.sid", model="6581")
        for i in range(4):
            self._write_psid(f"miss{i}.sid", model="8580")
        picked = set()
        for seed in range(6):
            random.seed(seed)
            scene = self._scene_on(host_sid_model="6581", host_sid_model_assumed=True)
            picked.add(os.path.basename(scene._sid_file))
        self.assertTrue(picked - {"match.sid"})

    def test_require_falls_back_and_warns_when_nothing_fits(self):
        # A mis-declared machine surfaces as a line in the log, not as a scene
        # that can never start.
        for i in range(3):
            self._write_psid(f"miss{i}.sid", model="8580")
        random.seed(0)
        with self.assertLogs("c64cast.sid.waveform", level="WARNING") as cm:
            scene = self._scene_on(chips=((0xD400, "6581"),), mode="require")
        self.assertTrue(scene._sid_file.endswith(".sid"))
        self.assertTrue(any("none of the 3 candidates" in r.getMessage() for r in cm.records))

    def test_require_drops_misfits_from_the_pool(self):
        self._write_psid("match.sid", model="6581")
        self._write_psid("miss.sid", model="8580")
        scene = self._scene_on(chips=((0xD400, "6581"),), mode="require")
        self.assertEqual(
            scene._order_by_host_fit(
                [os.path.join(self.tmpdir, n) for n in ("miss.sid", "match.sid")]
            ),
            [os.path.join(self.tmpdir, "match.sid")],
        )

    def test_prefer_keeps_misfits_as_a_fallback_tail(self):
        self._write_psid("match.sid", model="6581")
        self._write_psid("miss.sid", model="8580")
        scene = self._scene_on(chips=((0xD400, "6581"),), mode="prefer")
        self.assertEqual(
            [
                os.path.basename(p)
                for p in scene._order_by_host_fit(
                    [os.path.join(self.tmpdir, n) for n in ("miss.sid", "match.sid")]
                )
            ],
            ["match.sid", "miss.sid"],
        )

    def test_an_unreadable_candidate_sorts_to_the_back(self):
        # It is going to fail _load_sid_file too; the loader is what can
        # describe the failure properly.
        self._write_psid("match.sid", model="6581")
        junk = os.path.join(self.tmpdir, "junk.sid")
        with open(junk, "wb") as f:
            f.write(b"not a sid file at all")
        scene = self._scene_on(chips=((0xD400, "6581"),), mode="prefer")
        self.assertEqual(
            [
                os.path.basename(p)
                for p in scene._order_by_host_fit([junk, os.path.join(self.tmpdir, "match.sid")])
            ],
            ["match.sid", "junk.sid"],
        )

    def test_a_duration_set_live_outlasts_the_next_pool_pick(self):
        # The live menu's DURATION sets scene.duration_s between plays. The
        # next pick's song-length lookup overwrote it, though the same value
        # saved to the config would have held for every pick.
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        self._write_sid("two.sid", name=b"TWO")
        fake_db = MagicMock()
        fake_db.lookup.return_value = 99.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene = WaveformScene(FakeAPI(), audio=None, file=self.tmpdir, songlengths_db=fake_db)
        self.assertAlmostEqual(scene.duration_s, 99.0)
        scene.duration_s = 42.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene.prepare_next()
        self.assertAlmostEqual(scene.duration_s, 42.0)

    def test_a_duration_set_live_outlasts_a_configured_one_at_the_next_pool_pick(self):
        # A configured duration_s is explicit already. The live menu's
        # DURATION, set after it, has to hold through the next pick rather
        # than revert to the configured value.
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        self._write_sid("two.sid", name=b"TWO")
        scene = WaveformScene(FakeAPI(), audio=None, file=self.tmpdir, duration_s=120.0)
        scene.duration_s = 42.0
        scene.prepare_next()
        self.assertAlmostEqual(scene.duration_s, 42.0)

    def test_a_duration_stepped_up_and_back_is_no_live_change(self):
        # The menu steps by adding its step, so +5 then -5 from 123.456 leaves
        # 123.45600000000002. Read as a live change, that pinned the old song's
        # length on every later pick instead of looking each one up.
        from types import SimpleNamespace

        from c64cast.scenes.overlays.menu import _build_duration
        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        self._write_sid("two.sid", name=b"TWO")
        fake_db = MagicMock()
        fake_db.lookup.return_value = 123.456
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene = WaveformScene(FakeAPI(), audio=None, file=self.tmpdir, songlengths_db=fake_db)
        item = _build_duration(scene, SimpleNamespace(), None, None, None)
        assert item is not None
        item.change(+1)
        item.change(-1)
        fake_db.lookup.return_value = 200.0
        with self.assertLogs("c64cast.sid.waveform", level="INFO"):
            scene.prepare_next()
        self.assertIsNone(scene._explicit_duration_s)
        self.assertAlmostEqual(scene.duration_s, 200.0)

    def test_a_configured_zero_duration_runs_until_stopped_from_the_start(self):
        # build_scene writes `duration_s = inf` for a configured 0 after the
        # constructor. The scene has to have derived inf itself, or that write
        # reads as a live DURATION change and the 0 holds only by accident.
        import math

        from c64cast.sid.waveform import WaveformScene

        self._write_sid("one.sid", name=b"ONE")
        self._write_sid("two.sid", name=b"TWO")
        scene = WaveformScene(FakeAPI(), audio=None, file=self.tmpdir, duration_s=0.0)
        self.assertEqual(scene.duration_s, math.inf)
        scene.duration_s = math.inf  # build_scene's write
        self.assertFalse(scene._duration_set_live())
        scene.prepare_next()
        self.assertEqual(scene.duration_s, math.inf)

    def test_single_file_pool_skips_repick_at_setup(self):
        """Single-file specs stay deterministic AND keep cycle_style
        mutations (self.song advances) across setup/teardown cycles — the
        re-pick is suppressed when the pool has exactly one entry."""
        from c64cast.sid.waveform import WaveformScene

        path = self._write_sid("only.sid")
        api = FakeAPI()
        scene = WaveformScene(api, audio=None, file=path, duration_s=10.0, song=1)
        scene.setup()
        try:
            scene.cycle_style(api)
            self.assertEqual(scene.song, 2)
            # Teardown + re-setup must preserve the cycled subtune.
            scene.teardown()
            scene.setup()
            self.assertEqual(
                scene.song,
                2,
                "single-file pool must NOT re-pick at setup "
                "(would reset cycle_style mutations to start_song)",
            )
        finally:
            scene.teardown()


class TargetFpsTest(unittest.TestCase):
    def test_scene_target_fps_overrides_default(self):
        from c64cast.app.playlist import Playlist
        from tests.test_playlist import FakeApi, FakeScene

        scenes = [FakeScene("A", frames_until_done=2)]
        scenes[0].target_fps = 15.0
        pl = Playlist(
            scenes,
            FakeApi(),
            target_fps=60.0,
            heartbeat_interval=0.0,
            interstitial_factory=lambda name: FakeScene(f"t:{name}", frames_until_done=1),
        )
        ft = pl.frame_time_for(scenes[0])
        self.assertAlmostEqual(ft, 1.0 / 15.0)

    def test_bitmap_default_to_30fps(self):
        from c64cast.app.playlist import Playlist
        from tests.test_playlist import FakeApi, FakeScene

        s = FakeScene("A")
        # No explicit target_fps, but a "bitmap" display mode (cap = 30).
        s.display_mode = MagicMock(is_bitmapped=True, default_target_fps=30.0)
        pl = Playlist(
            [s],
            FakeApi(),
            target_fps=60.0,
            heartbeat_interval=0.0,
            interstitial_factory=lambda name: FakeScene(f"t:{name}", frames_until_done=1),
        )
        ft = pl.frame_time_for(s)
        self.assertAlmostEqual(ft, 1.0 / 30.0)

    def test_non_bitmap_uses_default(self):
        from c64cast.app.playlist import Playlist
        from tests.test_playlist import FakeApi, FakeScene

        s = FakeScene("A")
        s.display_mode = MagicMock(is_bitmapped=False, default_target_fps=None)
        pl = Playlist(
            [s],
            FakeApi(),
            target_fps=60.0,
            heartbeat_interval=0.0,
            interstitial_factory=lambda name: FakeScene(f"t:{name}", frames_until_done=1),
        )
        ft = pl.frame_time_for(s)
        self.assertAlmostEqual(ft, 1.0 / 60.0)


class WaveformVizKnobsTest(unittest.TestCase):
    """Coverage for the auto-time-base, persistence, and scroll_columns
    knobs added on top of the redraw-from-scratch base implementation."""

    def setUp(self):
        self.sid_path = _write_sid_to_tempfile()
        patcher = patch("c64cast.sid.waveform.SidHostEmu")
        self.addCleanup(patcher.stop)
        mock_host = patcher.start()
        mock_host.return_value = fake_host_emu()
        fp = patch(
            "c64cast.sid.waveform.ram_write_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(fp.stop)
        fp.start()
        # ram_play_access_footprint picks the display bank; stubbed for the
        # same reason.
        afp = patch(
            "c64cast.sid.waveform.ram_play_access_footprint",
            return_value=FootprintSample(bytearray(65536), True),
        )
        self.addCleanup(afp.stop)
        afp.start()
        # setup()'s own footprinting goes through analyze_placement, which builds
        # its own real emulators inside sid_host_emu and so is not covered by
        # the two stubs above.
        ap = patch(
            "c64cast.sid.waveform.analyze_placement",
            return_value=PlacementFootprints(
                avoid=bytearray(65536),
                display=bytearray(65536),
                play_bank=None,
                trusted=True,
            ),
        )
        self.addCleanup(ap.stop)
        ap.start()

    def tearDown(self):
        os.unlink(self.sid_path)

    def test_default_knobs_take_fast_path(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(FakeAPI(), audio=None, file=self.sid_path, duration_s=10.0)
        self.assertTrue(scene._fast_path, "default config must keep the fast redraw path")
        self.assertEqual(scene.scroll_columns, [0, 0, 0])
        self.assertEqual(scene.persistence, "off")
        self.assertEqual(scene._echo_depth, 0)
        self.assertEqual(scene._voice_render_modes, ["fast", "fast", "fast"])

    def test_auto_time_window_matches_freq(self):
        from c64cast.sid.sidemu import ACCUMULATOR_RANGE
        from c64cast.sid.voice_scope import BITMAP_W
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            time_base="auto",
            auto_cycles=4.0,
        )
        # Force voice 0 audible with a real freq value.
        v = scene.emulator.voices[0]
        v.freq = 4400  # arbitrary — picks a real period
        v.control = WAVE_SAWTOOTH  # primary_waveform non-zero
        v.envelope_level = 0.8
        period_s = ACCUMULATOR_RANGE / (v.freq * scene.emulator.clock)
        expected = 4.0 * period_s
        # Full-screen window covers auto_cycles periods.
        got = scene._voice_time_window_s(0, BITMAP_W)
        self.assertAlmostEqual(got, expected, places=10)

    def test_auto_time_window_scales_with_n_cols(self):
        """Bug regression: in scroll mode each new batch of n_cols covers
        a slice of the full-screen window proportional to n_cols/BITMAP_W.
        Without this scaling, a small scroll batch sampled `auto_cycles`
        full periods into a few pixels and the trace went random."""
        from c64cast.sid.voice_scope import BITMAP_W
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            time_base="auto",
            auto_cycles=4.0,
        )
        v = scene.emulator.voices[0]
        v.freq = 4400
        v.control = WAVE_SAWTOOTH
        v.envelope_level = 0.8
        full = scene._voice_time_window_s(0, BITMAP_W)
        # n_cols = 4 (one scroll step) → 4/320 of the full window.
        partial = scene._voice_time_window_s(0, 4)
        self.assertAlmostEqual(partial, full * 4 / BITMAP_W, places=12)

    def test_auto_silent_voice_falls_back_to_wallclock(self):
        from c64cast.sid.voice_scope import BITMAP_W
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            target_fps=60.0,
            time_base="auto",
            auto_cycles=4.0,
        )
        # freq=0 → fallback. _voice_time_window_s with n_cols=BITMAP_W
        # should equal one full display-frame of audio time.
        scene.emulator.voices[0].freq = 0
        scene.emulator.voices[0].control = 0
        scene.emulator.voices[0].envelope_level = 0.0
        got = scene._voice_time_window_s(0, BITMAP_W)
        self.assertAlmostEqual(got, 1.0 / 60.0, places=10)
        # Partial-width fallback scales linearly per column.
        got_partial = scene._voice_time_window_s(0, 4)
        self.assertAlmostEqual(got_partial, (1.0 / 60.0) * 4 / BITMAP_W, places=10)

    def test_persistence_random_resolves_to_named_preset(self):
        from c64cast.sid.voice_scope import _PERSISTENCE_RANDOM_CHOICES
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, duration_s=10.0, persistence="random"
        )
        self.assertIn(
            scene.persistence,
            _PERSISTENCE_RANDOM_CHOICES,
            f"random must resolve to one of {_PERSISTENCE_RANDOM_CHOICES}, "
            f"got {scene.persistence!r}",
        )
        # Original config string is preserved for the setup log.
        self.assertEqual(scene.persistence_config, "random")
        # Resolved preset gives a non-empty echo ramp.
        self.assertGreater(scene._echo_depth, 0)
        self.assertEqual(len(scene._echo_colors), scene._echo_depth)

    def test_persistence_invalid_raises(self):
        from c64cast.sid.waveform import WaveformScene

        with self.assertRaises(ValueError):
            WaveformScene(FakeAPI(), audio=None, file=self.sid_path, persistence="weird")

    def test_scroll_columns_scalar_broadcasts(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, duration_s=10.0, scroll_columns=4
        )
        self.assertEqual(scene.scroll_columns, [4, 4, 4])

    def test_scroll_columns_per_voice_list(self):
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, duration_s=10.0, scroll_columns=[1, 0, 8]
        )
        self.assertEqual(scene.scroll_columns, [1, 0, 8])

    def test_scroll_columns_bad_length_raises(self):
        from c64cast.sid.waveform import WaveformScene

        with self.assertRaises(ValueError):
            WaveformScene(FakeAPI(), audio=None, file=self.sid_path, scroll_columns=[1, 2])

    def test_scroll_columns_negative_raises(self):
        from c64cast.sid.waveform import WaveformScene

        with self.assertRaises(ValueError):
            WaveformScene(FakeAPI(), audio=None, file=self.sid_path, scroll_columns=-1)

    def test_time_base_invalid_raises(self):
        from c64cast.sid.waveform import WaveformScene

        with self.assertRaises(ValueError):
            WaveformScene(FakeAPI(), audio=None, file=self.sid_path, time_base="bogus")

    def test_scroll_shifts_strip_left(self):
        """With scroll_columns=8, after one frame the strip's leftmost
        (BITMAP_W - 8) columns equal the previous frame's columns 8..end —
        a literal FIFO shift."""
        from c64cast.sid.voice_scope import BITMAP_W
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(
            api,
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            scroll_columns=8,
            persistence="off",
        )
        scene.setup()
        try:
            scene._render_hires()
            assert scene._strips is not None
            assert scene._strips[0] is not None
            strip0 = scene._strips[0].copy()
            scene._render_hires()
            strip1 = scene._strips[0]
            assert strip1 is not None
            np.testing.assert_array_equal(
                strip1[:, : BITMAP_W - 8],
                strip0[:, 8:],
            )
        finally:
            scene.teardown()

    def test_scroll_continuity_threads_last_y_across_frames(self):
        """Bug regression: in scroll mode the first new column must
        connect to the previous frame's last column. Without this, every
        scroll boundary had a single-pixel self-dot, fragmenting the
        trace into N-column chunks. _last_y captures the connection
        across frames; _span_mask uses it as the prev-y for column 0."""
        from c64cast.sid.voice_scope import BITMAP_W
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(
            api,
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            scroll_columns=4,
            persistence="off",
        )
        scene.setup()
        try:
            assert scene._last_y is not None
            # First frame: _last_y starts None, then holds the last column's y.
            self.assertIsNone(scene._last_y[0])
            scene._render_hires()
            self.assertIsNotNone(scene._last_y[0], "first render must populate _last_y")
            # Second frame: the new batch connects to the prior frame's last y via
            # _last_y, so the new columns' x boundary draws a span, not a dot.
            scene._render_hires()
            assert scene._strips is not None
            strip = scene._strips[0]
            assert strip is not None
            # The column that joins old → new is BITMAP_W - 4. Columns 0 and 4 of
            # the new-cols region must both have at least one lit pixel, i.e. the
            # spans are not degenerate dots.
            new_region = strip[:, BITMAP_W - 4 :]
            self.assertGreater(new_region[:, 0].sum(), 0, "first new column must have a span")
        finally:
            scene.teardown()

    def test_persistence_echo_history_caps_at_depth(self):
        """The echo ring buffer accumulates up to echo_depth past frames
        then drops the oldest. After echo_depth+3 renders, len(history)
        should equal echo_depth exactly."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(), audio=None, file=self.sid_path, duration_s=10.0, persistence="long"
        )  # depth = 4 echoes
        scene.setup()
        try:
            assert scene._echo_history is not None
            self.assertEqual(scene._echo_depth, 4)
            self.assertEqual(scene._voice_render_modes, ["echo", "echo", "echo"])
            for _ in range(scene._echo_depth + 3):
                scene._render_hires()
            for v_idx in range(3):
                self.assertEqual(
                    len(scene._echo_history[v_idx]),
                    scene._echo_depth,
                    f"voice {v_idx} history must cap at depth",
                )
        finally:
            scene.teardown()

    def test_persistence_ignored_in_scroll_mode(self):
        """When scroll_columns > 0 on a voice, that voice takes the
        scroll path (no echo) regardless of the persistence preset —
        scroll itself supplies the trail; per-frame persistence would
        double-count and kill the trace by overdrawing."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            persistence="long",
            scroll_columns=4,
        )
        self.assertEqual(scene._voice_render_modes, ["scroll", "scroll", "scroll"])
        # echo_depth/echo_colors are still resolved from the preset (the
        # render path just doesn't use them when in scroll mode).
        self.assertEqual(scene._echo_depth, 4)

    def test_persistence_mixed_modes_per_voice(self):
        """Per-voice scroll_columns lets one voice scroll while others
        get the echo treatment, when persistence is set."""
        from c64cast.sid.waveform import WaveformScene

        scene = WaveformScene(
            FakeAPI(),
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            persistence="medium",
            scroll_columns=[2, 0, 0],
        )
        self.assertEqual(scene._voice_render_modes, ["scroll", "echo", "echo"])

    def test_cycle_style_clears_persistent_state(self):
        """SHIFT-cycle must drop echo history + scroll buffers so the
        previous subtune doesn't ghost-merge into the new one. Verified
        against both modes in a single scene by setting per-voice modes
        explicitly via scroll_columns."""
        from c64cast.sid.waveform import WaveformScene

        api = FakeAPI()
        scene = WaveformScene(
            api,
            audio=None,
            file=self.sid_path,
            duration_s=10.0,
            persistence="long",
            scroll_columns=[4, 0, 0],
        )
        scene.setup()
        try:
            assert (
                scene._strips is not None
                and scene._echo_history is not None
                and scene._last_y is not None
            )
            scroll_strip = scene._strips[0]
            assert scroll_strip is not None
            scroll_strip.fill(True)
            scene._last_y[0] = 42
            for v_idx in (1, 2):
                scene._echo_history[v_idx].append(np.ones((56, 320), dtype=bool))
            label = scene.cycle_style(api)
            self.assertIsNotNone(label, "multi-song SID must cycle")
            self.assertFalse(scroll_strip.any(), "scroll-voice strip must be cleared")
            self.assertIsNone(scene._last_y[0], "last_y must be reset to None")
            for v_idx in (1, 2):
                self.assertEqual(
                    len(scene._echo_history[v_idx]), 0, f"voice {v_idx} echo history must be empty"
                )
        finally:
            scene.teardown()


class WaveformConfigValidationTest(unittest.TestCase):
    """End-to-end validation through validate_scene_cfg — verifies that
    bad TOML values surface at config-load time rather than as runtime
    errors deep in the render loop."""

    def setUp(self):
        self.sid_path = _write_sid_to_tempfile()

    def tearDown(self):
        os.unlink(self.sid_path)

    def _validate(self, **kwargs):
        from c64cast.app.config import Config, SceneCfg
        from c64cast.app.scene_factory import validate_scene_cfg

        s = SceneCfg(type="waveform", file=self.sid_path, **kwargs)
        validate_scene_cfg(s, Config(), audio_enabled=False)

    def test_validate_accepts_defaults(self):
        self._validate()

    def test_validate_rejects_bad_time_base(self):
        with self.assertRaisesRegex(ValueError, "time_base"):
            self._validate(time_base="weird")

    def test_validate_rejects_zero_auto_cycles(self):
        with self.assertRaisesRegex(ValueError, "auto_cycles"):
            self._validate(auto_cycles=0.0)

    def test_validate_rejects_bad_persistence(self):
        with self.assertRaisesRegex(ValueError, "persistence"):
            self._validate(persistence="huge")

    def test_validate_rejects_short_scroll_list(self):
        with self.assertRaisesRegex(ValueError, "scroll_columns"):
            self._validate(scroll_columns=[1, 2])

    def test_validate_rejects_negative_scroll(self):
        with self.assertRaisesRegex(ValueError, "scroll_columns"):
            self._validate(scroll_columns=-1)


class WaveformPlayPreflightTest(unittest.TestCase):
    """WaveformScene._load_sid_file rejects tunes whose PLAY spins past the
    host emulator's cycle cap on every pass (the Hollywood Poker Pro hang)."""

    def _scene(self):
        return bare_waveform_scene(_song_arg=0, _init_truncation_reported=set())

    def _write(self, sid_bytes):
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(sid_bytes)
        self.addCleanup(os.remove, path)
        return path

    def test_rejects_spinning_play(self):
        # init=$1000 RTS; play=$1001 JMP $1001 (infinite) → caps every tick.
        sid = make_psid(init=0x1000, play=0x1001, payload=[0x60, 0x4C, 0x01, 0x10])
        path = self._write(sid)
        with self.assertRaisesRegex(ValueError, "PLAY never completes"):
            self._scene()._load_sid_file(path)

    def test_accepts_returning_play(self):
        # init=$1000 RTS; play=$1001 RTS → returns immediately, never caps.
        sid = make_psid(init=0x1000, play=0x1001, payload=[0x60, 0x60])
        path = self._write(sid)
        s = self._scene()
        s._load_sid_file(path)  # must not raise
        self.assertEqual(s._sid_file, path)
        self.assertIsNotNone(s._host_emu)


class WaveformInitTruncationTest(unittest.TestCase):
    """A tune whose INIT is truncated still plays — the scope is drawn from a
    prefix of its register state and says so, rather than being refused. The
    reporting sits where a tune is committed to, not in _build_host_emu: the
    pool walk calls that once per candidate under one shared budget, so
    warning there announced tunes the walk then discarded."""

    # init=$1000 JMP $1000 (spins); play=$1003 RTS, so the pre-flight accepts
    # the tune. The INIT deadline is zeroed so the spin caps at the first
    # wall-clock check rather than at its 2 M-step bound.
    _SPINNING_INIT = [0x4C, 0x00, 0x10, 0x60]

    def _write(self, sid_bytes):
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(sid_bytes)
        self.addCleanup(os.remove, path)
        return path

    def test_a_truncated_init_warns_and_still_loads(self):
        path = self._write(make_psid(init=0x1000, play=0x1003, payload=self._SPINNING_INIT))
        s = bare_waveform_scene(_song_arg=0, _init_truncation_reported=set())
        with (
            patch("c64cast.sid.sid_host_emu._INIT_DEADLINE_S", 0.0),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            s._load_sid_file(path)
        self.assertEqual(s._sid_file, path, "a truncated INIT is not a refusal")
        joined = "\n".join(logs.output)
        self.assertIn("INIT did not run to completion", joined)
        self.assertIn("the scope may not match what the SID plays", joined)

    def test_the_same_subtune_is_reported_once(self):
        # _build_host_emu is also the SHIFT-cue construction site, so without the
        # dedupe a long scene re-warns on every press.
        path = self._write(make_psid(init=0x1000, play=0x1003, payload=self._SPINNING_INIT))
        s = bare_waveform_scene(_song_arg=0, _init_truncation_reported=set())
        with (
            patch("c64cast.sid.sid_host_emu._INIT_DEADLINE_S", 0.0),
            self.assertLogs("c64cast.sid.waveform", level="WARNING") as logs,
        ):
            s._load_sid_file(path)
            s._load_sid_file(path)
        truncation = [line for line in logs.output if "INIT did not run to completion" in line]
        self.assertEqual(len(truncation), 1, "one line per (file, subtune), not per emulator")

    def test_a_refused_candidate_is_not_announced(self):
        # A spinning INIT *and* a spinning PLAY: the pre-flight refuses the tune,
        # so nothing should mention a scope that will never be drawn — which is
        # what warning from _build_host_emu did for every discarded candidate.
        payload = [0x4C, 0x00, 0x10, 0x4C, 0x03, 0x10]
        path = self._write(make_psid(init=0x1000, play=0x1003, payload=payload))
        s = bare_waveform_scene(_song_arg=0, _init_truncation_reported=set())
        with patch("c64cast.sid.sid_host_emu._INIT_DEADLINE_S", 0.0):
            with self.assertNoLogs("c64cast.sid.waveform", level="WARNING"):
                with self.assertRaisesRegex(ValueError, "PLAY never completes"):
                    s._load_sid_file(path)


class ScopeGainTest(unittest.TestCase):
    """The `scene.gain` live-param (the sx/ix WLED slider on scope scenes):
    VoiceScopeRenderer._compute_ys scales trace amplitude by self.gain."""

    class _FixedEmu:
        """Minimal SIDEmulator stand-in: voice_samples returns a fixed trace."""

        def __init__(self, samples):
            self._samples = np.asarray(samples, dtype=np.float32)

        def voice_samples(self, v_idx, n_new, time_window_s):
            return self._samples

    def _renderer(self, samples, gain):
        import threading

        from c64cast.sid.voice_scope import VoiceScopeRenderer

        class _R(VoiceScopeRenderer):
            def __init__(self):
                self.emulator = ScopeGainTest._FixedEmu(samples)
                self._reg_lock = threading.Lock()
                self.gain = gain
                self.time_base = "wallclock"
                self._frame_time_s = 1.0 / 30.0

            def _voice_time_window_s(self, v_idx, n_cols, *, emulator=None):
                return 0.02

        return _R()

    def test_gain_default_is_one(self):
        # The renderer contract declares gain; _init_scope_knobs stamps 1.0.
        from c64cast.sid.voice_scope import VoiceScopeRenderer

        self.assertEqual(VoiceScopeRenderer.LIVE_PARAMS, {"gain": (0.25, 3.0)})

    def test_gain_scales_trace_amplitude(self):
        # A trace at half-deflection: doubling gain roughly doubles the pixel
        # deflection away from the strip midline (stays inside the strip, so no
        # clip). top=0, bot=40 → mid=20, half_h=19.
        top, bot = 0, 40
        mid = (top + bot) // 2
        samples = np.array([0.25, -0.25], dtype=np.float32)
        ys1 = self._renderer(samples, 1.0)._compute_ys(0, top, bot, 2)
        ys2 = self._renderer(samples, 2.0)._compute_ys(0, top, bot, 2)
        d1 = abs(int(ys1[0]) - mid)
        d2 = abs(int(ys2[0]) - mid)
        self.assertGreater(d2, d1)
        self.assertAlmostEqual(d2, 2 * d1, delta=1)  # ~doubled (integer rounding)

    def test_gain_extremes_stay_in_strip_and_dont_raise(self):
        # Overdriving with a full-scale trace + max gain must clip cleanly into
        # [top, bot-1] rather than escaping the strip or raising.
        top, bot = 0, 40
        samples = np.array([1.0, -1.0, 0.9, -0.9], dtype=np.float32)
        for gain in (0.25, 3.0, 10.0):
            ys = self._renderer(samples, gain)._compute_ys(0, top, bot, 4)
            self.assertTrue(np.all(ys >= top))
            self.assertTrue(np.all(ys <= bot - 1))


class WledLabelTest(unittest.TestCase):
    """WaveformScene.wled_label: a stable, randomization-aware label for the WLED
    effect list + preset names (a multi-entry SID pool re-picks each setup, so
    self.name is a moving target)."""

    def _scene(self, candidates, name):
        return bare_waveform_scene(_candidates=candidates, name=name)

    def test_random_pool_uses_stable_pool_label(self):
        s = self._scene(["a.sid", "b.sid"], "SID: Commando #1")
        self.assertEqual(s.wled_label, "SID: random pool")

    def test_single_tune_keeps_its_title(self):
        s = self._scene(["a.sid"], "SID: Commando #1")
        self.assertEqual(s.wled_label, "SID: Commando #1")


if __name__ == "__main__":
    unittest.main()
