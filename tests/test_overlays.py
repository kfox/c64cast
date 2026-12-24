"""Unit tests for overlays — no real U64, no real audio, no network."""

# pyright: reportAttributeAccessIssue=false
from __future__ import annotations

import base64
import contextlib
import gc
import hashlib
import http.server
import importlib.util
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from typing import cast
from unittest.mock import MagicMock, patch

import numpy as np
from _fakes import FakeAPI, quiet_logging

from c64cast.hw.backend import C64Backend
from c64cast.scenes.overlays import (
    Overlay,
    ascii_to_screen,
    build_overlay,
    known_overlays,
    validate_for_scene,
)
from c64cast.scenes.overlays._spectrum import SOURCELESS_FRAMES_BEFORE_WARNING
from c64cast.scenes.scenes import Scene


class _RequiresAudioOverlay(Overlay):
    """Stub for the REQUIRES_AUDIO build gate. No shipped overlay sets that
    flag today (the spectrum overlays only WANT audio), but the gate is a
    framework facility overlays can still opt into, so it stays covered."""

    name = "_needs_audio"
    REQUIRES_AUDIO = True

    def __init__(self, audio=None):
        self.audio = audio


@contextmanager
def _registered(name: str, cls: type[Overlay]):
    """Temporarily put `cls` in the overlay registry under `name`."""
    from c64cast.scenes import overlays as overlays_mod

    overlays_mod._load_all()
    with patch.dict(overlays_mod._REGISTRY, {name: cls}):
        yield


def _fake_api() -> C64Backend:
    """A FakeAPI typed as the C64Backend the overlay methods expect. The
    fake is a structural stand-in (not a nominal subclass), so cast at the
    boundary — these tests only drive setup/compose/teardown, not the
    FakeAPI-specific snapshot attributes."""
    return cast(C64Backend, FakeAPI())


def _make_buffers():
    """Fresh buffers dict matching what CharDisplayMode.compose() returns —
    including the CharTextSurface text overlays now paint through (its writes
    pass through to the same screen/color arrays, so the assertions below
    still inspect buffers["screen"]/["color"] directly)."""
    from c64cast.scenes.overlays import SC_SPACE
    from c64cast.scenes.text_surface import CharTextSurface

    screen = np.full(40 * 25, SC_SPACE, dtype=np.uint8)
    color = np.zeros(40 * 25, dtype=np.uint8)
    return {"screen": screen, "color": color, "text": CharTextSurface(screen, color)}


class FakeAudio:
    """Hands back a pre-canned numpy array on get_recent_samples."""

    def __init__(self, samples: np.ndarray, sample_rate: int = 8000):
        self.samples = samples.astype(np.float32)
        self.sample_rate = sample_rate

    def get_recent_samples(self, n: int) -> np.ndarray:
        if n <= self.samples.size:
            return self.samples[-n:].copy()
        out = np.zeros(n, dtype=np.float32)
        out[-self.samples.size :] = self.samples
        return out


class FakeScene:
    """Minimal stand-in for the `scene` handed to compose(). `features()` is
    what the spectrum overlays read for band energies — None means "this scene
    has no music source", which is what every non-reactive scene returns."""

    name = "fake"
    audio = object()

    def __init__(self, features=None):
        self._features = features

    def features(self):
        return self._features


def _scene(features=None) -> Scene:
    """A FakeScene typed as the Scene compose()/bands_now() expect — a
    structural stand-in, same boundary cast as _fake_api()."""
    return cast(Scene, FakeScene(features))


def _sid_features(freqs, gates, level=0.8):
    """A SID-shaped MusicModulation: voices and level, but no `bands` (the SID
    feature producers read envelopes, not a spectrum)."""
    from c64cast.scenes.modulation import MusicModulation

    return MusicModulation(
        level=level,
        onset=0.0,
        beat_phase=0.0,
        bpm=0.0,
        voice_freqs=freqs,
        voice_gates=gates,
    )


class FakePetsciiMode:
    is_bitmapped = False
    is_petscii_compatible = True
    name = "petscii"


class FakeMcmMode:
    """Char mode that is NOT petscii — PETSCII overlays must refuse it
    because MCM reinterprets color-RAM bit 3 + character pixel pairs."""

    is_bitmapped = False
    is_petscii_compatible = False
    name = "mcm"


class FakeBitmapMode:
    """A real bitmap mode (hires/mhires): not PETSCII-compatible, but text
    overlays fold their glyphs into the bitmap, so is_bitmap_text_compatible."""

    is_bitmapped = True
    is_petscii_compatible = False
    is_bitmap_text_compatible = True
    name = "fake_bitmap"


class RegistryTest(unittest.TestCase):
    def test_known_overlays(self):
        names = known_overlays()
        for expected in ("scrolling_text", "spectrum_petscii", "clock", "weather"):
            self.assertIn(expected, names)

    def test_build_clock_overlay(self):
        ov = build_overlay({"type": "clock", "corner": "top-right"}, audio=None)
        self.assertEqual(ov.name, "clock")

    def test_build_unknown_type_raises(self):
        with self.assertRaises(ValueError) as cm:
            build_overlay({"type": "nope"}, audio=None)
        self.assertIn("nope", str(cm.exception))

    def test_requires_audio_overlay_without_audio_raises(self):
        with _registered("_needs_audio", _RequiresAudioOverlay):
            with self.assertRaises(ValueError) as cm:
                build_overlay({"type": "_needs_audio"}, audio=None)
        self.assertIn("audio", str(cm.exception).lower())

    def test_wants_audio_overlay_builds_without_audio(self):
        # The spectrum overlays read the scene's music features first, so they
        # build (and paint) on a scene with no AudioStreamer at all.
        ov = build_overlay({"type": "spectrum_petscii"}, audio=None)
        self.assertIsNone(ov.audio)

    def test_wants_audio_overlay_receives_the_streamer(self):
        audio = FakeAudio(np.zeros(2048, dtype=np.float32))
        ov = build_overlay({"type": "spectrum_petscii"}, audio=audio)
        self.assertIs(ov.audio, audio)

    def test_an_audio_key_in_the_config_is_refused_where_the_streamer_is_injected(self):
        # Kept by the injection, a TOML `audio = "x"` replaced the streamer and
        # the overlay failed on its first frame instead of at load.
        audio = FakeAudio(np.zeros(2048, dtype=np.float32))
        with self.assertRaises(ValueError) as cm:
            build_overlay({"type": "spectrum_petscii", "audio": "x"}, audio=audio)
        self.assertIn("'audio'", str(cm.exception))

    def test_validate_for_scene_accepts_bitmap_text_overlay(self):
        # Text overlays (clock/marquee/…) fold glyphs into the bitmap, so they
        # attach to a bitmap-text-compatible mode (hires/mhires).
        ov = build_overlay({"type": "clock"}, audio=None)
        validate_for_scene(ov, FakeBitmapMode())  # no raise

    def test_validate_for_scene_rejects_bitmap_for_non_text_overlay(self):
        # A REQUIRES_PETSCII overlay that does NOT fold glyphs (e.g. the
        # spectrum bar renderer) stays petscii/blank-only.
        class _ArtOverlay(Overlay):
            name = "art"
            REQUIRES_PETSCII = True
            SUPPORTS_BITMAP_TEXT = False

        with self.assertRaises(ValueError):
            validate_for_scene(_ArtOverlay(), FakeBitmapMode())

    def test_validate_for_scene_rejects_mcm_for_petscii_overlay(self):
        # MCM is neither PETSCII- nor bitmap-text-compatible (color-RAM bit 3
        # toggles multicolor + pixel pairs render at 4x8), so even a folding
        # text overlay can't render there.
        ov = build_overlay({"type": "clock"}, audio=None)
        with self.assertRaises(ValueError) as cm:
            validate_for_scene(ov, FakeMcmMode())
        self.assertIn("petscii", str(cm.exception))

    def test_validate_for_scene_accepts_petscii(self):
        ov = build_overlay({"type": "clock"}, audio=None)
        validate_for_scene(ov, FakePetsciiMode())  # no raise


class ScreenCodeTest(unittest.TestCase):
    def test_uppercase_letters_map_to_low_screen_codes(self):
        # 'A' = ASCII 0x41 → screen code 0x01; 'Z' = 0x5A → 0x1A
        self.assertEqual(ascii_to_screen("AZ"), bytes([0x01, 0x1A]))

    def test_digits_pass_through(self):
        self.assertEqual(ascii_to_screen("0123"), bytes([0x30, 0x31, 0x32, 0x33]))

    def test_space(self):
        self.assertEqual(ascii_to_screen(" "), bytes([0x20]))

    def test_typographic_punctuation_draws_as_its_ascii_lookalike(self):
        self.assertEqual(ascii_to_screen("It’s"), ascii_to_screen("It's"))
        self.assertEqual(ascii_to_screen("“A” – B—C"), ascii_to_screen('"A" - B-C'))
        self.assertEqual(ascii_to_screen("WAIT…"), ascii_to_screen("WAIT."))

    def test_accented_letter_draws_as_its_base_letter(self):
        self.assertEqual(ascii_to_screen("Café Jürgen"), ascii_to_screen("CAFE JURGEN"))

    def test_whitespace_controls_draw_as_spaces(self):
        self.assertEqual(ascii_to_screen("A\tB\nC\rD"), ascii_to_screen("A B C D"))

    def test_unrepresentable_characters_draw_as_one_placeholder(self):
        placeholder = ascii_to_screen("?")
        for ch in ("ß", "€", "日", "\U0001f600", "\x07", "°", "©"):
            with self.subTest(ch=ch):
                self.assertEqual(ascii_to_screen(ch), placeholder)

    def test_output_has_one_screen_code_per_input_character(self):
        text = "Straße ’ \U0001f600"
        self.assertEqual(len(ascii_to_screen(text)), len(text))


