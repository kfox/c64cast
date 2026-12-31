"""`[color].hardware_palette`: the palette derivation in c64cast.video.palette,
the run's pusher in c64cast.hw.hardware_palette, the reset listeners it hangs
off Ultimate64API, and the config refusals around it."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from typing import Any, cast
from unittest import mock

import cv2
import numpy as np
import requests
from _fakes import mock_backend

from c64cast.app import config as cfgmod
from c64cast.app import scene_factory
from c64cast.app.config import Config, SceneCfg
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.hw import hardware_palette as hp
from c64cast.hw.api import Ultimate64API
from c64cast.hw.socket_dma import SocketDMAError
from c64cast.video import palette

# What the machine shows before the run: a custom .vpl, so a restore that
# fell back to the firmware's built-in table would not match it.
MACHINE = np.clip(np.asarray(palette.U64_PALETTE_BGR, dtype=np.int16) + 9, 0, 255).astype(np.uint8)
PINNED = list(palette.HARDWARE_PALETTE_PINNED)


def _mock_control() -> mock.Mock:
    """A HardwarePalette stand-in for an Ultimate."""
    control = mock.Mock(spec=hp.HardwarePalette)
    control.machine_palette = MACHINE.copy()
    control.channel_bits = hp.UltimatePaletteWriter.channel_bits
    control.load_time_s = hp.UltimatePaletteWriter.load_time_s
    control.ack_delay_s.side_effect = lambda cued: (
        hp.CUED_ANSWER_WAIT_S if cued else hp.uci.ACK_DELAY_S
    )
    control.follows_shots = hp.UltimatePaletteWriter.follows_shots
    control.frame_cue = hp.UltimatePaletteWriter.frame_cue
    control.goes_from_host = hp.UltimatePaletteWriter.goes_from_host
    return control


class PaletteSwapTestCase(unittest.TestCase):
    """Puts the process-wide palette back after each test."""

    def setUp(self):
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))


def _lab(bgr: np.ndarray) -> np.ndarray:
    u8 = np.clip(bgr, 0, 255).astype(np.uint8).reshape(-1, 1, 3)
    return cv2.cvtColor(u8, cv2.COLOR_BGR2LAB).reshape(-1, 3).astype(np.float32)


def _warm_image() -> np.ndarray:
    """A sunset-ish gradient: the gamut the machine's own table covers worst."""
    h, w = 100, 160
    y = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    x = np.linspace(0, 1, w, dtype=np.float32)[None, :]
    b = 40 + 60 * x * (1 - y)
    g = 60 + 120 * y * (1 - 0.5 * x)
    r = 160 + 90 * y
    return np.clip(np.stack(np.broadcast_arrays(b, g, r), axis=-1), 0, 255).astype(np.uint8)


class DeriveHardwarePaletteTest(PaletteSwapTestCase):
    def test_the_gray_axis_stays_the_machines_own(self):
        table = palette.derive_hardware_palette([_warm_image()], MACHINE)
        assert table is not None
        np.testing.assert_array_equal(table[PINNED], MACHINE[PINNED])

    def test_none_when_there_are_no_pixels(self):
        self.assertIsNone(palette.derive_hardware_palette([], MACHINE))

    def test_a_six_bit_machine_gets_only_colors_it_can_show(self):
        six_bit = np.rint(np.rint(MACHINE / 255 * 63) * 255 / 63).astype(np.uint8)
        table = palette.derive_hardware_palette([_warm_image()], six_bit, channel_bits=6)
        assert table is not None
        shown = {round(q * 255 / 63) for q in range(64)}
        self.assertLessEqual(set(np.unique(table).tolist()), shown)
        np.testing.assert_array_equal(table[PINNED], six_bit[PINNED])

    def test_the_same_source_always_gets_the_same_palette(self):
        a = palette.derive_hardware_palette([_warm_image()], MACHINE)
        b = palette.derive_hardware_palette([_warm_image()], MACHINE)
        np.testing.assert_array_equal(a, b)

    def test_fits_the_source_better_than_the_machines_table(self):
        img = _warm_image()
        flat = img.reshape(-1, 3).astype(np.float32)
        table = palette.derive_hardware_palette([img], MACHINE)
        assert table is not None

        def error(t: np.ndarray) -> float:
            palette.set_host_palette(t, name="t")
            idx = palette.quantize_flat_for(flat, perceptual=True)
            shown = np.asarray(t, dtype=np.float32)[idx]
            return float(np.linalg.norm(_lab(shown) - _lab(flat), axis=1).mean())

        self.assertLess(error(table), 0.6 * error(MACHINE))

    def test_a_color_lands_on_the_index_named_for_it(self):
        """One distinct color yields one cluster, which takes the free index
        nearest it; every other free index keeps the machine's color."""
        orange = np.zeros((20, 20, 3), dtype=np.uint8)
        orange[:] = (30, 95, 175)  # a brighter orange than the machine's own
        table = palette.derive_hardware_palette([orange], MACHINE)
        assert table is not None
        self.assertLessEqual(int(np.abs(table[8].astype(int) - (30, 95, 175)).max()), 3)
        others = [i for i in range(16) if i != 8]
        np.testing.assert_array_equal(table[others], MACHINE[others])

    def test_the_sampled_pixels_fit_the_palette_the_frames_do(self):
        sampler = palette.FrameSampler()
        for k in range(7):
            sampler.add(np.roll(_warm_image(), 13 * k, axis=1))
        pixels = sampler.pixels()
        self.assertLessEqual(pixels.shape[0], palette._FORCE_PALETTE_SAMPLE_CAP)
        np.testing.assert_array_equal(
            palette.derive_hardware_palette([pixels], MACHINE),
            palette.derive_hardware_palette(sampler.frames, MACHINE),
        )

    def test_gray_pixels_do_not_spend_a_free_index(self):
        img = np.zeros((20, 40, 3), dtype=np.uint8)
        img[:, :20] = (30, 95, 175)
        img[:, 20:] = MACHINE[12]
        table = palette.derive_hardware_palette([img], MACHINE)
        assert table is not None
        self.assertLessEqual(int(np.abs(table[8].astype(int) - (30, 95, 175)).max()), 3)
        others = [i for i in range(16) if i != 8]
        np.testing.assert_array_equal(table[others], MACHINE[others])

    def test_each_of_eleven_colors_takes_the_index_nearest_it(self):
        free = [i for i in range(16) if i not in PINNED]
        nudged = np.clip(MACHINE[free].astype(np.int16) + (4, -4, 4), 0, 255).astype(np.uint8)
        order = np.random.default_rng(7).permutation(len(free))
        img = np.repeat(nudged[order][None, :, :], 10, axis=0).repeat(10, axis=1)
        table = palette.derive_hardware_palette([img], MACHINE)
        assert table is not None
        self.assertLessEqual(int(np.abs(table[free].astype(int) - nudged.astype(int)).max()), 3)

    def test_a_black_frame_gets_the_machines_table(self):
        """Black is the machine's own color 0 on both built-in tables."""
        machine = np.asarray(palette.U64_PALETTE_BGR, dtype=np.uint8)
        black = np.zeros((20, 20, 3), dtype=np.uint8)
        table = palette.derive_hardware_palette([black], machine)
        assert table is not None
        np.testing.assert_array_equal(table, machine)

    def test_a_frame_of_only_the_machines_grays_gets_the_machines_table(self):
        img = np.repeat(MACHINE[PINNED][None, :, :], 8, axis=0).repeat(8, axis=1)
        table = palette.derive_hardware_palette([img], MACHINE)
        assert table is not None
        np.testing.assert_array_equal(table, MACHINE)

    def test_an_empty_frame_among_others_is_skipped(self):
        empty = np.zeros((0, 0, 3), dtype=np.uint8)
        a = palette.derive_hardware_palette([empty, _warm_image()], MACHINE)
        b = palette.derive_hardware_palette([_warm_image()], MACHINE)
        np.testing.assert_array_equal(a, b)
        self.assertIsNone(palette.derive_hardware_palette([empty], MACHINE))

    def test_only_the_sampled_pixels_are_converted(self):
        convert = palette._bgr_to_lab
        rows: list[int] = []

        def counting(flat):
            rows.append(flat.shape[0])
            return convert(flat)

        big = cv2.resize(_warm_image(), (500, 400))
        with mock.patch.object(palette, "_bgr_to_lab", side_effect=counting):
            samples = palette._sample_lab([big])
        self.assertLessEqual(max(rows), palette._FORCE_PALETTE_SAMPLE_CAP)
        self.assertLessEqual(samples.shape[0], palette._FORCE_PALETTE_SAMPLE_CAP)


