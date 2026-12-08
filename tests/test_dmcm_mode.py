"""DMCMDisplayMode: the per-frame character set, and the three ways it is shown."""

# FakeAPI is a duck-typed stub of Ultimate64API.
# pyright: reportArgumentType=false
import unittest
from unittest.mock import patch

import numpy as np
from _fakes import FakeAPI

from c64cast.app import scene_factory
from c64cast.app.config import ColorCfg, Config
from c64cast.hw.c64 import SCREEN, VIC, VIC_BANK_0, VIC_BANK_2
from c64cast.scenes.setup_progress import bar_style_for
from c64cast.video.framebuffer import Framebuffer
from c64cast.video.modes import DMCMDisplayMode
from c64cast.video.modes.base import DMCM_VIDEO_SHARPEN
from c64cast.video.modes.dmcm import BAR_CHAR, CharsetFitter, pick_cell_colors
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    DD00_BANK_2,
    DMCM_CHARSET_FAMILY_LEN,
    DMCM_HOSTDMA_SWAP_IRQ_HANDLER,
    FRAME_TRACKER_ADDR,
    MHIRES_TRACKER_OFF_BG0,
    MHIRES_TRACKER_OFF_BG1_BG2,
    REU_VIDEO_BITMAP_BASE,
    dmcm_bank_swap_irq_handler,
)
from c64cast.video.palette import (
    C64_PALETTE_BGR,
    PERCEPTUAL_DIST_SCALE,
    active_host_palette_name,
    set_host_palette,
)