class ScrollingTextTest(unittest.TestCase):
    def test_renders_screen_row_after_setup(self):
        from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay

        ov = ScrollingTextOverlay(
            messages=[
                {
                    "text": "HI",
                    "color": "yellow",
                    "pre_delay_s": 0.0,
                    "pause_time_s": 0.0,
                    "style": "static",
                }
            ],
            row=10,
            speed_cells_per_s=4.0,
        )
        ov.setup(api=_fake_api(), scene=MagicMock())
        buffers = _make_buffers()
        ov.compose(buffers, scene=MagicMock(), t=ov.start_time + 0.1)
        base = 10 * 40
        row = bytes(buffers["screen"][base : base + 40])
        # "HI" should appear somewhere in the row (centered for static).
        self.assertIn(bytes([0x08, 0x09]), row)  # 'H'(=0x08), 'I'(=0x09)
        self.assertEqual(len(buffers["color"][base : base + 40]), 40)

    def test_empty_messages_raises(self):
        from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay

        with self.assertRaises(ValueError):
            ScrollingTextOverlay(messages=[])

    def test_plain_string_message_is_text_in_the_default_color(self):
        from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay

        ov = ScrollingTextOverlay(messages=["HI"])
        self.assertEqual([(m.text, m.color) for m in ov.messages], [("HI", "white")])

    def test_next_lap_starts_once_the_message_leaves_a_20_column_grid(self):
        from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay

        class _TwentyColumns:
            cols, rows = 20, 25

            def paint_run(self, row, col, codes, fg, bg):
                self.codes = bytes(codes)

        ov = ScrollingTextOverlay(
            messages=[{"text": "AB", "pre_delay_s": 0.0}], row=0, speed_cells_per_s=10.0
        )
        ov.start_time = 100.0
        surface = _TwentyColumns()
        # "AB" leaves the 20-column row after (2 + 20) / 10 s; 0.15 s into the
        # second lap the first glyph has entered at the right edge.
        ov.compose({"text": surface}, scene=MagicMock(), t=100.0 + 2.2 + 0.15)
        self.assertEqual(surface.codes[19], ascii_to_screen("A")[0])

    def test_bad_row_raises(self):
        from c64cast.scenes.overlays.scrolling_text import ScrollingTextOverlay

        with self.assertRaises(ValueError):
            ScrollingTextOverlay(messages=[{"text": "x"}], row=99)


class SpectrumPetsciiTest(unittest.TestCase):
    def test_zero_samples_produce_no_bars(self):
        from c64cast.scenes.overlays import SC_SPACE
        from c64cast.scenes.overlays.spectrum_petscii import PetsciiSpectrumOverlay

        audio = FakeAudio(np.zeros(2048, dtype=np.float32))
        ov = PetsciiSpectrumOverlay(audio=audio, placement="bottom", height_rows=8)
        buffers = _make_buffers()
        ov.compose(buffers, scene=_scene(), t=0.0)
        # Silence → strip rows should be all-space (no bars).
        top = ov._strip_rows.start * 40
        bot = ov._strip_rows.stop * 40
        self.assertTrue(
            (buffers["screen"][top:bot] == SC_SPACE).all(), "silence shouldn't light any cells"
        )

    def test_loud_tone_lights_bars(self):
        from c64cast.scenes.overlays import SC_FULL
        from c64cast.scenes.overlays.spectrum_petscii import PetsciiSpectrumOverlay

        # 1 kHz tone (well within band range at 8 kHz sample rate).
        sr = 8000
        t = np.arange(2048) / sr
        tone = 0.8 * np.sin(2 * np.pi * 1000 * t).astype(np.float32)
        audio = FakeAudio(tone, sample_rate=sr)
        ov = PetsciiSpectrumOverlay(audio=audio, placement="bottom", height_rows=12, gain=2.0)
        buffers = _make_buffers()
        ov.compose(buffers, scene=_scene(), t=0.0)
        self.assertTrue(
            (buffers["screen"] == SC_FULL).any(), "a loud tone should light at least one bar"
        )

    def test_scene_features_drive_bars_without_any_streamer(self):
        # A scene reporting `bands` paints bars with no AudioStreamer in sight
        # (a SID/waveform scene has none).
        from c64cast.scenes.modulation import MusicModulation
        from c64cast.scenes.overlays import SC_FULL, SC_SPACE
        from c64cast.scenes.overlays.spectrum_petscii import COLS_PER_BAND, PetsciiSpectrumOverlay

        # 8 bands: only the last one has energy.
        feat = MusicModulation(
            level=1.0,
            onset=0.0,
            beat_phase=0.0,
            bpm=0.0,
            voice_freqs=(0.0, 0.0, 0.0),
            voice_gates=(False, False, False),
            bands=(0.0,) * 7 + (1.0,),
        )
        ov = PetsciiSpectrumOverlay(audio=None, placement="bottom", height_rows=10)
        buffers = _make_buffers()
        ov.compose(buffers, scene=_scene(feat), t=0.0)
        # Band 7 occupies the rightmost COLS_PER_BAND columns, full height.
        row = 24 * 40
        self.assertTrue(
            (buffers["screen"][row + 40 - COLS_PER_BAND : row + 40] == SC_FULL).all(),
            "the loud top band should be a full-height bar",
        )
        # Band 0 (leftmost) is silent — untouched, so the frame shows through.
        self.assertTrue((buffers["screen"][row : row + COLS_PER_BAND] == SC_SPACE).all())

    def test_sid_voices_synthesize_bars(self):
        # SID features carry no `bands` at all — the voice-synthesis tier turns
        # gated oscillator frequencies into bars so a tune isn't blank.
        from c64cast.scenes.overlays import SC_FULL
        from c64cast.scenes.overlays.spectrum_petscii import PetsciiSpectrumOverlay

        feat = _sid_features(freqs=(80.0, 1200.0, 0.0), gates=(True, True, False))
        ov = PetsciiSpectrumOverlay(audio=None, placement="bottom", height_rows=10)
        buffers = _make_buffers()
        ov.compose(buffers, scene=_scene(feat), t=0.0)
        self.assertTrue((buffers["screen"] == SC_FULL).any(), "gated SID voices should light bars")

    def test_no_source_paints_nothing(self):
        from c64cast.scenes.overlays import SC_SPACE
        from c64cast.scenes.overlays.spectrum_petscii import PetsciiSpectrumOverlay

        ov = PetsciiSpectrumOverlay(audio=None, placement="bottom", height_rows=10)
        buffers = _make_buffers()
        with self.assertLogs("c64cast.scenes.overlays._spectrum", level="WARNING"):
            for _ in range(SOURCELESS_FRAMES_BEFORE_WARNING):
                ov.compose(buffers, scene=_scene(), t=0.0)
        self.assertTrue((buffers["screen"] == SC_SPACE).all())


class SpectrumBandsSourceTest(unittest.TestCase):
    """Precedence of the shared `bands_now` tiers."""

    def _overlay(self, audio=None):
        from c64cast.scenes.overlays.spectrum_petscii import PetsciiSpectrumOverlay

        return PetsciiSpectrumOverlay(audio=audio)

    def test_features_bands_win_over_streamer(self):
        from c64cast.scenes.modulation import MusicModulation

        loud = 0.8 * np.sin(2 * np.pi * 1000 * np.arange(2048) / 8000).astype(np.float32)
        audio = FakeAudio(loud)
        feat = MusicModulation(
            level=0.0,
            onset=0.0,
            beat_phase=0.0,
            bpm=0.0,
            voice_freqs=(0.0, 0.0, 0.0),
            voice_gates=(False, False, False),
            bands=(0.0,) * 8,
        )
        ov = self._overlay(audio=audio)
        # The streamer holds a loud tone; features report silence and must win
        # (no second FFT of a signal the analyzer already described).
        self.assertTrue((ov.bands_now(_scene(feat)) == 0).all())

    def test_falls_back_to_fft_when_scene_has_no_features(self):
        loud = 0.8 * np.sin(2 * np.pi * 1000 * np.arange(2048) / 8000).astype(np.float32)
        ov = self._overlay(audio=FakeAudio(loud))
        self.assertTrue((ov.bands_now(_scene()) > 0).any())

    def test_zeros_with_neither(self):
        ov = self._overlay(audio=None)
        with self.assertLogs("c64cast.scenes.overlays._spectrum", level="WARNING"):
            for _ in range(SOURCELESS_FRAMES_BEFORE_WARNING):
                bands = ov.bands_now(_scene())
        self.assertEqual(bands.shape, (8,))
        self.assertTrue((bands == 0).all())

    def test_rebin_resamples_to_overlay_band_count(self):
        from c64cast.scenes.overlays._spectrum import rebin

        # Ends stay pinned; the count changes.
        out = rebin((0.0, 1.0), 5)
        self.assertEqual(out.shape, (5,))
        self.assertAlmostEqual(float(out[0]), 0.0)
        self.assertAlmostEqual(float(out[-1]), 1.0)
        self.assertTrue(np.all(np.diff(out) > 0))
        same = rebin((0.1, 0.2, 0.3), 3)
        np.testing.assert_allclose(same, [0.1, 0.2, 0.3], rtol=1e-6)

    def test_voice_bands_place_frequencies_low_to_high(self):
        from c64cast.scenes.overlays._spectrum import voice_bands

        low = voice_bands(_sid_features((60.0, 0.0, 0.0), (True, False, False)), 8)
        high = voice_bands(_sid_features((6000.0, 0.0, 0.0), (True, False, False)), 8)
        self.assertLess(int(np.argmax(low)), int(np.argmax(high)))

    def test_voice_bands_ignore_ungated_voices(self):
        from c64cast.scenes.overlays._spectrum import voice_bands

        out = voice_bands(_sid_features((440.0, 440.0, 440.0), (False, False, False)), 8)
        self.assertTrue((out == 0).all())

    def test_voice_bands_silent_at_zero_level(self):
        from c64cast.scenes.overlays._spectrum import voice_bands

        out = voice_bands(_sid_features((440.0, 0.0, 0.0), (True, False, False), level=0.0), 8)
        self.assertTrue((out == 0).all())