class PaletteGenerationTest(PaletteSwapTestCase):
    def test_moves_when_the_colors_change_and_only_then(self):
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        before = palette.palette_generation()
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.assertEqual(palette.palette_generation(), before)
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        self.assertEqual(palette.palette_generation(), before + 1)

    def test_mhires_rebuilds_its_pairwise_table_on_a_swap(self):
        from c64cast.video.modes import MultiHiresDisplayMode

        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        mode = MultiHiresDisplayMode("grayscale")
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        mode.compose(np.zeros((200, 160, 3), dtype=np.uint8))
        fresh = palette.quantize_distances_for(palette.C64_PALETTE_BGR, perceptual=mode._perceptual)
        np.testing.assert_array_equal(mode._pal_pairwise, fresh)

    def test_the_inverse_pop_lut_is_dropped_on_a_swap(self):
        from c64cast.video.petscii_styles import InversePopStyle

        InversePopStyle._LUT_CACHE[True] = np.zeros(16, dtype=np.uint8)
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.assertEqual(InversePopStyle._LUT_CACHE, {})

    def _swap_to_a_reversed_palette(self) -> None:
        """A palette whose rows are reversed moves every gray's nearest slot."""
        palette.set_host_palette(palette.C64_PALETTE_BGR[::-1].copy(), name="reversed")

    def test_mhires_grayscale_slots_follow_a_swap_at_compose(self):
        from c64cast.video.modes import MultiHiresDisplayMode

        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        mode = MultiHiresDisplayMode("grayscale")
        assert mode._fixed_lut is not None
        stale = mode._fixed_lut.copy()
        self._swap_to_a_reversed_palette()
        mode.compose(np.zeros((200, 160, 3), dtype=np.uint8))
        fresh = MultiHiresDisplayMode("grayscale")
        assert fresh._fixed_lut is not None
        self.assertFalse(np.array_equal(fresh._fixed_lut, stale))
        np.testing.assert_array_equal(mode._fixed_lut, fresh._fixed_lut)

    def test_mhires_grayscale_slots_follow_a_swap_at_set_color_match(self):
        from c64cast.video.modes import MultiHiresDisplayMode

        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        mode = MultiHiresDisplayMode("grayscale")
        self._swap_to_a_reversed_palette()
        mode.set_color_match("perceptual")
        fresh = MultiHiresDisplayMode("grayscale", perceptual=True)
        np.testing.assert_array_equal(mode._fixed_lut, fresh._fixed_lut)


class QuantizerInputTest(unittest.TestCase):
    """`quantizer_input` is what the hardware palette is fitted to, so it has
    to be the shaping the mode's compose quantizes from."""

    BOOST = [1.2, 0.9, 1.1]

    def _image(self) -> np.ndarray:
        rng = np.random.default_rng(7)
        return rng.integers(0, 256, size=(16, 24, 3), dtype=np.uint8)

    def _expected(self, img: np.ndarray, mode, sat: float) -> np.ndarray:
        shaped = palette.boost_saturation(img, sat)
        shaped = palette.apply_hue_corrections(shaped, mode._shaping.stock[1])
        return np.clip(shaped.astype(np.float32) * mode._shaping.stock[0], 0, 255)

    def test_mcm_applies_its_palette_modes_saturation(self):
        from c64cast.video.modes import MCMDisplayMode
        from c64cast.video.modes.base import DEFAULT_SAT_FACTOR

        img = self._image()
        for palette_mode, sat in (("percell", DEFAULT_SAT_FACTOR), ("grayscale", 1.0)):
            with self.subTest(palette_mode=palette_mode):
                mode = MCMDisplayMode(palette_mode, channel_boost=self.BOOST, dark_tone_taper=False)
                np.testing.assert_allclose(
                    mode.quantizer_input(img), self._expected(img, mode, sat), atol=1e-3
                )

    def test_petscii_ignores_a_styles_own_saturation(self):
        from c64cast.video.modes import PETSCIIDisplayMode

        img = self._image()
        for style in ("default", "inverse_pop"):
            with self.subTest(style=style):
                mode = PETSCIIDisplayMode(style, channel_boost=self.BOOST)
                np.testing.assert_allclose(
                    mode.quantizer_input(img), self._expected(img, mode, 1.0), atol=1e-3
                )