def _bands(*colors: int) -> np.ndarray:
    """A frame of equal horizontal bands, one per C64 palette index."""
    rows = np.repeat(np.arange(len(colors)), -(-200 // len(colors)))[:200]
    bgr = C64_PALETTE_BGR[np.array(colors)][rows].astype(np.uint8)
    return np.broadcast_to(bgr[:, None, :], (200, 320, 3)).copy()


def _noise(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 256, (200, 320, 3), dtype=np.uint8)


def _exact_mode(**kwargs) -> DMCMDisplayMode:
    """No shaping, so a palette color comes out as itself."""
    return DMCMDisplayMode(
        channel_boost=[1.0, 1.0, 1.0], hue_corrections_replace=True, gray_penalty=0.0, **kwargs
    )


def _shown(buffers) -> np.ndarray:
    """The (200, 160) palette indices the VIC-II would draw."""
    glyphs = buffers["charset"].reshape(256, 8)[buffers["screen"]]
    codes = (glyphs[:, :, None] >> np.array([6, 4, 2, 0])) & 3
    own = buffers["color"] & 0x07
    palettes = np.column_stack([np.broadcast_to(buffers["bg"], (SCREEN.N_CELLS, 3)), own])
    cells = np.take_along_axis(palettes, codes.reshape(SCREEN.N_CELLS, -1), axis=1)
    return cells.reshape(25, 40, 8, 4).transpose(0, 2, 1, 3).reshape(200, 160)


class ComposeTest(unittest.TestCase):
    def test_a_picture_within_the_color_limits_is_drawn_exactly(self):
        colors = (8, 12, 15, 2, 5)
        shown = _shown(_exact_mode().compose(_bands(*colors)))
        np.testing.assert_array_equal(shown, np.repeat(colors, 40)[:, None].repeat(160, axis=1))

    def test_every_cell_is_marked_multicolor(self):
        self.assertTrue((_exact_mode().compose(_noise(1))["color"] & 0x08).all())

    def test_a_still_picture_settles(self):
        mode, frame = _exact_mode(), _noise(2)
        for _ in range(40):
            before = mode.compose(frame)
        after = mode.compose(frame)
        for part in ("charset", "screen", "color", "bg"):
            np.testing.assert_array_equal(before[part], after[part])

    def test_a_cut_picks_all_three_shared_colors_at_once(self):
        mode = _exact_mode()
        mode.compose(_bands(8, 9, 10))
        self.assertEqual(set(mode.compose(_bands(13, 14, 15))["bg"].tolist()), {13, 14, 15})

    def test_a_new_palette_is_fitted_like_a_cut(self):
        mode, frame = _exact_mode(), _bands(8, 9, 10)
        stock = C64_PALETTE_BGR.copy()
        self.addCleanup(set_host_palette, stock, name=active_host_palette_name())
        mode.compose(frame)
        moved = stock.copy()
        moved[[8, 9, 10, 13, 14, 15]] = stock[[13, 14, 15, 8, 9, 10]]
        set_host_palette(moved)
        self.assertEqual(set(mode.compose(frame)["bg"].tolist()), {13, 14, 15})

    def test_a_revisited_scene_starts_over(self):
        mode, fresh = _exact_mode(), _exact_mode()
        mode.setup(FakeAPI())
        mode.compose(_noise(3))
        mode.setup(FakeAPI())
        fresh.setup(FakeAPI())
        frame = _noise(4)
        np.testing.assert_array_equal(
            mode.compose(frame)["charset"], fresh.compose(frame)["charset"]
        )

    def test_every_dither_but_none_is_the_ordered_one(self):
        ramp = np.linspace(0, 255, 320, dtype=np.uint8)
        frame = np.broadcast_to(ramp[None, :, None], (200, 320, 3)).copy()
        drawn = {
            method: _shown(DMCMDisplayMode(dither_method=method).compose(frame))
            for method in ("none", "ordered", "blue_noise", "floyd-steinberg")
        }
        self.assertFalse(np.array_equal(drawn["none"], drawn["ordered"]))
        np.testing.assert_array_equal(drawn["blue_noise"], drawn["ordered"])
        np.testing.assert_array_equal(drawn["floyd-steinberg"], drawn["ordered"])

    def test_input_smoothing_keeps_a_still_pixel_near_its_past(self):
        dim, brighter = (np.full((200, 320, 3), level, dtype=np.uint8) for level in (100, 102))
        moved = {}
        for strength in (0.0, 0.8):
            mode = _exact_mode(input_smoothing=strength)
            mode.compose(dim)
            before = mode._last_input
            mode.compose(brighter)
            assert before is not None and mode._last_input is not None
            moved[strength] = float((mode._last_input - before).mean())
        self.assertAlmostEqual(moved[0.8], 0.2 * moved[0.0], places=3)

    def test_the_hold_on_a_character_is_scaled_to_the_color_metric(self):
        margins = {}
        for perceptual in (False, True):
            mode = _exact_mode(perceptual=perceptual)
            with patch.object(mode._charset, "fit", wraps=mode._charset.fit) as fit:
                mode.compose(_noise(7))
            margins[perceptual] = fit.call_args.kwargs["margin"]
        self.assertAlmostEqual(margins[True], margins[False] * PERCEPTUAL_DIST_SCALE)

    def test_sharpening_is_drawn_but_not_carried_into_the_next_frame(self):
        frame = np.full((200, 320, 3), 50, dtype=np.uint8)
        frame[:, 162:] = 200
        plain, sharp = _exact_mode(), _exact_mode(sharpen=1.0)
        self.assertFalse(np.array_equal(_shown(plain.compose(frame)), _shown(sharp.compose(frame))))
        assert plain._last_input is not None and sharp._last_input is not None
        np.testing.assert_array_equal(plain._last_input, sharp._last_input)

    def test_a_full_fade_is_black_and_still_multicolor(self):
        mode = _exact_mode()
        buffers = mode.compose(_noise(5))
        mode.fade_alpha = 0.0
        faded = mode.apply_fade(buffers)
        self.assertFalse(_shown(faded).any())
        self.assertTrue((faded["color"] & 0x08).all())


class PickCellColorsTest(unittest.TestCase):
    def test_a_near_tie_goes_to_the_color_that_suits_the_cells_around(self):
        cells = np.full((SCREEN.N_CELLS, 32, 16), 100.0, dtype=np.float32)
        cells[:, :, 7] = 10.0
        highlight = 12 * SCREEN.W_CHARS + 20
        cells[highlight, :, 1] = 9.0
        self.assertEqual(int(pick_cell_colors(cells, np.array([0, 11, 15]))[highlight]), 7)

    def test_a_cell_unlike_its_neighbors_keeps_its_color(self):
        cells = np.full((SCREEN.N_CELLS, 32, 16), 100.0, dtype=np.float32)
        cells[:, :, 0] = 0.0
        star = 12 * SCREEN.W_CHARS + 20
        cells[star, :4, 0], cells[star, :4, 1] = 100.0, 0.0
        self.assertEqual(int(pick_cell_colors(cells, np.array([0, 11, 15]))[star]), 1)

    def test_a_clear_preference_outweighs_the_cells_around(self):
        cells = np.full((SCREEN.N_CELLS, 32, 16), 100.0, dtype=np.float32)
        cells[:, :, 7] = 0.0
        red = 12 * SCREEN.W_CHARS + 20
        cells[red, :, 7], cells[red, :, 2] = 100.0, 0.0
        self.assertEqual(int(pick_cell_colors(cells, np.array([0, 11, 15]))[red]), 2)


class CharsetFitterTest(unittest.TestCase):
    def test_up_to_256_distinct_cells_are_drawn_exactly(self):
        shapes = np.random.default_rng(6).integers(0, 4, (256, 32))
        wanted = shapes[np.arange(SCREEN.N_CELLS) % 200]
        costs = 1.0 - np.eye(4, dtype=np.float32)[wanted]
        fitter = CharsetFitter()
        chars = fitter.fit(costs, cut=True, margin=0.0)
        assert fitter.codes is not None
        np.testing.assert_array_equal(fitter.codes[chars], wanted)

    def test_a_cell_leaves_its_character_only_for_a_clearly_better_one_or_at_a_cut(self):
        wanted = np.zeros((SCREEN.N_CELLS, 32), dtype=int)
        wanted[SCREEN.N_CELLS // 2 :] = 3
        moved = wanted.copy()
        moved[0] = 3
        for pixel_cost, cut, leaves in (
            (10.0, False, False),
            (20.0, False, True),
            (10.0, True, True),
        ):
            with self.subTest(pixel_cost=pixel_cost, cut=cut):
                fitter = CharsetFitter()
                wrong = pixel_cost * (1.0 - np.eye(4, dtype=np.float32))
                before = fitter.fit(wrong[wanted], cut=True, margin=500.0)[0]
                after = fitter.fit(wrong[moved], cut=cut, margin=500.0)[0]
                self.assertEqual(after != before, leaves)


class PushTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()

    def _pushed(self, mode: DMCMDisplayMode):
        mode.setup(self.api)
        buffers = mode.compose(_noise(7))
        mode.push(self.api, buffers)
        return buffers

    def test_single_buffer_writes_the_visible_bank(self):
        buffers = self._pushed(DMCMDisplayMode())
        regions = self.api.regions
        self.assertEqual(bytes(regions[VIC_BANK_0.BITMAP]), buffers["charset"].tobytes())
        self.assertEqual(bytes(regions[VIC_BANK_0.SCREEN]), buffers["screen"].tobytes())
        self.assertEqual(bytes(regions[SCREEN.COLOR_RAM]), buffers["color"].tobytes())
        self.assertEqual(list(regions[VIC.D021_BG0]), buffers["bg"].tolist())

    def test_the_page_flip_stages_the_hidden_bank_and_arms_the_shared_colors(self):
        buffers = self._pushed(DMCMDisplayMode(double_buffer=True))
        self.assertEqual(
            self.api.mem_files[f"{BANK_SWAP_IRQ_HANDLER_ADDR:04X}"], DMCM_HOSTDMA_SWAP_IRQ_HANDLER
        )
        self.assertEqual(bytes(self.api.regions[VIC_BANK_2.BITMAP]), buffers["charset"].tobytes())
        self.assertNotIn(VIC_BANK_0.BITMAP, self.api.regions)
        bg0, bg1, bg2 = buffers["bg"].tolist()
        self.assertEqual(
            list(self.api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]), [bg0, DD00_BANK_2, 1, bg1, bg2]
        )

    def test_reu_staging_packs_two_shared_colors_in_one_byte(self):
        buffers = self._pushed(DMCMDisplayMode(use_reu_staged=True))
        self.assertEqual(
            self.api.mem_files[f"{BANK_SWAP_IRQ_HANDLER_ADDR:04X}"],
            dmcm_bank_swap_irq_handler(self.api.profile, pump=False),
        )
        staged = dict(self.api.socket_dma.reuwrites)[REU_VIDEO_BITMAP_BASE]
        self.assertEqual(len(staged), DMCM_CHARSET_FAMILY_LEN)
        self.assertEqual(staged[:2048], buffers["charset"].tobytes())
        tracker = self.api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]
        bg0, bg1, bg2 = buffers["bg"].tolist()
        self.assertEqual(tracker[MHIRES_TRACKER_OFF_BG0], bg0)
        self.assertEqual(tracker[MHIRES_TRACKER_OFF_BG1_BG2], bg1 | bg2 << 4)


class SharedColorRegistersTest(unittest.TestCase):
    """The 6502 side: each handler puts the tracker's colors in $D021-$D023."""

    def _registers_after(self, handler: bytes, prime) -> list[int]:
        from py65.devices.mpu6502 import MPU

        mem = [0] * 0x10000
        mem[BANK_SWAP_IRQ_HANDLER_ADDR : BANK_SWAP_IRQ_HANDLER_ADDR + len(handler)] = handler
        prime(mem)
        mem[0xD019] = 0x01
        mpu = MPU(memory=mem)
        mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        for _ in range(20000):
            if mpu.pc == 0xEA31:
                return [value & 0x0F for value in mem[VIC.D021_BG0 : VIC.D021_BG0 + 3]]
            mpu.step()
        raise AssertionError("handler never chained to the kernal")

    def test_the_page_flip(self):
        def prime(mem):
            mem[FRAME_TRACKER_ADDR : FRAME_TRACKER_ADDR + 5] = [3, DD00_BANK_2, 1, 11, 14]

        self.assertEqual(self._registers_after(DMCM_HOSTDMA_SWAP_IRQ_HANDLER, prime), [3, 11, 14])

    def test_the_reu_dispatcher(self):
        from test_commit_window import prime_reu

        from c64cast.video import modes_irq

        def prime(mem):
            prime_reu(mem, mhires=True)
            mem[modes_irq._SNAPSHOT + MHIRES_TRACKER_OFF_BG0] = 3
            mem[modes_irq._SNAPSHOT + MHIRES_TRACKER_OFF_BG1_BG2] = 11 | 14 << 4

        handler = dmcm_bank_swap_irq_handler(FakeAPI().profile, pump=False)
        self.assertEqual(self._registers_after(handler, prime), [3, 11, 14])


class PreviewTest(unittest.TestCase):
    def test_the_preview_follows_the_page_flip(self):
        fb = Framebuffer()
        mode = _exact_mode(double_buffer=True)
        buffers = mode.compose(_noise(8))
        fb.on_write(VIC.D016_CONTROL_2, b"\x18")
        fb.on_write(VIC.D018_MEMORY, b"\x18")
        fb.on_write(BANK_SWAP_IRQ_HANDLER_ADDR, DMCM_HOSTDMA_SWAP_IRQ_HANDLER)
        fb.on_write(0x0314, BANK_SWAP_IRQ_HANDLER_ADDR.to_bytes(2, "little"))
        fb.on_write(VIC_BANK_2.BITMAP, buffers["charset"].tobytes())
        fb.on_write(VIC_BANK_2.SCREEN, buffers["screen"].tobytes())
        fb.on_write(SCREEN.COLOR_RAM, buffers["color"].tobytes())
        bg0, bg1, bg2 = buffers["bg"].tolist()
        fb.on_write(FRAME_TRACKER_ADDR, bytes([bg0, DD00_BANK_2, 1, bg1, bg2]))
        np.testing.assert_array_equal(fb.render()[:, ::2], C64_PALETTE_BGR[_shown(buffers)])


class WiringTest(unittest.TestCase):
    def test_the_factory_builds_it(self):
        mode = scene_factory._build_display_mode("dmcm", input_smoothing=0.8)
        assert isinstance(mode, DMCMDisplayMode)
        self.assertEqual(mode._input_smoothing, 0.8)

    def test_a_tempo_measured_on_a_bitmap_mode_is_not_used(self):
        cfg = Config()
        cfg.audio.dac_bitmap_tempo_hires = 0.8
        cfg.audio.dac_bitmap_tempo_mhires = 0.9
        self.assertIsNone(scene_factory._video_tempo_scale(cfg, DMCMDisplayMode(), dac_audio=True))

    def test_auto_sharpens_video_and_a_number_sharpens_any_scene(self):
        for setting, scene_type, strength in (
            ("auto", "video", DMCM_VIDEO_SHARPEN),
            ("auto", "webcam", 0.0),
            (0.2, "video", 0.2),
            (0.2, "webcam", 0.2),
        ):
            with self.subTest(setting=setting, scene_type=scene_type):
                wiring = scene_factory.DisplayWiring(
                    color=ColorCfg(sharpen=setting), scene_type=scene_type
                )
                mode = scene_factory.build_wired_display_mode("dmcm", wiring)
                assert isinstance(mode, DMCMDisplayMode)
                self.assertEqual(mode._sharpen, strength)

    def test_dither_resolves_to_ordered_unless_off(self):
        resolve = scene_factory.resolve_dither_method
        for setting in ("auto", "blue_noise", "atkinson"):
            self.assertEqual(resolve(setting, "video", "dmcm"), "ordered")
        self.assertEqual(resolve("none", "video", "dmcm"), "none")

    def test_the_setup_bar_has_a_character_to_draw_with(self):
        api = FakeAPI()
        mode = DMCMDisplayMode()
        mode.setup(api)
        style = bar_style_for(mode)
        assert style is not None
        self.assertEqual((style.kind, style.fill_code), ("char", BAR_CHAR))
        self.assertTrue(any(api.mem_files[f"{VIC_BANK_0.BITMAP + BAR_CHAR * 8:04X}"]))


if __name__ == "__main__":
    unittest.main()