class ClockTest(unittest.TestCase):
    def test_renders_time_string_to_top_right(self):
        from c64cast.scenes.overlays.clock import ClockOverlay

        ov = ClockOverlay(corner="top-right", format="%H:%M", fg_color="white", bg_color="black")
        buffers = _make_buffers()
        with patch("c64cast.scenes.overlays.clock.datetime") as dt_mock:
            dt_mock.now.return_value.strftime.return_value = "12:34"
            ov.compose(buffers, scene=MagicMock(), t=0.0)
        # Top-right of 40-col screen for a 5-char string → cols 35..39, row 0.
        # "12:34" → 0x31 0x32 0x3A 0x33 0x34 (digits + ':' pass through)
        self.assertEqual(bytes(buffers["screen"][35:40]), bytes([0x31, 0x32, 0x3A, 0x33, 0x34]))

    def test_seconds_never_skip_at_a_frame_rate_that_does_not_divide_a_second(self):
        from datetime import datetime

        from c64cast.scenes.overlays.clock import ClockOverlay

        frame_t = [1_000_000.01]

        class _FrameClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(frame_t[0], tz)

        ov = ClockOverlay(format="%S")
        shown = []
        with patch("c64cast.scenes.overlays.clock.datetime", _FrameClock):
            for frame in range(4000):
                frame_t[0] = 1_000_000.01 + frame * 0.03
                ov.compose(_make_buffers(), scene=MagicMock(), t=frame_t[0])
                if not shown or shown[-1] != ov._last_strings[0]:
                    shown.append(ov._last_strings[0])
        steps = {(int(b) - int(a)) % 60 for a, b in zip(shown, shown[1:], strict=False)}
        self.assertEqual(steps, {1}, f"the displayed second jumped: {shown}")

    def test_zero_refresh_recomputes_every_frame(self):
        from c64cast.scenes.overlays.clock import ClockOverlay

        ov = ClockOverlay(format="%S", refresh_s=0)
        with patch("c64cast.scenes.overlays.clock.datetime") as dt_mock:
            dt_mock.now.return_value.strftime.side_effect = ["01", "02"]
            ov.compose(_make_buffers(), scene=MagicMock(), t=10.0)
            ov.compose(_make_buffers(), scene=MagicMock(), t=10.03)
        self.assertEqual(ov._last_strings, ["02"])


class WeatherTest(unittest.TestCase):
    def test_uses_cache_when_fetch_fails(self):
        from c64cast.scenes.overlays.weather import WeatherOverlay

        with patch(
            "c64cast.scenes.overlays.weather._fetch_open_meteo", side_effect=Exception("boom")
        ):
            ov = WeatherOverlay(provider="open-meteo", lat=0.0, lon=0.0, refresh_minutes=10)
            api = _fake_api()
            # The unexpected-exception path calls log.exception; capture it so the
            # traceback stays off stderr, and verify it fired. Teardown is inside
            # assertLogs so the bg-thread join guarantees the fetch logged first.
            with self.assertLogs("c64cast.scenes.overlays.weather", level="ERROR") as cap:
                ov.setup(api, scene=MagicMock())
                buffers = _make_buffers()
                ov.compose(buffers, scene=MagicMock(), t=0.0)
                ov.teardown(api, scene=MagicMock())
        self.assertTrue(
            any("unexpected fetch error" in line for line in cap.output),
            f"expected unexpected-fetch-error log, got: {cap.output!r}",
        )

    def test_renders_cached_value(self):
        from c64cast.scenes.overlays.weather import WeatherOverlay

        with patch("c64cast.scenes.overlays.weather._fetch_open_meteo", return_value="72F CLEAR"):
            ov = WeatherOverlay(provider="open-meteo", lat=0.0, lon=0.0, refresh_minutes=10)
            api = _fake_api()
            ov.setup(api, scene=MagicMock())
            # Wait for the first poll to populate the cache.
            deadline = time.time() + 1.0
            while ov._cached == "--" and time.time() < deadline:
                time.sleep(0.01)
            buffers = _make_buffers()
            ov.compose(buffers, scene=MagicMock(), t=0.0)
            ov.teardown(api, scene=MagicMock())
        self.assertEqual(ov._cached, "72F CLEAR")
        self.assertTrue((buffers["color"] != 0).any())

    def test_bad_provider_raises(self):
        from c64cast.scenes.overlays.weather import WeatherOverlay

        with self.assertRaises(ValueError):
            WeatherOverlay(provider="nope")

    def test_open_meteo_requires_lat_lon(self):
        from c64cast.scenes.overlays.weather import WeatherOverlay

        with self.assertRaises(ValueError):
            WeatherOverlay(provider="open-meteo")


class CallsignTest(unittest.TestCase):
    def test_renders_text(self):
        from c64cast.scenes.overlays.callsign import CallsignOverlay

        ov = CallsignOverlay(text="W5ABC", corner="bottom-left")
        buffers = _make_buffers()
        ov.compose(buffers, scene=MagicMock(), t=0.0)
        # bottom-left of 40-col, 1-row → screen row 24, col 0..4.
        base = 24 * 40
        # W=0x17, 5=0x35, A=0x01, B=0x02, C=0x03
        self.assertEqual(
            bytes(buffers["screen"][base : base + 5]), bytes([0x17, 0x35, 0x01, 0x02, 0x03])
        )

    def test_empty_text_raises(self):
        from c64cast.scenes.overlays.callsign import CallsignOverlay

        with self.assertRaises(ValueError):
            CallsignOverlay(text="")


class CountdownTest(unittest.TestCase):
    def test_remaining_string_includes_seconds(self):
        from datetime import datetime, timedelta

        from c64cast.scenes.overlays.countdown import CountdownOverlay

        future = (datetime.now() + timedelta(seconds=125)).isoformat()
        ov = CountdownOverlay(target=future, corner="bottom-left")
        strings = ov.compute_strings(t=0.0)
        # ~125 sec → "00:02:05" (give or take a second)
        assert strings is not None
        self.assertEqual(len(strings), 1)
        self.assertRegex(strings[0], r"^\d{2}:\d{2}:\d{2}$")

    def test_done_after_target(self):
        from datetime import datetime, timedelta

        from c64cast.scenes.overlays.countdown import CountdownOverlay

        past = (datetime.now() - timedelta(seconds=60)).isoformat()
        ov = CountdownOverlay(target=past, done_text="DONE")
        self.assertEqual(ov.compute_strings(t=0.0), ["DONE"])

    def test_bad_format_falls_back(self):
        from datetime import datetime, timedelta

        from c64cast.scenes.overlays.countdown import CountdownOverlay

        future = (datetime.now() + timedelta(hours=1)).isoformat()
        ov = CountdownOverlay(target=future, format="{nope}")
        # Should not crash; fallback format applies. The bad-format warning
        # fires inside compute_strings on first call — capture + verify.
        with self.assertLogs("c64cast.scenes.overlays.countdown", level="WARNING") as cap:
            result = ov.compute_strings(t=0.0)
        self.assertTrue(
            any("bad format" in line for line in cap.output),
            f"expected bad-format warning, got: {cap.output!r}",
        )
        self.assertIsNotNone(result)