class FittedPaletteShapingTest(unittest.TestCase):
    """Against a palette fitted to the source, only what [color] sets shapes
    the quantizer's input."""

    BAND = {"hue_lo_deg": 10, "hue_hi_deg": 40, "sat_thresh": 0, "val_thresh": 0, "sat_mult": 1.5}

    def _image(self) -> np.ndarray:
        rng = np.random.default_rng(11)
        return rng.integers(0, 256, size=(16, 24, 3), dtype=np.uint8)

    def _modes(self, **color):
        from c64cast.video.modes import MCMDisplayMode, MultiHiresDisplayMode, PETSCIIDisplayMode

        return (
            MCMDisplayMode("percell", dark_tone_taper=False, **color),
            MultiHiresDisplayMode("percell", dark_tone_taper=False, **color),
            PETSCIIDisplayMode("default", **color),
        )

    def _fit_host_palette(self) -> None:
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        palette.set_host_palette(before[0], name="source", fitted=True)

    def test_the_built_in_shaping_is_left_out(self):
        img = self._image()
        for mode in self._modes():
            with self.subTest(mode=type(mode).__name__):
                np.testing.assert_allclose(
                    mode.quantizer_input(img, fitted=True), img.astype(np.float32), atol=1e-3
                )
                self.assertFalse(np.allclose(mode.quantizer_input(img, fitted=False), img))

    def test_a_configured_boost_and_band_still_apply(self):
        img = self._image()
        bands = palette.parse_hue_corrections([self.BAND])
        expected = np.clip(
            palette.apply_hue_corrections(img, bands).astype(np.float32) * [1.2, 0.9, 1.1], 0, 255
        )
        self.assertFalse(np.array_equal(palette.apply_hue_corrections(img, bands), img))
        for mode in self._modes(channel_boost=[1.2, 0.9, 1.1], hue_corrections=[self.BAND]):
            with self.subTest(mode=type(mode).__name__):
                np.testing.assert_allclose(
                    mode.quantizer_input(img, fitted=True), expected, atol=1e-3
                )

    def test_unsaid_it_follows_the_palette_being_shown(self):
        img = self._image()
        modes = self._modes()
        stock = [m.quantizer_input(img) for m in modes]
        self._fit_host_palette()
        for mode, before in zip(modes, stock, strict=True):
            with self.subTest(mode=type(mode).__name__):
                np.testing.assert_allclose(
                    mode.quantizer_input(img), mode.quantizer_input(img, fitted=True)
                )
                self.assertFalse(np.allclose(mode.quantizer_input(img), before))

    def test_petscii_styles_get_the_fitted_shaping_too(self):
        from c64cast.video.modes import PETSCIIDisplayMode

        mode = PETSCIIDisplayMode("default")
        mode.frame_target_size = (40, 25)
        style = mock.MagicMock()
        style.compose.return_value = (np.zeros((25, 40), np.uint8),) * 2
        mode._style = style
        self._fit_host_palette()
        mode.compose(self._image())
        boost, bands = style.compose.call_args.args[1:3]
        np.testing.assert_allclose(boost, (1.0, 1.0, 1.0))
        self.assertEqual(bands, ())


class _FakeApi:
    """The parts of Ultimate64API the pusher touches."""

    hardware_palette: object = None

    def __init__(self) -> None:
        self.listeners: list = []

    def add_reset_listener(self, callback) -> None:
        self.listeners.append(callback)

    def remove_reset_listener(self, callback) -> None:
        if callback in self.listeners:
            self.listeners.remove(callback)


def _rgb(table_bgr: np.ndarray) -> list[tuple[int, int, int]]:
    return [(int(r), int(g), int(b)) for b, g, r in table_bgr]


class HardwarePaletteTest(PaletteSwapTestCase):
    def setUp(self):
        super().setUp()
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.api = _FakeApi()
        self.pushes: list[list[tuple[int, int, int]]] = []
        self.answers: list[bool] = []
        patcher = mock.patch.object(hp.uci, "set_palette_rgb", side_effect=self._set)
        patcher.start()
        self.addCleanup(patcher.stop)
        api = cast(Ultimate64API, self.api)
        self.control = hp.HardwarePalette(api, hp.UltimatePaletteWriter(api), MACHINE)
        self.api.hardware_palette = self.control
        self.api.add_reset_listener(self.control.after_reset)
        self.scene_table = MACHINE.copy()
        self.scene_table[8] = (30, 95, 175)

    def _set(self, api, rgb) -> bool:
        self.pushes.append(list(rgb))
        return self.answers.pop(0) if self.answers else True

    def _show(self) -> bool:
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            return self.control.show(self.scene_table, "scene")

    def test_show_pushes_the_table_and_points_the_quantizer_at_it(self):
        self.assertTrue(self._show())
        self.assertEqual(self.pushes, [_rgb(self.scene_table)])
        np.testing.assert_array_equal(palette.C64_PALETTE_BGR, self.scene_table)
        self.assertTrue(palette.host_palette_is_fitted())

    def test_showing_the_same_table_again_does_not_push(self):
        self._show()
        self.assertTrue(self.control.show(self.scene_table, "scene"))
        self.assertEqual(len(self.pushes), 1)

    def test_show_machine_pushes_the_snapshot_and_restores_the_base(self):
        self._show()
        self.control.show_machine()
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))
        np.testing.assert_array_equal(
            palette.C64_PALETTE_BGR, np.asarray(palette.C64_WIKI_PALETTE_BGR, dtype=np.float32)
        )
        self.assertEqual(palette.active_host_palette_name(), "c64-wiki")
        self.assertFalse(palette.host_palette_is_fitted())

    def test_show_machine_with_nothing_shown_does_not_push(self):
        self.control.show_machine()
        self.assertEqual(self.pushes, [])

    def test_a_reset_re_pushes_what_the_scene_shows(self):
        self._show()
        self.api.listeners[0]()
        self.assertEqual(self.pushes, [_rgb(self.scene_table)] * 2)

    def test_release_points_the_quantizer_back_and_pushes_nothing(self):
        self._show()
        self.control.release()
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(palette.active_host_palette_name(), "c64-wiki")

    def test_the_same_table_after_a_release_does_not_push(self):
        """A looping clip or a playlist lap sets the same scene up again."""
        self._show()
        self.control.release()
        self.assertTrue(self.control.show(self.scene_table, "scene"))
        self.assertEqual(len(self.pushes), 1)
        np.testing.assert_array_equal(palette.C64_PALETTE_BGR, self.scene_table)

    def test_show_machine_after_a_release_pushes_the_snapshot(self):
        self._show()
        self.control.release()
        self.control.show_machine()
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))

    def test_a_reset_after_a_release_leaves_the_machine_on_its_own(self):
        self._show()
        self.control.release()
        self.api.listeners[0]()
        self.control.show_machine()
        self.control.restore()
        self.assertEqual(len(self.pushes), 1)

    def test_after_a_reset_the_same_table_is_pushed_again(self):
        self._show()
        self.control.release()
        self.api.listeners[0]()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.assertTrue(self.control.show(self.scene_table, "scene"))
        self.assertEqual(self.pushes, [_rgb(self.scene_table)] * 2)

    def test_restore_after_a_release_pushes_the_snapshot(self):
        self._show()
        self.control.release()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.control.restore()
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))

    def test_a_reset_with_nothing_shown_does_not_push(self):
        self.api.listeners[0]()
        self.assertEqual(self.pushes, [])

    def test_a_reset_after_the_scene_ended_does_not_push(self):
        self._show()
        self.control.show_machine()
        self.api.listeners[0]()
        self.assertEqual(len(self.pushes), 2)

    def test_a_re_push_that_fails_after_a_reset_turns_pushing_off(self):
        self._show()
        self.answers = [False, False]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.api.listeners[0]()
        self.assertIn("re-push after a C64 reset", logs.output[0])
        self.assertEqual(palette.active_host_palette_name(), "c64-wiki")
        self.assertFalse(self.control.show(self.scene_table, "scene"))

    def test_restore_pushes_the_snapshot_never_the_built_in_table(self):
        """RESET_PALETTE would load the firmware's default table, which on a
        machine running a .vpl is not what it was showing."""
        self._show()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.control.restore()
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))
        self.assertEqual(self.api.listeners, [])
        self.assertIsNone(self.api.hardware_palette)
        self.assertEqual(palette.active_host_palette_name(), "c64-wiki")

    def test_restore_after_a_reset_still_pushes_when_a_scene_was_showing(self):
        self._show()
        self.api.listeners[0]()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.control.restore()
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))

    def test_restore_with_nothing_pushed_does_nothing(self):
        self.control.restore()
        self.assertEqual(self.pushes, [])

    def test_a_push_that_fails_once_is_retried(self):
        self.answers = [False, True]
        self.assertTrue(self._show())
        self.assertEqual(len(self.pushes), 2)

    def test_a_push_that_fails_twice_turns_pushing_off(self):
        self.answers = [False, False]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.assertFalse(self.control.show(self.scene_table, "scene"))
        self.assertIn("rest of the run", logs.output[0])
        self.assertEqual(palette.active_host_palette_name(), "c64-wiki")
        self.assertFalse(self.control.show(self.scene_table, "scene"))
        self.api.listeners[0]()
        self.assertEqual(self.pushes, [_rgb(self.scene_table)] * 2 + [_rgb(MACHINE)])

    def test_a_failed_push_puts_back_the_table_an_earlier_scene_left(self):
        """A scene's teardown leaves its table on the machine, so a failed push
        by the next scene would otherwise strand it there for the rest of the
        run while the quantizer aims at the base palette."""
        self._show()
        self.control.release()
        other = self.scene_table.copy()
        other[2] = (10, 10, 200)
        self.answers = [False, False]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            self.assertFalse(self.control.show(other, "next"))
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))
        self.control.show_machine()
        self.control.restore()
        self.assertEqual(len(self.pushes), 4)

    def test_restore_still_tries_after_a_failed_push(self):
        """The machine's answer to the failed push was lost, not necessarily
        the push itself."""
        # The scene's push and the put-back after it both fail.
        self.answers = [False] * 4
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            self.control.show(self.scene_table, "scene")
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.control.restore()
        self.assertEqual(len(self.pushes), 5)
        self.assertEqual(self.pushes[-1], _rgb(MACHINE))

    def test_a_restore_that_fails_says_so(self):
        self._show()
        self.answers = [False, False]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.control.restore()
        self.assertIn("could not put", logs.output[0])