@unittest.skipUnless(hasattr(time, "tzset"), "time.tzset is Unix-only")
class CountdownWallClockTest(unittest.TestCase):
    """`now` is pinned to one instant; `TZ` picks the local zone."""

    NOW_UTC = "2026-10-31T16:00:00+00:00"

    def setUp(self):
        import os
        import time as time_mod
        from datetime import datetime

        old_tz = os.environ.get("TZ")

        def restore():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time_mod.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = "America/New_York"
        time_mod.tzset()

        instant = datetime.fromisoformat(self.NOW_UTC)

        class _Pinned(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)

        patcher = patch("c64cast.scenes.overlays.countdown.datetime", _Pinned)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _shown(self, target):
        from c64cast.scenes.overlays.countdown import CountdownOverlay

        return CountdownOverlay(target=target).compute_strings(t=0.0)

    def test_counts_the_hour_daylight_saving_gives_back(self):
        # 12:00 EDT Oct 31 to 12:00 EST Nov 1 is 25 elapsed hours.
        self.assertEqual(self._shown("2026-11-01T12:00:00"), ["1D 01:00:00"])

    def test_target_with_a_utc_offset_counts_down(self):
        self.assertEqual(self._shown("2026-10-31T17:30:00+00:00"), ["01:30:00"])

    def test_target_with_a_z_suffix_counts_down(self):
        self.assertEqual(self._shown("2026-10-31T16:00:05Z"), ["00:00:05"])


class NetworkTest(unittest.TestCase):
    def test_bad_items_raises(self):
        from c64cast.scenes.overlays.network import NetworkOverlay

        with self.assertRaises(ValueError):
            NetworkOverlay(items=["ip", "garbage"])

    def test_compute_strings_returns_cached(self):
        from c64cast.scenes.overlays.network import NetworkOverlay

        ov = NetworkOverlay(items=["ip"])
        # Without setup() the poll thread doesn't run; cached defaults apply.
        result = ov.compute_strings(t=0.0)
        self.assertEqual(result, ["..."])


class MarqueeTest(unittest.TestCase):
    def test_scrolls_text_across_row(self):
        from c64cast.scenes.overlays.marquee import MarqueeOverlay

        ov = MarqueeOverlay(text="ABC", row=5, speed_cells_per_s=10.0)
        ov.setup(api=_fake_api(), scene=MagicMock())
        # First compose at t=start_time → offset 0 should show "ABC"
        # followed by the separator at row 5.
        buffers = _make_buffers()
        ov.compose(buffers, scene=MagicMock(), t=ov.start_time)
        base = 5 * 40
        row = bytes(buffers["screen"][base : base + 40])
        # 'A'=0x01, 'B'=0x02, 'C'=0x03 should appear at the start.
        self.assertEqual(row[:3], bytes([0x01, 0x02, 0x03]))

    def test_text_shorter_than_the_row_repeats_across_it(self):
        from c64cast.scenes.overlays.marquee import MarqueeOverlay

        ov = MarqueeOverlay(text="AB", row=0, speed_cells_per_s=1.0)
        ov.start_time = 100.0
        buffers = _make_buffers()
        ov.compose(buffers, scene=MagicMock(), t=103.0)
        loop = ascii_to_screen("AB" + ov.SEPARATOR)
        expected = bytes(loop[(3 + col) % len(loop)] for col in range(40))
        self.assertEqual(bytes(buffers["screen"][0:40]), expected)

    def test_empty_text_raises(self):
        from c64cast.scenes.overlays.marquee import MarqueeOverlay

        with self.assertRaises(ValueError):
            MarqueeOverlay(text="")


class RssTitleExtractionTest(unittest.TestCase):
    def test_extracts_rss20_titles(self):
        from c64cast.scenes.overlays.rss import _extract_titles

        xml = b"""<?xml version="1.0"?><rss><channel>
        <item><title>First</title></item>
        <item><title>Second</title></item>
        <item><title>Third</title></item>
        </channel></rss>"""
        self.assertEqual(_extract_titles(xml, 2), ["First", "Second"])
        self.assertEqual(_extract_titles(xml, 10), ["First", "Second", "Third"])

    def test_extracts_atom_titles(self):
        from c64cast.scenes.overlays.rss import _extract_titles

        xml = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
        <entry><title>Atom-1</title></entry>
        <entry><title>Atom-2</title></entry>
        </feed>"""
        self.assertEqual(_extract_titles(xml, 5), ["Atom-1", "Atom-2"])


class _RemotePeer(http.server.BaseHTTPRequestHandler):
    """A feed or weather service on loopback; `server.routes` maps a path's
    first segment to the function that answers it."""

    def do_GET(self):
        with contextlib.suppress(ConnectionError):
            self.server.routes["/" + self.path.split("?")[0].split("/")[1]](self)  # type: ignore[attr-defined]

    def log_message(self, format, *args):
        pass


def _send_head(handler, content_type: str, length: int) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(length))
    handler.end_headers()


class _RemotePeerTest(unittest.TestCase):
    def setUp(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RemotePeer)
        server.daemon_threads = False
        server.routes = {}  # type: ignore[attr-defined]
        self.peer_stop = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.peer_stop.set)
        self.server = server
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def route(self, path, answer):
        self.server.routes[path] = answer  # type: ignore[attr-defined]
        return self.base + path

    def drip(self, handler):
        """Headers, then one byte per tick until the test ends: every socket
        read succeeds well inside any per-read timeout."""
        _send_head(handler, "application/rss+xml", 1 << 30)
        while not self.peer_stop.wait(0.05):
            handler.wfile.write(b" ")
            handler.wfile.flush()

    def finishes_within(self, target, seconds):
        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.peer_stop.set)
        worker.join(seconds)
        return not worker.is_alive()


class _DripPeerTest(unittest.TestCase):
    """A raw TCP peer that sends a fixed prefix, then one byte per tick, and
    never reads the request: every socket read succeeds inside any per-read
    timeout, before `http.client` has a complete header block."""

    def drip_peer(self, prefix: bytes) -> int:
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        self.peer_stop = threading.Event()

        def serve() -> None:
            conn, _ = listener.accept()
            with conn, contextlib.suppress(OSError):
                conn.sendall(prefix)
                while not self.peer_stop.wait(0.05):
                    conn.sendall(b"x")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.peer_stop.set)
        return listener.getsockname()[1]

    def assert_gives_up(self, url: str) -> None:
        from c64cast.scenes.overlays import _fetch

        raised: list[BaseException] = []

        def fetch() -> None:
            try:
                _fetch.get_body(url, timeout=5.0)
            except BaseException as e:  # noqa: BLE001 - the assertion is on the raise
                raised.append(e)

        worker = threading.Thread(target=fetch, daemon=True)
        with patch.object(_fetch, "RESPONSE_DEADLINE_S", 0.5):
            worker.start()
            self.addCleanup(worker.join)
            self.addCleanup(self.peer_stop.set)
            worker.join(5.0)
        self.assertFalse(worker.is_alive(), "the fetch outlived its deadline")
        self.assertEqual([type(e) for e in raised], [_fetch.BodyLimitExceeded])

    def test_a_peer_that_drips_its_headers_gives_up_at_the_deadline(self):
        port = self.drip_peer(b"HTTP/1.1 200 OK\r\nX-Drip: ")
        self.assert_gives_up(f"http://127.0.0.1:{port}/feed")

    def test_a_proxy_that_drips_its_headers_gives_up_at_the_deadline(self):
        proxy = f"http://127.0.0.1:{self.drip_peer(b'HTTP/1.1 200 OK\r\nX-Drip: ')}"
        with patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy}):
            for name in ("no_proxy", "NO_PROXY"):
                os.environ.pop(name, None)
            self.assert_gives_up("http://feed.invalid/feed")

    def test_a_peer_that_drips_its_status_line_gives_up_at_the_deadline(self):
        port = self.drip_peer(b"HTTP/1.1 200 ")
        self.assert_gives_up(f"http://127.0.0.1:{port}/feed")

    def test_a_peer_that_drips_its_tls_handshake_gives_up_at_the_deadline(self):
        # A handshake record announcing 16 KiB, then its payload a byte at a time.
        port = self.drip_peer(b"\x16\x03\x03\x40\x00")
        self.assert_gives_up(f"https://127.0.0.1:{port}/feed")


class RssFetchTest(_RemotePeerTest):
    def test_utf8_feed_without_a_charset_header_keeps_its_characters(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        body = '<?xml version="1.0" encoding="utf-8"?><rss><channel><item><title>It’s</title></item></channel></rss>'.encode()

        def answer(handler):
            _send_head(handler, "text/xml", len(body))
            handler.wfile.write(body)

        ov = RssOverlay(url=self.route("/feed", answer))
        ov._fetch_once()
        self.assertEqual(ov._titles, ["It’s"])

    def test_feed_declaring_a_multibyte_encoding_is_parsed(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        for encoding, title in (
            ("shift_jis", "日本語ニュース"),
            ("gb2312", "中文新闻"),
            ("euc-kr", "한국어 뉴스"),
            ("big5", "中文新聞"),
        ):
            with self.subTest(encoding=encoding):
                body = (
                    f'<?xml version="1.0" encoding="{encoding}"?>'
                    f"<rss><channel><item><title>{title}</title></item></channel></rss>"
                ).encode(encoding)

                def answer(handler, body=body):
                    _send_head(handler, "text/xml", len(body))
                    handler.wfile.write(body)

                ov = RssOverlay(url=self.route("/feed", answer))
                ov._fetch_once()
                self.assertEqual(ov._titles, [title])

    def test_feed_declaring_an_encoding_python_does_not_know_is_read_as_utf8(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        body = (
            '<?xml version="1.0" encoding="x-sjis"?>'
            "<rss><channel><item><title>Café</title></item></channel></rss>"
        ).encode()

        def answer(handler):
            _send_head(handler, "text/xml", len(body))
            handler.wfile.write(body)

        ov = RssOverlay(url=self.route("/feed", answer))
        ov._fetch_once()
        self.assertEqual(ov._titles, ["Café"])

    def test_oversized_feed_is_refused_without_reading_it_all(self):
        from c64cast.scenes.overlays import _fetch
        from c64cast.scenes.overlays.rss import RssOverlay

        padding = b" " * (1 << 20)
        head = b"<rss><channel>"
        tail = b"<item><title>LATE</title></item></channel></rss>"

        def answer(handler):
            _send_head(handler, "application/rss+xml", len(head) + len(padding) + len(tail))
            handler.wfile.write(head + padding + tail)

        ov = RssOverlay(url=self.route("/feed", answer))
        with (
            patch.object(_fetch, "MAX_BODY_BYTES", 64 * 1024),
            self.assertLogs("c64cast.scenes.overlays.rss", level="WARNING"),
        ):
            ov._fetch_once()
        self.assertEqual(ov._titles, [])

    def test_a_feed_that_drips_forever_gives_up_at_the_deadline(self):
        from c64cast.scenes.overlays import _fetch
        from c64cast.scenes.overlays.rss import RssOverlay

        ov = RssOverlay(url=self.route("/feed", self.drip))
        with (
            patch.object(_fetch, "RESPONSE_DEADLINE_S", 0.5),
            self.assertLogs("c64cast.scenes.overlays.rss", level="WARNING"),
        ):
            self.assertTrue(self.finishes_within(ov._fetch_once, 5.0))


class FetchTransportErrorTest(_RemotePeerTest):
    def test_a_body_shorter_than_its_content_length_is_a_fetch_failure(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        def answer(handler):
            _send_head(handler, "application/rss+xml", 1000)
            handler.wfile.write(b"<rss>")

        ov = RssOverlay(url=self.route("/feed", answer))
        ov._titles = ["KEPT"]
        with self.assertLogs("c64cast.scenes.overlays.rss", level="INFO") as logs:
            ov._fetch_once()
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        self.assertEqual(ov._titles, ["KEPT"])

    def test_a_body_that_stalls_past_the_read_timeout_is_a_request_exception(self):
        import requests

        from c64cast.scenes.overlays import _fetch

        def answer(handler):
            _send_head(handler, "application/rss+xml", 1000)
            handler.wfile.write(b"<rss>")
            handler.wfile.flush()
            self.peer_stop.wait(5.0)

        url = self.route("/feed", answer)
        with self.assertRaises(requests.RequestException):
            _fetch.get_body(url, timeout=0.2)

    def test_a_redirect_whose_body_drips_forever_gives_up_at_the_deadline(self):
        from c64cast.scenes.overlays import _fetch
        from c64cast.scenes.overlays.rss import RssOverlay

        def answer(handler):
            handler.send_response(302)
            handler.send_header("Location", "/elsewhere")
            handler.send_header("Content-Length", str(1 << 30))
            handler.end_headers()
            while not self.peer_stop.wait(0.05):
                handler.wfile.write(b" ")
                handler.wfile.flush()

        ov = RssOverlay(url=self.route("/feed", answer))
        self.route("/elsewhere", self.drip)
        with (
            patch.object(_fetch, "RESPONSE_DEADLINE_S", 0.5),
            self.assertLogs("c64cast.scenes.overlays.rss", level="WARNING"),
        ):
            self.assertTrue(self.finishes_within(ov._fetch_once, 5.0))

    def test_a_feed_behind_a_redirect_is_read(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        body = b"<rss><channel><item><title>MOVED</title></item></channel></rss>"

        def moved(handler):
            handler.send_response(301)
            handler.send_header("Location", "/new")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        def answer(handler):
            _send_head(handler, "application/rss+xml", len(body))
            handler.wfile.write(body)

        self.route("/new", answer)
        ov = RssOverlay(url=self.route("/old", moved) + "?x=1")
        ov._fetch_once()
        self.assertEqual(ov._titles, ["MOVED"])

    def test_a_feed_behind_a_redirect_is_read_through_a_proxy(self):
        from c64cast.scenes.overlays import _fetch

        def as_proxy(handler):
            if handler.path == "http://feed.invalid/old":
                handler.send_response(301)
                handler.send_header("Location", "/new")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            else:
                _send_head(handler, "application/rss+xml", len(handler.path))
                handler.wfile.write(handler.path.encode())

        self.route("/", as_proxy)
        with patch.dict(os.environ, {"http_proxy": self.base, "HTTP_PROXY": self.base}):
            for name in ("no_proxy", "NO_PROXY"):
                os.environ.pop(name, None)
            body = _fetch.get_body("http://feed.invalid/old", timeout=5.0)
        self.assertEqual(body, b"http://feed.invalid/new")

    def test_a_redirect_loop_is_a_fetch_failure(self):
        from c64cast.scenes.overlays.rss import RssOverlay

        def loop(handler):
            handler.send_response(302)
            handler.send_header("Location", "/loop")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        ov = RssOverlay(url=self.route("/loop", loop))
        with self.assertLogs("c64cast.scenes.overlays.rss", level="INFO") as logs:
            ov._fetch_once()
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])

    def test_a_redirect_to_a_raw_utf8_location_reaches_that_path(self):
        from c64cast.scenes.overlays import _fetch

        def moved(handler):
            handler.send_response_only(302)
            handler.flush_headers()
            handler.wfile.write(b"Location: /caf\xc3\xa9\r\nContent-Length: 0\r\n\r\n")

        def answer(handler):
            path = handler.path.encode()
            _send_head(handler, "text/plain", len(path))
            handler.wfile.write(path)

        self.route("/caf%C3%A9", answer)
        self.assertEqual(_fetch.get_body(self.route("/old", moved), timeout=2.0), b"/caf%C3%A9")

    def test_a_weather_reply_that_is_not_utf8_is_a_fetch_failure(self):
        from c64cast.scenes.overlays import weather

        body = b'{"current": "\xff"}'

        def answer(handler):
            _send_head(handler, "application/json", len(body))
            handler.wfile.write(body)

        ov = weather.WeatherOverlay(provider="open-meteo", lat=1.0, lon=2.0)
        with (
            patch.object(weather, "OPEN_METEO_URL", self.route("/forecast", answer)),
            self.assertLogs("c64cast.scenes.overlays.weather", level="INFO") as logs,
        ):
            self.assertEqual(ov._fetch_once(), "")
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])


class WeatherFetchTest(_RemotePeerTest):
    def test_open_meteo_reply_reads_as_temperature_and_label(self):
        from c64cast.scenes.overlays import weather

        body = b'{"current": {"temperature_2m": 71.6, "weather_code": 0}}'

        def answer(handler):
            _send_head(handler, "application/json", len(body))
            handler.wfile.write(body)

        url = self.route("/forecast", answer)
        with patch.object(weather, "OPEN_METEO_URL", url):
            self.assertEqual(weather._fetch_open_meteo(1.0, 2.0, "F"), "72F CLEAR")

    def test_a_service_that_drips_forever_gives_up_at_the_deadline(self):
        from c64cast.scenes.overlays import _fetch, weather

        for ov in (
            weather.WeatherOverlay(provider="open-meteo", lat=1.0, lon=2.0),
            weather.WeatherOverlay(provider="wttr.in", location="Here"),
        ):
            with self.subTest(provider=ov.provider):
                url = self.route("/" + ov.provider.replace(".", ""), self.drip)
                with (
                    patch.object(weather, "OPEN_METEO_URL", url),
                    patch.object(weather, "WTTR_URL", url),
                    patch.object(_fetch, "RESPONSE_DEADLINE_S", 0.5),
                    self.assertLogs("c64cast.scenes.overlays.weather", level="WARNING"),
                ):
                    self.assertTrue(self.finishes_within(ov._poll_once, 5.0))


class CornerTextBackgroundTest(unittest.TestCase):
    def test_no_background_draws_the_text_and_keeps_the_scene_in_the_spaces(self):
        from c64cast.scenes.overlays.callsign import CallsignOverlay

        for bg_color in ("none", "None"):
            with self.subTest(bg_color=bg_color):
                ov = CallsignOverlay(text="A B", corner="top-left", bg_color=bg_color)
                buffers = _make_buffers()
                buffers["screen"][:] = 0x51
                ov.compose(buffers, scene=MagicMock(), t=0.0)
                self.assertEqual(bytes(buffers["screen"][0:4]), bytes([0x01, 0x51, 0x02, 0x51]))


class LogoTest(unittest.TestCase):
    def test_renders_file_at_corner(self):
        import os
        import tempfile

        from c64cast.scenes.overlays.logo import LogoOverlay

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("AB\nCD\n")
            path = f.name
        try:
            ov = LogoOverlay(file=path, corner="top-left")
            buffers = _make_buffers()
            ov.compose(buffers, scene=MagicMock(), t=0.0)
            # Top-left 2-col × 2-row block → rows 0 and 1, col 0.
            self.assertEqual(bytes(buffers["screen"][0:2]), bytes([0x01, 0x02]))  # AB
            self.assertEqual(bytes(buffers["screen"][40:42]), bytes([0x03, 0x04]))  # CD
        finally:
            os.unlink(path)

    def test_latin1_characters_are_raw_screen_codes(self):
        from c64cast.scenes.overlays.logo import LogoOverlay

        art = tempfile.mkdtemp()
        path = os.path.join(art, "art.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(" ®A’\n")
        ov = LogoOverlay(file=path, corner="top-left")
        buffers = _make_buffers()
        ov.compose(buffers, scene=MagicMock(), t=0.0)
        self.assertEqual(bytes(buffers["screen"][0:4]), bytes([0xA0, 0xAE, 0x01, 0x27]))

    def test_rows_of_only_solid_blocks_are_kept(self):
        from c64cast.scenes.overlays.logo import LogoOverlay

        path = os.path.join(tempfile.mkdtemp(), "art.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(" \t\n\u00a0\u00a0\nAB\n\u0085\u00a0\n  \n")
        ov = LogoOverlay(file=path, corner="top-left")
        self.assertEqual(ov.lines, ["\u00a0\u00a0", "AB", "\u0085\u00a0"])

    def test_no_background_leaves_the_scene_in_the_blank_cells(self):
        from c64cast.scenes.overlays.logo import LogoOverlay
        from c64cast.scenes.text_surface import HiresTextSurface

        path = os.path.join(tempfile.mkdtemp(), "art.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("A B\nC\n")
        for bg_color in ("none", "None"):
            with self.subTest(bg_color=bg_color):
                ov = LogoOverlay(file=path, corner="top-left", bg_color=bg_color)
                buffers = _make_buffers()
                buffers["screen"][:] = 0x51
                ov.compose(buffers, scene=MagicMock(), t=0.0)
                self.assertEqual(bytes(buffers["screen"][0:4]), bytes([0x01, 0x51, 0x02, 0x51]))
                self.assertEqual(bytes(buffers["screen"][40:44]), bytes([0x03, 0x51, 0x51, 0x51]))

                bitmap = np.full(8000, 0x55, dtype=np.uint8)
                screen = np.full(1000, 0x23, dtype=np.uint8)
                surface = HiresTextSurface(bitmap, screen)
                ov.compose({"text": surface}, scene=MagicMock(), t=0.0)
                self.assertEqual(bytes(screen[0:4]), bytes([0x10, 0x23, 0x10, 0x23]))
                self.assertEqual(bytes(bitmap[8:16]), b"\x55" * 8)

    def test_missing_file_uses_placeholder(self):
        # Documented behavior: missing file → placeholder render so the
        # example config can ship with a hint path that still works.
        from c64cast.scenes.overlays.logo import LogoOverlay

        with self.assertLogs("c64cast.scenes.overlays.logo", level="WARNING") as cap:
            ov = LogoOverlay(file="/nonexistent/path.txt", corner="top-left")
        self.assertTrue(
            any("not found" in line for line in cap.output),
            f"expected missing-file warning, got: {cap.output!r}",
        )
        self.assertTrue(ov._placeholder)
        # Placeholder always renders at least one row and references the
        # missing path so the user notices.
        self.assertGreater(len(ov.lines), 0)
        joined = " ".join(ov.lines).upper()
        self.assertIn("PLACEHOLDER", joined)

    def test_home_relative_path_loads_the_file(self):
        import os
        import tempfile

        from c64cast.scenes.overlays.logo import LogoOverlay

        home = tempfile.mkdtemp()
        with open(os.path.join(home, "art.txt"), "w") as f:
            f.write("AB\n")
        # os.path.expanduser reads USERPROFILE on Windows and HOME elsewhere.
        with patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            ov = LogoOverlay(file="~/art.txt", corner="top-left")
        self.assertFalse(ov._placeholder)
        self.assertEqual(ov.lines, ["AB"])

    def test_must_specify_position(self):
        import os
        import tempfile

        from c64cast.scenes.overlays.logo import LogoOverlay

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("X\n")
            path = f.name
        try:
            with self.assertRaises(ValueError):
                LogoOverlay(file=path)  # neither corner nor row+col
        finally:
            os.unlink(path)


class NetworkCollectTest(unittest.TestCase):
    def _ov(self, items):
        from c64cast.scenes.overlays.network import NetworkOverlay

        return NetworkOverlay(items=items)

    def test_collect_gathers_each_item(self):
        import c64cast.scenes.overlays.network as net

        ov = self._ov(["ip", "hostname", "ping"])
        ov._target_host = "10.0.0.5"
        ov._target_port = 80
        with (
            patch.object(net, "_outbound_ip", return_value="192.168.1.2"),
            patch.object(net, "_tcp_ping_ms", return_value=12.0),
            patch.object(net.socket, "gethostname", return_value="myhost"),
        ):
            lines = ov._collect()
        self.assertEqual(lines[0], "192.168.1.2")
        self.assertEqual(lines[1], "MYHOST")
        self.assertEqual(lines[2], "PING  12MS")

    def test_ping_without_a_target_reads_as_a_dash(self):
        import c64cast.scenes.overlays.network as net

        ov = self._ov(["ping"])
        ov._target_host = None
        with patch.object(net, "_tcp_ping_ms", return_value=0.2) as ping:
            lines = ov._collect()
        ping.assert_not_called()
        self.assertEqual(lines, ["PING -"])

    def test_collect_preserves_previous_value_on_failure(self):
        import c64cast.scenes.overlays.network as net

        ov = self._ov(["ip"])
        ov._cached_lines = ["GOOD-IP"]
        with (
            patch.object(net, "_outbound_ip", side_effect=OSError("network down")),
            self.assertLogs("c64cast.scenes.overlays.network", level="DEBUG"),
        ):
            lines = ov._collect()
        # The error branch keeps the last good value rather than clobbering.
        self.assertEqual(lines, ["GOOD-IP"])

    def test_poll_once_publishes_to_cache(self):
        import c64cast.scenes.overlays.network as net

        ov = self._ov(["ip"])
        with patch.object(net, "_outbound_ip", return_value="1.2.3.4"):
            ov._poll_once()
        self.assertEqual(ov.compute_strings(t=0.0), ["1.2.3.4"])

    def _set_up(self, api):
        # setup() starts the poll at once. Its real ping resolves the target
        # first, and a resolver slower than the join left the thread running
        # past the test.
        import c64cast.scenes.overlays.network as net

        for name in ("_outbound_ip", "_tcp_ping_ms"):
            patcher = patch.object(net, name, side_effect=OSError("no network in tests"))
            patcher.start()
            self.addCleanup(patcher.stop)
        ov = self._ov(["ping"])
        ov.setup(api, scene=MagicMock())
        self.addCleanup(ov.teardown, api, scene=MagicMock())
        return ov

    def test_setup_parses_ping_target_from_base_url(self):
        api = MagicMock()
        api.base_url = "http://ultimate.lan:8080"
        ov = self._set_up(api)
        self.assertEqual(ov._target_host, "ultimate.lan")
        self.assertEqual(ov._target_port, 8080)

    def test_setup_without_base_url_leaves_target_unset(self):
        ov = self._set_up(MagicMock(spec=[]))  # no base_url attribute
        self.assertIsNone(ov._target_host)


# ---------------------------------------------------------------------------
# OBS status — poll formatting + offline fallback (no real OBS websocket)
# ---------------------------------------------------------------------------


class _FakeOBSClient:
    """Stand-in for obsws-python's ReqClient with canned responses."""

    def __init__(self, scene="LIVE", skipped=2, render_skipped=3):
        self._scene = scene
        self._skipped = skipped
        self._render_skipped = render_skipped
        self.disconnected = False

    def watch(self, watchdog):
        pass

    def get_current_program_scene(self):
        return type("R", (), {"current_program_scene_name": self._scene})()

    def get_stats(self):
        return type(
            "S",
            (),
            {
                "output_skipped_frames": self._skipped,
                "render_skipped_frames": self._render_skipped,
            },
        )()

    def disconnect(self):
        self.disconnected = True