def _cfg(*scenes: SceneCfg, source: bool = True) -> Config:
    cfg = Config()
    cfg.color.hardware_palette = "source" if source else "off"
    cfg.scenes = list(scenes)
    return cfg


def _u64() -> mock.MagicMock:
    api = mock.MagicMock(spec=Ultimate64API)
    api.profile = mock.Mock(supports_system_mode=True)
    api.hardware_palette = None
    return api


class ProvisionTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("c64cast.hw.hw_provision.read_active_palette")
        self.read = patcher.start()
        self.addCleanup(patcher.stop)
        self.read.return_value = tuple(map(tuple, MACHINE))

    def test_nothing_happens_when_no_scene_asks(self):
        cfg = _cfg(SceneCfg(type="video"), source=False)
        self.assertIsNone(hp.provision_hardware_palette(_u64(), cfg, is_ensemble=False))
        self.read.assert_not_called()

    def test_a_scene_type_that_cannot_push_does_not_count(self):
        cfg = _cfg(SceneCfg(type="webcam"))
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO") as logs:
            self.assertIsNone(hp.provision_hardware_palette(_u64(), cfg, is_ensemble=False))
        self.assertIn("webcam", logs.output[0])
        self.read.assert_not_called()

    def test_a_scene_override_asks_on_its_own(self):
        cfg = _cfg(SceneCfg(type="slideshow", color={"hardware_palette": "source"}), source=False)
        api = _u64()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            control = hp.provision_hardware_palette(api, cfg, is_ensemble=False)
        self.assertIsNotNone(control)

    def test_a_clip_override_asks_on_its_own(self):
        cfg = _cfg(source=False)
        cfg.performance.clips = [
            {"slot": 1, "type": "video", "file": "a.mp4", "color": {"hardware_palette": "source"}}
        ]
        self.assertEqual(hp.wanting_scene_types(cfg), ["video"])
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            control = hp.provision_hardware_palette(_u64(), cfg, is_ensemble=False)
        self.assertIsNotNone(control)

    def test_installs_the_pusher_and_its_reset_listener(self):
        api = _u64()
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            control = hp.provision_hardware_palette(
                api, _cfg(SceneCfg(type="video")), is_ensemble=False
            )
        assert control is not None
        self.assertIs(api.hardware_palette, control)
        api.add_reset_listener.assert_called_once_with(control.after_reset)
        np.testing.assert_array_equal(control.machine_palette, MACHINE)

    def test_firmware_without_the_command_falls_back_with_a_warning(self):
        """C64U 1.1.0 and pre-3.15a firmware answer 21,UNKNOWN COMMAND, which
        the read reports as None."""
        self.read.return_value = None
        api = _u64()
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            control = hp.provision_hardware_palette(
                api, _cfg(SceneCfg(type="video")), is_ensemble=False
            )
        self.assertIsNone(control)
        self.assertIn("did not answer", logs.output[0])
        self.assertEqual(self.read.call_count, 2)
        api.add_reset_listener.assert_not_called()

    def test_a_read_that_fails_once_is_retried(self):
        self.read.side_effect = [None, tuple(map(tuple, MACHINE))]
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            control = hp.provision_hardware_palette(
                _u64(), _cfg(SceneCfg(type="video")), is_ensemble=False
            )
        self.assertIsNotNone(control)

    def _assert_skipped(self, api, cfg, *, is_ensemble=False, reason: str) -> None:
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.assertIsNone(hp.provision_hardware_palette(api, cfg, is_ensemble=is_ensemble))
        self.assertIn(reason, logs.output[0])
        self.read.assert_not_called()

    def test_skipped_on_a_machine_that_is_not_an_ultimate_64(self):
        self._assert_skipped(object(), _cfg(SceneCfg(type="video")), reason="Ultimate 64")
        api = _u64()
        api.profile.supports_system_mode = False
        self._assert_skipped(api, _cfg(SceneCfg(type="video")), reason="Ultimate 64")

    def test_skipped_under_skip_probe(self):
        cfg = _cfg(SceneCfg(type="video"))
        cfg.debug.skip_probe = True
        self._assert_skipped(_u64(), cfg, reason="--skip-probe")

    def test_skipped_in_an_ensemble(self):
        self._assert_skipped(
            _u64(), _cfg(SceneCfg(type="video")), is_ensemble=True, reason="ensemble"
        )


class _FakeWriter:
    """A `PaletteWriter` for a machine other than an Ultimate."""

    device = "the test machine"
    channel_bits = 6
    load_time_s = 0.02
    frame_cue = 0x01
    goes_from_host = True
    unreadable = "the test machine did not answer"

    def __init__(self, machine: np.ndarray | None) -> None:
        self.machine = machine
        self.pushes: list[np.ndarray] = []
        self.answers: list[bool] = []
        self.watched: list = []

    def read_machine(self) -> np.ndarray | None:
        return self.machine

    def watch_resets(self, callback) -> None:
        self.watched.append(callback)

    def unwatch_resets(self, callback) -> None:
        self.watched.remove(callback)

    def push(self, table_bgr: np.ndarray) -> bool:
        self.pushes.append(np.asarray(table_bgr).copy())
        return self.answers.pop(0) if self.answers else True

    def load(self, table_bgr, stop) -> bool:
        return True

    def ack_delay_s(self, cued: bool) -> float:
        return 0.0

    def go(self, cued: bool) -> None:
        pass

    def ack(self, cued: bool) -> None:
        pass

    def abort(self, cued: bool) -> None:
        pass