def _obs_overlay(**kw):
    """Build an OBSStatusOverlay bypassing the obsws-python import guard."""
    import c64cast.scenes.overlays.obs_status as obs

    with patch.object(obs, "OBSWS_AVAILABLE", True):
        return obs.OBSStatusOverlay(**kw)


class OBSStatusTest(unittest.TestCase):
    def test_availability_follows_whether_the_extra_is_installed(self):
        import c64cast.scenes.overlays.obs_status as obs

        installed = importlib.util.find_spec("obsws_python") is not None
        self.assertEqual(obs.OBSWS_AVAILABLE, installed)

    def test_construction_requires_extra(self):
        import c64cast.scenes.overlays.obs_status as obs

        with patch.object(obs, "OBSWS_AVAILABLE", False):
            with self.assertRaises(RuntimeError):
                obs.OBSStatusOverlay()

    def test_status_before_the_first_poll_is_plain_screen_codes(self):
        ov = _obs_overlay()
        lines = ov.compute_strings(t=0.0)
        assert lines is not None
        self.assertEqual(ascii_to_screen(lines[0]), ascii_to_screen("OBS ..."))

    def test_poll_once_formats_scene_and_dropped(self):
        ov = _obs_overlay(show_dropped=True)
        lines = ov._poll_once(_FakeOBSClient(scene="Main", skipped=2, render_skipped=3))
        self.assertEqual(lines[0], "MAIN")
        self.assertEqual(lines[1], "DROP    5")  # 2 + 3 summed

    def test_poll_once_without_dropped(self):
        ov = _obs_overlay(show_dropped=False)
        self.assertEqual(ov._poll_once(_FakeOBSClient(scene="Cam")), ["CAM"])

    def test_worker_publishes_then_offline_on_failure(self):
        ov = _obs_overlay()
        ov._connect = lambda: _FakeOBSClient(scene="Live")
        stop = threading.Event()
        calls = {"n": 0}

        def flaky(client):
            calls["n"] += 1
            if calls["n"] == 1:
                return ["LIVE", "DROP    0"]
            stop.set()  # end the loop after the 2nd pass
            raise OSError("connection dropped")

        ov._poll_once = flaky
        ov.poll_interval = 0.0
        with self.assertLogs("c64cast.scenes.overlays.obs_status", level="DEBUG"):
            ov._worker(stop)
        self.assertEqual(ov.compute_strings(t=0.0), ["OBS OFFLINE"])

    def test_a_client_whose_poll_failed_is_closed_before_reconnecting(self):
        class NoBackoff(threading.Event):
            def wait(self, timeout=None):
                return self.is_set()

        ov = _obs_overlay()
        clients = [_FakeOBSClient(), _FakeOBSClient()]
        failed = clients[0]
        ov._connect = lambda: clients.pop(0)
        stop = NoBackoff()

        def fail_then_stop(client):
            if client is failed:
                raise OSError("request timed out")
            stop.set()
            return ["LIVE"]

        ov._poll_once = fail_then_stop
        with self.assertLogs("c64cast.scenes.overlays.obs_status", level="DEBUG"):
            ov._worker(stop)
        self.assertTrue(failed.disconnected)

    def test_a_connect_still_running_at_teardown_is_closed_when_it_lands(self):
        ov = _obs_overlay()
        client = _FakeOBSClient()
        connecting = threading.Event()
        peer_answers = threading.Event()
        self.addCleanup(peer_answers.set)

        def slow_connect():
            connecting.set()
            peer_answers.wait(10.0)
            return client

        ov._connect = slow_connect
        ov.setup(api=MagicMock(), scene=MagicMock())
        self.assertTrue(connecting.wait(5.0))
        worker = ov._poll._thread
        assert worker is not None
        self.addCleanup(worker.join)
        with self.assertLogs("c64cast._pollthread", level="WARNING"):
            ov.teardown(api=MagicMock(), scene=MagicMock())
        peer_answers.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(client.disconnected)

    def test_a_reactivated_overlay_polls_again_once_a_slow_peer_answers(self):
        ov = _obs_overlay()
        ov._connect = _FakeOBSClient
        ov.poll_interval = 0.01
        polling = threading.Event()
        peer_answers = threading.Event()
        self.addCleanup(peer_answers.set)
        polls = 0

        def slow_then_offline(client):
            nonlocal polls
            polls += 1
            if polls == 1:
                polling.set()
                peer_answers.wait(10.0)
                return ["LIVE", "DROP    0"]
            raise OSError("OBS went away")

        ov._poll_once = slow_then_offline
        ov.setup(api=MagicMock(), scene=MagicMock())
        self.addCleanup(ov._poll.stop)
        self.assertTrue(polling.wait(5.0))
        with self.assertLogs("c64cast._pollthread", level="WARNING"):
            ov.teardown(api=MagicMock(), scene=MagicMock())
        ov.setup(api=MagicMock(), scene=MagicMock())
        with self.assertLogs("c64cast.scenes.overlays.obs_status", level="DEBUG"):
            peer_answers.set()
            deadline = time.monotonic() + 5.0
            while ov.compute_strings(t=0.0) != ["OBS OFFLINE"] and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(ov.compute_strings(t=0.0), ["OBS OFFLINE"])

    def test_teardown_disconnects_client(self):
        ov = _obs_overlay()
        client = _FakeOBSClient()
        polled = threading.Event()
        ov._connect = lambda: client
        real_poll_once = ov._poll_once

        def poll_once(c):
            polled.set()
            return real_poll_once(c)

        ov._poll_once = poll_once
        ov.setup(api=MagicMock(), scene=MagicMock())
        self.assertTrue(polled.wait(5.0))
        ov.teardown(api=MagicMock(), scene=MagicMock())
        self.assertFalse(ov._poll.is_running())
        self.assertTrue(client.disconnected)


class _ObsPeer:
    """An obs-websocket v5 server on loopback. Each accepted connection is
    answered by the next entry of `behaviors`, the last one repeating, and sets
    its entry in `released` once the client has let go of it."""

    def __init__(self, *behaviors):
        self.behaviors = list(behaviors)
        self.stop = threading.Event()
        self.released: list[threading.Event] = []
        self.connect_request = b""
        self.auth: str | None = None
        self.polls = 0
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._threads = [threading.Thread(target=self._accept, daemon=True)]
        self._threads[0].start()

    def close(self) -> None:
        self.stop.set()
        with contextlib.suppress(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1.0).close()
        for thread in self._threads:
            thread.join()
        self._listener.close()

    def _accept(self) -> None:
        while True:
            conn, _ = self._listener.accept()
            if self.stop.is_set():
                conn.close()
                return
            behavior = self.behaviors.pop(0) if len(self.behaviors) > 1 else self.behaviors[0]
            released = threading.Event()
            self.released.append(released)
            thread = threading.Thread(
                target=self._serve, args=(conn, behavior, released), daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def _serve(self, conn, behavior, released) -> None:
        with conn, contextlib.suppress(OSError):
            behavior(self, conn)
        released.set()

    def drip(self, conn, prefix: bytes = b"") -> None:
        """`prefix`, then a byte per tick until the client hangs up."""
        conn.sendall(prefix)
        while not self.stop.wait(0.05):
            conn.sendall(b"x")

    def flood(self, conn, prefix: bytes) -> None:
        conn.sendall(prefix)
        while not self.stop.is_set():
            conn.sendall(b"x" * 65536)

    def drip_http(self, conn) -> None:
        self.drip(conn, b"HTTP/1.1 101 Switching Protocols\r\nX-Drip: ")

    def drip_hello(self, conn) -> None:
        self.upgrade(conn)
        self.drip(conn, _HUGE_FRAME_HEADER)

    def drip_identified(self, conn) -> None:
        self.upgrade(conn)
        self.send(conn, {"op": 0, "d": {"rpcVersion": 1}})
        self.receive(conn)
        self.drip(conn, _HUGE_FRAME_HEADER)

    def drip_reply(self, conn) -> None:
        self.identify(conn)
        self.receive(conn)
        self.drip(conn, _HUGE_FRAME_HEADER)

    def drip_second_poll(self, conn) -> None:
        self.identify(conn)
        for _ in range(2):
            self.reply(conn, self.receive(conn))
        self.receive(conn)
        self.drip(conn, _HUGE_FRAME_HEADER)

    def drip_close(self, conn) -> None:
        """Answers a request with nonsense, then drips over the close handshake."""
        self.identify(conn)
        self.receive(conn)
        self.send(conn, [])
        self.drip(conn, _HUGE_FRAME_HEADER)

    def flood_reply(self, conn) -> None:
        self.identify(conn)
        self.receive(conn)
        self.flood(conn, _HUGE_FRAME_HEADER)

    def close_frame(self, conn) -> None:
        """Answers a request the way OBS does as it quits, then waits for the
        client to close the socket."""
        self.identify(conn)
        self.receive(conn)
        conn.sendall(struct.pack("!BBH", 0x88, 2, 1001))
        conn.settimeout(4.0)
        while conn.recv(4096):
            pass

    def refuse_with_a_page(self, conn) -> None:
        self._read_request(conn)
        page = b"\x1b[2J\n" + b"x" * 100_000
        conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: %d\r\n\r\n" % len(page) + page)

    def behave_with_auth(self, conn) -> None:
        self.upgrade(conn)
        self.send(
            conn,
            {"op": 0, "d": {"rpcVersion": 1, "authentication": {"salt": "s", "challenge": "c"}}},
        )
        self.auth = self.receive(conn)["d"].get("authentication")
        self.send(conn, {"op": 2, "d": {"negotiatedRpcVersion": 1}})
        while not self.stop.is_set():
            self.reply(conn, self.receive(conn))

    def redirect(self, conn) -> None:
        self._read_request(conn)
        conn.sendall(f"HTTP/1.1 302 Found\r\nLocation: ws://127.0.0.1:{self.port}\r\n\r\n".encode())

    def behave(self, conn) -> None:
        self.identify(conn)
        while not self.stop.is_set():
            self.reply(conn, self.receive(conn))

    def tunnel_then_behave(self, conn) -> None:
        self.connect_request = self._read_request(conn)
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        self.behave(conn)

    def identify(self, conn) -> None:
        self.upgrade(conn)
        self.send(conn, {"op": 0, "d": {"rpcVersion": 1}})
        self.receive(conn)
        self.send(conn, {"op": 2, "d": {"negotiatedRpcVersion": 1}})

    def reply(self, conn, request) -> None:
        self.polls += request["d"]["requestType"] == "GetStats"
        data = {
            "GetCurrentProgramScene": {"currentProgramSceneName": "Live"},
            "GetStats": {"outputSkippedFrames": 2, "renderSkippedFrames": 3},
        }[request["d"]["requestType"]]
        d = {**request["d"], "requestStatus": {"result": True, "code": 100}, "responseData": data}
        self.send(conn, {"op": 7, "d": d})

    def upgrade(self, conn) -> None:
        request = self._read_request(conn).decode()
        key = request.split("Sec-WebSocket-Key: ")[1].split("\r\n")[0]
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        accept = base64.b64encode(digest).decode()
        conn.sendall(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )

    def send(self, conn, message) -> None:
        payload = json.dumps(message).encode()
        conn.sendall(struct.pack("!BBH", 0x81, 126, len(payload)) + payload)

    def receive(self, conn):
        opcode, length = self._read(conn, 2)
        length &= 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read(conn, 2))
        mask = self._read(conn, 4)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(conn, length)))
        if opcode & 0x0F == 0x08:
            raise ConnectionResetError("the client closed")
        return json.loads(payload)

    def _read_request(self, conn) -> bytes:
        request = b""
        while not request.endswith(b"\r\n\r\n"):
            request += self._read(conn, 1)
        return request

    def _read(self, conn, count: int) -> bytes:
        data = b""
        while len(data) < count:
            if not (chunk := conn.recv(count - len(data))):
                raise ConnectionResetError("the client hung up")
            data += chunk
        return data