class PaletteWriterTest(PaletteSwapTestCase):
    """The controller and provisioning drive any machine through its writer."""

    def setUp(self):
        super().setUp()
        self.writer = _FakeWriter(MACHINE.copy())
        self.api = mock_backend()
        self.api.hardware_palette = None
        patcher = mock.patch.object(hp, "_writer_for", return_value=self.writer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _provision(self) -> hp.HardwarePalette | None:
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            return hp.provision_hardware_palette(
                self.api, _cfg(SceneCfg(type="video")), is_ensemble=False
            )

    def test_provisioning_installs_a_controller_for_the_writers_machine(self):
        control = self._provision()
        assert control is not None
        self.assertIs(self.api.hardware_palette, control)
        self.assertEqual(self.writer.watched, [control.after_reset])
        self.assertEqual(control.channel_bits, 6)
        np.testing.assert_array_equal(control.machine_palette, MACHINE)

    def test_a_machine_that_cannot_be_read_names_the_writers_reason(self):
        self.writer.machine = None
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.assertIsNone(
                hp.provision_hardware_palette(
                    self.api, _cfg(SceneCfg(type="video")), is_ensemble=False
                )
            )
        self.assertIn("the test machine did not answer", logs.output[0])

    def test_pushes_go_through_the_writer_and_a_failure_names_its_machine(self):
        control = self._provision()
        assert control is not None
        table = MACHINE.copy()
        table[8] = (30, 95, 175)
        self.writer.answers = [False]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs:
            self.assertFalse(control.show(table, "scene"))
        np.testing.assert_array_equal(self.writer.pushes[0], table)
        self.assertIn("showing the test machine's own palette", logs.output[-1])

    def test_restore_stops_watching_resets(self):
        control = self._provision()
        assert control is not None
        control.restore()
        self.assertEqual(self.writer.watched, [])
        self.assertIsNone(self.api.hardware_palette)


class AutoTest(unittest.TestCase):
    """ "auto" is a default nobody asked for: it never warns or refuses."""

    def setUp(self):
        patcher = mock.patch("c64cast.hw.hw_provision.read_active_palette")
        self.read = patcher.start()
        self.addCleanup(patcher.stop)
        self.read.return_value = tuple(map(tuple, MACHINE))

    def _cfg(self, *scenes: SceneCfg) -> Config:
        cfg = Config()
        cfg.color.hardware_palette = "auto"
        cfg.scenes = list(scenes)
        return cfg

    def _assert_quiet_skip(self, api, cfg, reason: str) -> None:
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO") as logs:
            self.assertIsNone(hp.provision_hardware_palette(api, cfg, is_ensemble=False))
        self.assertEqual([r.levelname for r in logs.records], ["INFO"])
        self.assertIn(reason, logs.output[0])

    def test_pushes_where_it_can(self):
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            control = hp.provision_hardware_palette(
                _u64(), self._cfg(SceneCfg(type="video")), is_ensemble=False
            )
        self.assertIsNotNone(control)

    def test_another_machine_is_an_info_line(self):
        self._assert_quiet_skip(object(), self._cfg(SceneCfg(type="video")), "Ultimate 64")

    def test_firmware_without_the_command_is_an_info_line(self):
        self.read.return_value = None
        self._assert_quiet_skip(_u64(), self._cfg(SceneCfg(type="video")), "did not answer")

    def test_a_named_source_scene_still_gets_the_warning(self):
        cfg = self._cfg(
            SceneCfg(type="video"), SceneCfg(type="slideshow", color={"hardware_palette": "source"})
        )
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            hp.provision_hardware_palette(object(), cfg, is_ensemble=False)

    def test_scene_types_that_cannot_push_go_unmentioned(self):
        with self.assertNoLogs("c64cast.hw.hardware_palette", level="INFO"):
            self.assertIsNone(
                hp.provision_hardware_palette(
                    _u64(), self._cfg(SceneCfg(type="waveform")), is_ensemble=False
                )
            )

    def test_yields_to_force_palette_and_flicker_tolerance(self):
        for field, value in (("force_palette", True), ("flicker_tolerance", "subtle")):
            with self.subTest(field):
                cfg = self._cfg(SceneCfg(type="video"))
                setattr(cfg.color, field, value)
                scene_factory.validate_hardware_palette_cfg(cfg)
                self.assertEqual(hp.wanting_scene_types(cfg), [])


class ConfigRefusalTest(unittest.TestCase):
    def test_a_bad_value_is_refused(self):
        cfg = Config()
        cfg.color.hardware_palette = "sauce"
        with self.assertRaises(cfgmod.ConfigError):
            scene_factory.validate_hardware_palette_cfg(cfg)

    def test_refused_alongside_force_palette(self):
        cfg = _cfg()
        cfg.color.force_palette = True
        with self.assertRaisesRegex(cfgmod.ConfigError, "force_palette"):
            scene_factory.validate_hardware_palette_cfg(cfg)

    def test_refused_alongside_flicker_blending(self):
        cfg = Config()
        cfg.scenes = [
            SceneCfg(
                type="video", color={"hardware_palette": "source", "flicker_tolerance": "clean"}
            )
        ]
        with self.assertRaisesRegex(cfgmod.ConfigError, r"\[\[scenes\]\]\[0\].*flicker"):
            scene_factory.validate_hardware_palette_cfg(cfg)

    def test_a_clip_override_alongside_force_palette_is_refused(self):
        cfg = Config()
        cfg.performance.clips = [
            {
                "slot": 1,
                "type": "video",
                "color": {"hardware_palette": "source", "force_palette": True},
            }
        ]
        with self.assertRaisesRegex(
            cfgmod.ConfigError, r"\[\[performance\.clips\]\]\[0\].*force_palette"
        ):
            scene_factory.validate_hardware_palette_cfg(cfg)

    def test_a_clip_override_alongside_flicker_blending_is_refused(self):
        cfg = Config()
        cfg.performance.clips = [
            {
                "slot": 1,
                "type": "video",
                "color": {"hardware_palette": "source", "flicker_tolerance": "clean"},
            }
        ]
        with self.assertRaisesRegex(
            cfgmod.ConfigError, r"\[\[performance\.clips\]\]\[0\].*flicker"
        ):
            scene_factory.validate_hardware_palette_cfg(cfg)

    def test_a_clip_whose_spec_does_not_build_is_left_to_build_time(self):
        cfg = Config()
        cfg.performance.clips = [{"slot": 1, "type": "video", "no_such_key": 1}]
        with mock.patch.object(cfgmod, "clip_scene_cfg", side_effect=ValueError("bad clip")):
            self.assertEqual(
                [label for label, _ in scene_factory.effective_colors(cfg)], ["[color]"]
            )

    def test_source_on_its_own_passes_and_is_run_by_the_session(self):
        scene_factory.validate_hardware_palette_cfg(_cfg(SceneCfg(type="video")))
        self.assertIn(
            scene_factory.validate_hardware_palette_cfg, scene_factory.PER_SYSTEM_VALIDATORS
        )


class SlideshowPushTest(unittest.TestCase):
    """The slideshow pushes per image, while it is the scene on screen."""

    def setUp(self):
        from c64cast.app.config import ColorCfg
        from c64cast.scenes.scenes import SlideshowScene

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        for name, color in (("a.png", (30, 95, 175)), ("b.png", (200, 60, 40))):
            img = np.zeros((40, 64, 3), dtype=np.uint8)
            img[:] = color
            cv2.imwrite(os.path.join(tmp.name, name), img)
        self.control = _mock_control()
        api = mock_backend()
        api.hardware_palette = self.control
        mode = mock.MagicMock()
        mode.quantizer_input.side_effect = lambda img, fitted=None: img
        mode.frame_target_size = (160, 200)
        self.mode = mode
        self.scene = SlideshowScene(
            api, mode, tmp.name, color=ColorCfg(hardware_palette="source", auto_fit=False)
        )

    def test_the_up_next_pick_does_not_push(self):
        self.scene.prepare_next()
        self.control.show.assert_not_called()

    def test_setup_pushes_and_each_new_image_pushes_again(self):
        self.assertTrue(self.scene.pushes_hardware_palette)
        self.scene.prepare_next()
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        self.assertEqual(self.control.show.call_count, 1)
        self.scene._image_start -= self.scene.image_duration_s
        with mock.patch("c64cast.scenes.scenes._render_with_overlays"):
            self.scene.process_frame(self.scene._image_start + self.scene.image_duration_s)
        self.assertEqual(self.control.show.call_count, 2)
        first, second = (c.args[0] for c in self.control.show.call_args_list)
        self.assertFalse(np.array_equal(first, second))

    def test_a_slides_colors_change_while_the_screen_is_black(self):
        order = []
        self.control.show.side_effect = lambda *_: order.append("push") or True
        self.scene.fade_duration_s = 0.4
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        order.clear()
        first = self.scene._current_path

        def draw(*_args, **_kwargs):
            slide = "old" if self.scene._current_path == first else "new"
            order.append((slide, round(self.mode.fade_alpha, 2)))

        due = self.scene._image_start + self.scene.image_duration_s
        with mock.patch("c64cast.scenes.scenes._render_with_overlays", side_effect=draw):
            for since_due in (-0.1, 0.1, 0.3, 0.5):
                self.scene.process_frame(due + since_due)
            shown = self.scene._image_start
            for since_shown in (0.1, 0.4, 1.0):
                self.scene.process_frame(shown + since_shown)
        self.assertEqual(
            order,
            [
                ("old", 1.0),
                ("old", 0.75),
                ("old", 0.25),
                ("old", 0.0),
                "push",
                ("new", 0.0),
                ("new", 0.25),
                ("new", 1.0),
                ("new", 1.0),
            ],
        )

    def test_with_fades_off_the_screen_still_goes_black_for_the_push(self):
        alphas = []
        self.control.show.side_effect = lambda *_: alphas.append("push") or True
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        alphas.clear()
        with mock.patch(
            "c64cast.scenes.scenes._render_with_overlays",
            side_effect=lambda *_, **__: alphas.append(self.mode.fade_alpha),
        ):
            self._next_slide()
        self.assertEqual(alphas, [0.0, "push", 1.0])

    def test_a_folder_of_one_picture_does_not_fade_to_itself(self):
        os.remove(os.path.join(self.tmp, "b.png"))
        self.mode.fade_alpha = 1.0
        self.scene.fade_duration_s = 0.4
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        alphas = []
        with mock.patch(
            "c64cast.scenes.scenes._render_with_overlays",
            side_effect=lambda *_, **__: alphas.append(self.mode.fade_alpha),
        ):
            self.scene.process_frame(
                self.scene._image_start
                + self.scene.image_duration_s
                + self.scene.fade_duration_s / 2
            )
        self.assertEqual(alphas, [1.0])

    def _on_a_kawari(self):
        self.control.follows_shots = True
        self.control.goes_from_host = False
        self.control.frame_cue = hp.KawariPaletteWriter.frame_cue
        self.control.ack_delay_s.side_effect = lambda cued: 0.0
        self.mode.cues_palette_changes = True

    def _next_slide(self):
        self.scene._image_start -= self.scene.image_duration_s
        self.scene.process_frame(self.scene._image_start + self.scene.image_duration_s)

    def test_on_a_kawari_a_slides_colors_wait_for_its_picture(self):
        self._on_a_kawari()
        order = []
        self.control.load.side_effect = lambda *_: order.append("load") or True
        self.control.adopt.side_effect = lambda *_: order.append("adopt") or True
        self.mode.cue_palette_change.side_effect = lambda cue: order.append("cue")
        self.control.go.side_effect = lambda cued: order.append("go")
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        with mock.patch(
            "c64cast.scenes.scenes._render_with_overlays",
            side_effect=lambda *_, **__: order.append("render"),
        ):
            self._next_slide()
        self.assertEqual(order, ["load", "adopt", "cue", "render", "go"])
        self.mode.cue_palette_change.assert_called_once_with(hp.KawariPaletteWriter.frame_cue)
        self.assertEqual(self.control.show.call_count, 1)

    def test_a_slide_whose_colors_do_not_load_is_pushed_outright_from_then_on(self):
        self._on_a_kawari()
        self.control.load.return_value = False
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        with (
            mock.patch("c64cast.scenes.scenes._render_with_overlays"),
            mock.patch("c64cast.scenes.scenes.SLIDE_PALETTE_WAIT_S", 0.2),
        ):
            self._next_slide()
            self._next_slide()
        self.assertIsNone(self.scene._slide_pusher)
        self.assertEqual(self.control.load.call_count, 1)
        self.assertEqual(self.control.show.call_count, 3)

    def test_the_slide_whose_colors_do_not_load_fades_in_without_a_flash(self):
        self._on_a_kawari()
        self.control.load.return_value = False
        self.mode.fade_alpha = 1.0
        self.scene.fade_duration_s = 0.4
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        alphas = []
        with (
            mock.patch(
                "c64cast.scenes.scenes._render_with_overlays",
                side_effect=lambda *_, **__: alphas.append(self.mode.fade_alpha),
            ),
            mock.patch("c64cast.scenes.scenes.SLIDE_PALETTE_WAIT_S", 0.2),
        ):
            self._next_slide()
            self.scene.process_frame(self.scene._image_start + 0.1)
        self.assertEqual([round(a, 2) for a in alphas], [0.0, 0.25])

    def test_loading_a_slides_colors_does_not_use_up_its_time(self):
        self._on_a_kawari()
        loaded_at = []
        self.control.load.side_effect = lambda *_: loaded_at.append(time.time()) or True
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        with mock.patch("c64cast.scenes.scenes._render_with_overlays"):
            self._next_slide()
        self.assertGreaterEqual(self.scene._image_start, loaded_at[0])

    def test_a_kawari_that_cannot_cue_a_change_gets_plain_pushes(self):
        for owner, attribute in (
            (self.control, "follows_shots"),
            (self.mode, "cues_palette_changes"),
        ):
            with self.subTest(lacking=attribute):
                self._on_a_kawari()
                setattr(owner, attribute, False)
                self.control.show.reset_mock()
                self.scene.setup()
                try:
                    with mock.patch("c64cast.scenes.scenes._render_with_overlays"):
                        self._next_slide()
                finally:
                    self.scene.teardown()
                self.control.load.assert_not_called()
                self.assertEqual(self.control.show.call_count, 2)

    def test_teardown_releases_the_palette_without_pushing(self):
        self.scene.setup()
        self.scene.teardown()
        self.control.release.assert_called_once()
        self.control.show_machine.assert_not_called()

    def test_the_push_does_not_come_out_of_any_slides_time(self):
        clock = [1000.0]

        def push(*_args):
            clock[0] += 0.5
            return True

        self.control.show.side_effect = push
        fake_time = mock.Mock()
        fake_time.time.side_effect = lambda: clock[0]
        with mock.patch("c64cast.scenes.scenes.time", fake_time):
            self.scene.setup()
            self.addCleanup(self.scene.teardown)
            self.assertEqual(self.scene._image_start, clock[0])
            clock[0] += self.scene.image_duration_s
            with mock.patch("c64cast.scenes.scenes._render_with_overlays"):
                self.scene.process_frame(clock[0])
        self.assertEqual(self.control.show.call_count, 2)
        self.assertEqual(self.scene._image_start, clock[0])

    def test_a_large_slide_is_fitted_from_a_downscaled_copy(self):
        big = np.zeros((900, 1400, 3), dtype=np.uint8)
        big[:] = (30, 95, 175)
        path = os.path.join(self.tmp, "c.png")
        cv2.imwrite(path, big)
        self.scene._current_picture = big
        self.scene._hw_palette = self.control
        self.scene._push_slide_palette()
        widths = [c.args[0].shape[1] for c in self.mode.quantizer_input.call_args_list]
        self.assertTrue(widths)
        self.assertLessEqual(max(widths), palette._FORCE_PALETTE_SCAN_WIDTH)

    def test_off_never_touches_the_pusher(self):
        self.scene._color.hardware_palette = "off"
        self.scene.setup()
        self.scene.teardown()
        self.control.show.assert_not_called()
        self.control.release.assert_not_called()
        self.assertFalse(self.scene.pushes_hardware_palette)

    def test_auto_pushes_as_source_does(self):
        self.scene._color.hardware_palette = "auto"
        self.assertTrue(self.scene.pushes_hardware_palette)
        self.scene.setup()
        self.addCleanup(self.scene.teardown)
        self.control.show.assert_called_once()

    def test_auto_beside_flicker_tolerance_never_touches_the_pusher(self):
        self.scene._color.hardware_palette = "auto"
        self.scene._color.flicker_tolerance = "subtle"
        self.scene.setup()
        self.scene.teardown()
        self.control.show.assert_not_called()
        self.assertFalse(self.scene.pushes_hardware_palette)


class PushSourcePaletteTest(unittest.TestCase):
    def test_a_source_with_no_pixels_puts_the_machines_palette_back(self):
        """A pre-scan that sampled nothing leaves nothing to fit."""
        from c64cast.scenes.scenes import _push_source_palette

        control = _mock_control()
        scene = mock.MagicMock()
        _push_source_palette(scene, control, [])
        control.show_machine.assert_called_once_with()
        control.show.assert_not_called()

    def test_the_table_is_fitted_to_the_bits_its_machine_shows(self):
        from c64cast.scenes.scenes import _push_source_palette

        control = _mock_control()
        control.channel_bits = 6
        scene = mock.MagicMock()
        scene.display_mode.quantizer_input.side_effect = lambda img, fitted=None: img
        _push_source_palette(scene, control, [_warm_image()])
        table = control.show.call_args.args[0]
        shown = {round(q * 255 / 63) for q in range(64)}
        self.assertLessEqual(set(np.unique(table).tolist()), shown)


class VideoPushTest(unittest.TestCase):
    """A video fits its palette from the pre-scan, after the fit is installed."""

    def setUp(self):
        from c64cast.app.config import ColorCfg
        from c64cast.scenes.scenes import VideoScene

        self.control = _mock_control()
        api = mock_backend()
        api.hardware_palette = self.control
        self.mode = mock.MagicMock()
        self.mode.quantizer_input.side_effect = lambda img, fitted=None: img
        self.scene = VideoScene(
            api=api,
            audio=None,
            display_mode=self.mode,
            file="https://stub.invalid/clip.mp4",
            color=ColorCfg(hardware_palette="source", hardware_palette_shots=False),
            setup_progress=False,
        )
        self.fit = object()
        patches = {
            "ensure_pyav": mock.patch("c64cast.scenes.scenes.ensure_pyav", return_value=True),
            "source": mock.patch("c64cast.scenes.scenes.AVFileSource"),
            "prescan": mock.patch(
                "c64cast.scenes.scenes.prescan_source_color", side_effect=self._prescan
            ),
        }
        started = {name: p.start() for name, p in patches.items()}
        for p in patches.values():
            self.addCleanup(p.stop)
        self.prescan = started["prescan"]

    def _prescan(self, path, **kw):
        kw["frames"].add(_warm_image())
        # The palette is fitted to frames shaped with this fit, so it has to
        # be installed before the push.
        self.mode.quantizer_input.side_effect = self._shaped
        return self.fit, None

    def _shaped(self, img, fitted=None):
        self.assertIs(self.mode.set_color_fit.call_args.args[0], self.fit)
        self.assertIs(fitted, True)
        return img

    def test_setup_pre_scans_and_pushes_the_fitted_palette(self):
        self.scene.setup()
        self.assertIsNotNone(self.prescan.call_args.kwargs["frames"])
        self.control.show.assert_called_once()
        table = self.control.show.call_args.args[0]
        np.testing.assert_array_equal(table[PINNED], MACHINE[PINNED])

    def test_teardown_releases_the_palette_without_pushing(self):
        self.scene.setup()
        self.scene.teardown()
        self.control.release.assert_called_once()
        self.control.show_machine.assert_not_called()

    def test_the_setup_bar_has_room_left_for_the_pre_scan(self):
        self.assertIn("prescan", dict(self.scene._setup_segments()))
        self.scene._color.hardware_palette = "off"
        self.assertNotIn("prescan", dict(self.scene._setup_segments()))

    def test_the_setup_bar_moves_through_the_steps_after_the_scans(self):
        shown = [0.0]
        moved: dict[str, float] = {}

        def slow(step):
            def run(*_args, **_kw):
                before = shown[-1]
                time.sleep(0.35)
                moved[step] = shown[-1] - before
                self.assertLess(shown[-1], 1.0, step)

            return run

        def start_shot_pushes(_control):
            self.scene._shot_pusher = mock.MagicMock()
            self.scene._shot_pusher.wait_loaded.side_effect = slow("first shot")

        sampler = mock.MagicMock(spec=UltimateAudioSampler, effective_rate=44100.0)
        sampler.start.side_effect = slow("sampler start")
        self.scene.audio = sampler
        self.scene._color.hardware_palette_shots = True
        self.scene._setup_progress = True
        self.control.show.side_effect = slow("palette")
        bar = mock.MagicMock()
        bar.show.side_effect = shown.append
        with (
            mock.patch("c64cast.scenes.scenes.make_setup_bar", return_value=bar),
            mock.patch.object(self.scene, "_start_shot_pushes", start_shot_pushes),
        ):
            self.scene.setup()
        self.assertEqual(set(moved), {"palette", "sampler start", "first shot"})
        for step, distance in moved.items():
            self.assertGreater(distance, 0.01, step)
        self.assertEqual(shown, sorted(shown))
        self.assertEqual(shown[-1], 1.0)

    def test_auto_pre_scans_and_pushes_as_source_does(self):
        self.scene._color.hardware_palette = "auto"
        self.assertTrue(self.scene.pushes_hardware_palette)
        self.scene.setup()
        self.assertIsNotNone(self.prescan.call_args.kwargs["frames"])
        self.control.show.assert_called_once()

    def test_setting_the_same_video_up_again_does_not_pre_scan_again(self):
        self.assertTrue(self.scene.pushes_hardware_palette)
        self.scene.setup()
        self.scene.teardown()
        self.scene.setup()
        self.assertEqual(self.prescan.call_count, 1)
        self.assertEqual(self.control.show.call_count, 2)
        first, second = (c.args[0] for c in self.control.show.call_args_list)
        np.testing.assert_array_equal(first, second)
        self.assertIs(self.mode.set_color_fit.call_args.args[0], self.fit)

    def test_the_kept_pre_scan_is_a_pixel_sample_not_the_frames(self):
        self.scene.setup()
        kept = self.scene._hw_prescan
        assert kept is not None
        self.assertEqual(len(kept.frames), 1)
        self.assertEqual(kept.frames[0].shape[1:], (1, 3))
        self.assertLessEqual(kept.frames[0].shape[0], palette._FORCE_PALETTE_SAMPLE_CAP)

    def test_a_different_source_pre_scans_again(self):
        self.scene.setup()
        self.scene.teardown()
        self.scene.file_spec = "https://stub.invalid/other.mp4"
        self.scene.setup()
        self.assertEqual(self.prescan.call_count, 2)

    def test_a_failed_pre_scan_is_neither_pushed_from_nor_kept(self):
        from c64cast.video.video import prescan_source_color as real_prescan

        def partial_scan(path, accs, **kw):
            for acc in accs:
                acc.add(_warm_image())
            return False

        self.prescan.side_effect = real_prescan
        with mock.patch("c64cast.video.video.scan_video_samples", side_effect=partial_scan):
            self.scene.setup()
            self.scene.teardown()
            self.scene.setup()
        self.assertEqual(self.prescan.call_count, 2)
        self.control.show.assert_not_called()
        self.assertEqual(self.control.show_machine.call_count, 2)

    def test_a_black_pre_scan_pushes_the_machines_table(self):
        def black_prescan(path, **kw):
            black = np.zeros((90, 160, 3), dtype=np.uint8)
            black[:] = MACHINE[0]
            kw["frames"].add(black)
            return None, None

        self.prescan.side_effect = black_prescan
        self.scene.setup()
        self.control.show.assert_called_once()
        np.testing.assert_array_equal(self.control.show.call_args.args[0], MACHINE)


class SettleForTest(unittest.TestCase):
    """Before each scene sets up, the machine's own palette goes back unless
    that scene pushes its own."""

    def setUp(self):
        self.control = _mock_control()
        self.api = mock.Mock()
        self.api.hardware_palette = self.control

    def test_a_scene_without_its_own_colors_gets_the_machines(self):
        hp.settle_for(self.api, mock.Mock(spec=["setup"]))
        self.control.show_machine.assert_called_once()

    def test_a_scene_with_its_own_colors_is_left_to_push_them(self):
        hp.settle_for(self.api, mock.Mock(pushes_hardware_palette=True))
        self.control.show_machine.assert_not_called()

    def test_a_run_without_a_pusher_does_nothing(self):
        self.api.hardware_palette = None
        hp.settle_for(self.api, mock.Mock(spec=["setup"]))

    def test_the_playlist_settles_before_every_setup(self):
        from test_playlist import FakeApi, FakeScene, _transition_factory

        from c64cast.app.playlist import Playlist

        order: list[str] = []
        scene: Any = FakeScene("A", frames_until_done=3)
        scene.setup = lambda: order.append("setup")
        pl = Playlist(
            [scene],
            cast(Any, FakeApi()),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=cast(Any, _transition_factory()[0]),
        )
        with mock.patch.object(
            hp, "settle_for", side_effect=lambda api, s: order.append("settle")
        ) as settle:
            pl.safe_setup(scene)
        self.assertEqual(order, ["settle", "setup"])
        self.assertIs(settle.call_args.args[1], scene)


class ResetListenerTest(unittest.TestCase):
    """Ultimate64API runs its reset listeners after every reset it issues."""

    def setUp(self):
        patcher = mock.patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = Ultimate64API("http://example.invalid")
        self.calls = 0
        self.api.add_reset_listener(self._listener)
        for name in ("blank_display", "flush", "invalidate_cache", "_flush_or_raise"):
            p = mock.patch.object(self.api, name)
            p.start()
            self.addCleanup(p.stop)

    def _listener(self) -> None:
        self.calls += 1

    def test_reset_runs_the_listeners(self):
        with mock.patch.object(self.api.session, "put"):
            self.api.reset()
        self.assertEqual(self.calls, 1)

    def test_a_failed_reset_does_not(self):
        with (
            mock.patch.object(self.api.session, "put", side_effect=requests.ConnectionError()),
            self.assertLogs("c64cast.hw.api", level="WARNING"),
        ):
            self.api.reset()
        self.assertEqual(self.calls, 0)

    def test_the_clear_loop_kick_runs_them(self):
        with mock.patch.object(self.api.socket_dma, "dmarun"):
            self.api.run_basic_clear_loop()
        self.assertEqual(self.calls, 1)

    def test_every_prg_kick_runs_them(self):
        with mock.patch.object(self.api.socket_dma, "dmarun"):
            self.api._run_prg(b"\x01\x08", timeout=1)
        self.assertEqual(self.calls, 1)

    def test_a_failed_prg_kick_does_not(self):
        with mock.patch.object(self.api.socket_dma, "dmarun", side_effect=SocketDMAError("down")):
            with self.assertRaises(RuntimeError):
                self.api._run_prg(b"\x01\x08", timeout=1)
        self.assertEqual(self.calls, 0)

    def test_the_cartridge_kick_runs_them(self):
        with mock.patch.object(self.api.session, "post"):
            self.api._post_crt("x.crt", b"C64 CARTRIDGE", timeout=1)
        self.assertEqual(self.calls, 1)

    def test_a_removed_listener_is_not_run(self):
        self.api.remove_reset_listener(self._listener)
        with mock.patch.object(self.api.session, "put"):
            self.api.reset()
        self.assertEqual(self.calls, 0)

    def test_a_listener_that_raises_is_logged_and_the_rest_still_run(self):
        self.api.remove_reset_listener(self._listener)
        self.api.add_reset_listener(mock.Mock(side_effect=RuntimeError("boom")))
        self.api.add_reset_listener(self._listener)
        with (
            mock.patch.object(self.api.session, "put"),
            self.assertLogs("c64cast.hw.api", level="ERROR"),
        ):
            self.api.reset()
        self.assertEqual(self.calls, 1)


if __name__ == "__main__":
    unittest.main()