_HUGE_FRAME_HEADER = struct.pack("!BBQ", 0x81, 127, 1 << 40)


@unittest.skipUnless(importlib.util.find_spec("obsws_python"), "needs the obs extra (obsws-python)")
class ObsPeerTest(unittest.TestCase):
    """The overlay's worker against a real loopback peer that misbehaves."""

    def start(self, *behaviors, deadline_s=0.5, host="127.0.0.1"):
        import c64cast.scenes.overlays.obs_status as obs

        quiet = quiet_logging()
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        for name, value in (
            ("EXCHANGE_DEADLINE_S", deadline_s),
            ("CLOSE_DEADLINE_S", 0.5),
            ("INITIAL_BACKOFF_S", 0.01),
        ):
            patcher = patch.object(obs, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        peer = _ObsPeer(*behaviors)
        ov = _obs_overlay(host=host, port=peer.port, refresh_s=0.01)
        self.addCleanup(self._join_worker, ov)
        self.addCleanup(peer.close)
        self.addCleanup(ov._poll.stop)
        ov.setup(api=MagicMock(), scene=MagicMock())
        return ov, peer

    def _join_worker(self, ov) -> None:
        worker = ov._poll._thread
        ov._poll.stop()
        if worker is not None:
            worker.join()

    def assert_reads(self, ov, lines, seconds=5.0):
        give_up = time.monotonic() + seconds
        while ov.compute_strings(t=0.0) != lines and time.monotonic() < give_up:
            time.sleep(0.01)
        self.assertEqual(ov.compute_strings(t=0.0), lines)

    def test_a_peer_that_drips_is_dropped_at_the_deadline_and_polled_again(self):
        for drip in (
            _ObsPeer.drip_http,
            _ObsPeer.drip_hello,
            _ObsPeer.drip_identified,
            _ObsPeer.drip_reply,
            _ObsPeer.drip_close,
        ):
            with self.subTest(drip=drip.__name__):
                ov, peer = self.start(drip, _ObsPeer.behave)
                self.assert_reads(ov, ["OBS OFFLINE"], seconds=3.0)
                self.assert_reads(ov, ["LIVE", "DROP    5"])
                self.assertTrue(peer.released[0].wait(2.0), "the socket was left open")

    def test_a_connection_already_polled_is_held_to_the_deadline_again(self):
        ov, peer = self.start(_ObsPeer.drip_second_poll, _ObsPeer.behave)
        self.assert_reads(ov, ["LIVE", "DROP    5"])
        self.assert_reads(ov, ["OBS OFFLINE"], seconds=3.0)
        self.assertTrue(peer.released[0].wait(2.0), "the socket was left open")
        self.assert_reads(ov, ["LIVE", "DROP    5"])

    def test_a_dripping_peer_does_not_hold_the_worker_past_teardown(self):
        ov, peer = self.start(_ObsPeer.drip_reply)
        while not peer.released:
            time.sleep(0.01)
        worker = ov._poll._thread
        assert worker is not None
        before = time.monotonic()
        ov.teardown(api=MagicMock(), scene=MagicMock())
        self.assertLess(time.monotonic() - before, 2.0)
        worker.join(3.0)
        self.assertFalse(worker.is_alive(), "the worker outlived the deadline")
        self.assertTrue(peer.released[0].wait(2.0), "the socket was left open")

    def test_a_message_past_the_byte_cap_drops_the_connection_before_the_deadline(self):
        ov, peer = self.start(_ObsPeer.flood_reply, _ObsPeer.behave, deadline_s=30.0)
        self.assert_reads(ov, ["LIVE", "DROP    5"])
        self.assertTrue(peer.released[0].wait(2.0), "the socket was left open")

    def test_the_byte_cap_is_per_exchange_not_per_connection(self):
        from c64cast.scenes.overlays import _obs_client

        # One exchange, the handshake included, is under 1 KiB here.
        with patch.object(_obs_client, "MAX_EXCHANGE_BYTES", 1024):
            _, peer = self.start(_ObsPeer.behave)
            give_up = time.monotonic() + 5.0
            while peer.polls < 20 and time.monotonic() < give_up:
                time.sleep(0.01)
        self.assertGreaterEqual(peer.polls, 20)
        self.assertEqual(len(peer.released), 1)

    def test_a_connection_the_peer_closes_is_released(self):
        # websocket-client's object is a reference cycle, so a collection would
        # close a socket the overlay had only dropped.
        gc.disable()
        self.addCleanup(gc.enable)
        ov, peer = self.start(_ObsPeer.close_frame, _ObsPeer.behave)
        self.assert_reads(ov, ["LIVE", "DROP    5"])
        self.assertTrue(peer.released[0].wait(2.0), "the socket was left open")

    def test_a_redirect_is_refused(self):
        ov, _ = self.start(_ObsPeer.redirect, _ObsPeer.drip_http, deadline_s=30.0)
        self.assert_reads(ov, ["OBS OFFLINE"], seconds=3.0)

    def test_an_http_proxy_carries_the_connection(self):
        proxy = _ObsPeer(_ObsPeer.tunnel_then_behave)
        self.addCleanup(proxy.close)
        with self.proxied(f"http://user:pw@127.0.0.1:{proxy.port}"):
            ov, _ = self.start(_ObsPeer.behave, host="obs.invalid")
            self.assert_reads(ov, ["LIVE", "DROP    5"])
        self.assertIn(b"CONNECT obs.invalid:", proxy.connect_request)
        self.assertIn(b"Basic " + base64.b64encode(b"user:pw"), proxy.connect_request)

    def test_a_proxy_that_drips_its_answer_is_dropped_at_the_deadline(self):
        proxy = _ObsPeer(lambda peer, conn: peer.drip(conn, b"HTTP/1.1 200 "))
        self.addCleanup(proxy.close)
        with self.proxied(f"http://127.0.0.1:{proxy.port}"):
            ov, _ = self.start(_ObsPeer.behave, host="obs.invalid")
            self.assert_reads(ov, ["OBS OFFLINE"], seconds=3.0)
        self.assertTrue(proxy.released[0].wait(2.0), "the socket was left open")

    @contextmanager
    def proxied(self, url):
        with patch.dict(os.environ, {"http_proxy": url, "HTTP_PROXY": url}):
            for name in ("no_proxy", "NO_PROXY"):
                os.environ.pop(name, None)
            yield


@unittest.skipUnless(importlib.util.find_spec("obsws_python"), "needs the obs extra (obsws-python)")
class ObsConnectLogTest(unittest.TestCase):
    def poll_once(self, behavior, level):
        peer = _ObsPeer(behavior)
        self.addCleanup(peer.close)
        ov = _obs_overlay(host="127.0.0.1", port=peer.port, password="hunter2")
        stop = MagicMock()
        stop.is_set.side_effect = [False, True]
        with self.assertLogs(level=level) as logs:
            ov._worker(stop)
        return ov, peer, "\n".join(logs.output)

    def test_a_failed_connect_is_logged_without_the_password(self):
        _, _, logged = self.poll_once(lambda peer, conn: None, "DEBUG")
        self.assertIn("cannot connect to OBS", logged)
        self.assertNotIn("hunter2", logged)

    def test_the_password_authenticates_without_being_logged(self):
        ov, peer, logged = self.poll_once(_ObsPeer.behave_with_auth, "DEBUG")
        self.assertEqual(ov.compute_strings(t=0.0), ["LIVE", "DROP    5"])
        secret = base64.b64encode(hashlib.sha256(b"hunter2" + b"s").digest())
        self.assertEqual(
            peer.auth, base64.b64encode(hashlib.sha256(secret + b"c").digest()).decode()
        )
        self.assertNotIn("hunter2", logged)

    def test_a_page_from_the_wrong_server_is_not_logged_whole(self):
        _, _, logged = self.poll_once(_ObsPeer.refuse_with_a_page, "ERROR")
        self.assertIn("404 Not Found", logged)
        self.assertLess(len(logged), 1000)
        self.assertNotIn("\x1b", logged)


if __name__ == "__main__":
    unittest.main()
