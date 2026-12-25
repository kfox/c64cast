"""Tests for c64cast.video.framebuffer — the software VIC-II framebuffer
behind preview + recording."""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any

import numpy as np
from _fakes import FakeAPI

from c64cast.video.modes.dmcm import DMCMDisplayMode
from c64cast.video.modes.hires import HiresDisplayMode
from c64cast.video.modes.mhires import MultiHiresDisplayMode
from c64cast.video.modes.petscii import PETSCIIDisplayMode
from scripts.diags.render_offline import RenderBackend


def _replay(api, fb):
    """Feed a FakeAPI's recorded writes to a Framebuffer, as the backend's
    write listener would have."""
    for op, addr, *rest in api.ops:
        if op == "write_memory":
            fb.on_write(int(addr, 16), bytes.fromhex(rest[0]))
        elif op == "write_memory_file":
            fb.on_write(int(addr, 16), rest[0])
        elif op == "write_regs":
            fb.on_write(int(addr, 16), bytes(v & 0xFF for v in rest[0]))
        elif op == "write_region":
            fb.on_write(addr, rest[0])


class FrameDeliveryTest(unittest.TestCase):
    """Preview and recording show the same picture however a frame reaches
    the C64: written in place, page-flipped, or staged through the REU."""

    def _shown(self, make, frames):
        from c64cast.video.framebuffer import Framebuffer

        api = RenderBackend()
        fb = Framebuffer()
        api.add_write_listener(fb.on_write)
        api.add_reu_write_listener(fb.on_reu_write)
        mode = make()
        mode.setup(api)
        for frame in frames:
            mode.push(api, mode.compose(frame))
        return fb.render()

    def _frames(self):
        rng = np.random.default_rng(5)
        return [
            np.repeat(np.repeat(rng.integers(0, 256, (25, 40, 3), np.uint8), 8, 0), 8, 1)
            for _ in range(3)
        ]

    def _assert_same_picture(self, make, delivery):
        in_place = self._shown(make, self._frames())
        self.assertGreater(len(np.unique(in_place.reshape(-1, 3), axis=0)), 3)
        np.testing.assert_array_equal(
            self._shown(lambda: make(**{delivery: True}), self._frames()), in_place
        )

    def test_a_staged_scene_shows_what_writing_in_place_shows(self):
        for mode in (
            HiresDisplayMode,
            MultiHiresDisplayMode,
            DMCMDisplayMode,
            PETSCIIDisplayMode,
        ):
            with self.subTest(mode=mode.__name__):
                self._assert_same_picture(mode, "use_reu_staged")

    def test_a_page_flipped_scene_shows_what_writing_in_place_shows(self):
        for mode in (HiresDisplayMode, MultiHiresDisplayMode, DMCMDisplayMode):
            with self.subTest(mode=mode.__name__):
                self._assert_same_picture(mode, "double_buffer")

    def test_every_staging_slot_reaches_the_picture(self):
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.modes_irq import REU_VIDEO_SLOTS, push_mhires_via_reu

        api = RenderBackend()
        fb = Framebuffer()
        api.add_write_listener(fb.on_write)
        api.add_reu_write_listener(fb.on_reu_write)
        MultiHiresDisplayMode(use_reu_staged=True).setup(api)
        for slot in range(REU_VIDEO_SLOTS):
            with self.subTest(slot=slot):
                sent = [
                    bytes([slot + 1]) * n
                    for n in (SCREEN.BITMAP_BYTES, SCREEN.N_CELLS, SCREEN.N_CELLS)
                ]
                push_mhires_via_reu(api, *sent, bg0=0, slot=slot)
                shown = [
                    bytes(fb.ram[base : base + len(data)])
                    for base, data in zip(
                        (SCREEN.BITMAP, SCREEN.RAM, SCREEN.COLOR_RAM), sent, strict=True
                    )
                ]
                self.assertEqual(shown, sent)

    def test_a_frame_armed_with_a_palette_cue_is_shown(self):
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.modes_irq import KAWARI_PALETTE_CUE, push_bitmap_via_reu

        api = RenderBackend()
        fb = Framebuffer()
        api.add_write_listener(fb.on_write)
        api.add_reu_write_listener(fb.on_reu_write)
        HiresDisplayMode(use_reu_staged=True).setup(api)
        push_bitmap_via_reu(
            api,
            b"\x55" * SCREEN.BITMAP_BYTES,
            b"\x12" * SCREEN.N_CELLS,
            0,
            0,
            cue=KAWARI_PALETTE_CUE,
        )
        self.assertEqual(fb.ram[SCREEN.BITMAP], 0x55)
        self.assertEqual(fb.ram[SCREEN.RAM], 0x12)

    def test_every_links_dispatcher_is_recognized(self):
        from c64cast.hw.backend import BASE_PROFILES
        from c64cast.video.modes_irq import (
            bank_swap_flavors,
            bank_swap_irq_handler,
            dmcm_bank_swap_irq_handler,
        )

        flavors = bank_swap_flavors()
        for name, profile in BASE_PROFILES.items():
            for pump in (False, True):
                with self.subTest(link=name, pump=pump):
                    self.assertTrue(flavors[dmcm_bank_swap_irq_handler(profile, pump=pump)].mhires)
                    for mhires in (False, True):
                        code = bank_swap_irq_handler(profile, mhires=mhires, pump=pump)
                        self.assertEqual(flavors[code].mhires, mhires)

    def test_audio_streaming_through_the_reu_leaves_the_picture_alone(self):
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.modes_irq import REU_VIDEO_SCREEN_BASE, REU_VIDEO_TOP

        fb = Framebuffer()
        blank = bytes(fb._staged)
        for offset in (0, REU_VIDEO_SCREEN_BASE - 64, REU_VIDEO_TOP + 1):
            fb.on_reu_write(offset, b"\xaa" * 64)
        self.assertEqual(bytes(fb._staged), blank)


class FramebufferTest(unittest.TestCase):
    def test_a_screen_nothing_has_painted_is_black_like_the_machines(self):
        from c64cast.video.framebuffer import Framebuffer

        fb = Framebuffer()
        fb.charset = b"\xff" * 8 * 0x20 + bytes(8 * 0xE0)  # only codes below space draw
        self.assertFalse(fb.render().any())

    def test_shadows_writes(self):
        from c64cast.video.framebuffer import Framebuffer

        fb = Framebuffer()
        fb.on_write(0x0400, b"\x01\x02\x03\x04")
        self.assertEqual(fb.ram[0x0400], 0x01)
        self.assertEqual(fb.ram[0x0403], 0x04)

    def test_render_hires_runs_and_returns_image(self):
        from c64cast.video.framebuffer import Framebuffer

        fb = Framebuffer()
        # Set hires mode: $D011 bit 5 = 1.
        fb.on_write(0xD011, b"\x3b")
        fb.on_write(0x2000, b"\xaa" * 8000)
        # Set screen RAM colors: FG=white(1), BG=black(0).
        fb.on_write(0x0400, b"\x10" * 1000)
        img = fb.render()
        self.assertEqual(img.shape, (200, 320, 3))
        self.assertEqual(img.dtype.name, "uint8")

    def test_render_follows_hostdma_double_buffer_to_bank_2(self):
        """The host-DMA double-buffer's $DD00 swap runs inside the C64-side
        raster IRQ, so the host never writes it and the shadow's own $DD00
        byte never moves. render() has to follow the tracker's own
        pending-bank byte (see Framebuffer._vic_bank_base) instead of always
        reading bank 0, or it shows one push's worth of stale content on
        every frame the real swap has moved to bank 2."""
        from c64cast.hw.c64 import VECTORS, VIC_BANK_0, VIC_BANK_2
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.modes_irq import (
            BANK_SWAP_IRQ_HANDLER_ADDR,
            DD00_BANK_2,
            FRAME_TRACKER_ADDR,
            HOSTDMA_SWAP_IRQ_HANDLER,
            HOSTDMA_TRACKER_OFF_BANK,
        )

        fb = Framebuffer()
        fb.on_write(0xD011, b"\x3b")  # hires bitmap mode
        fb.on_write(
            VECTORS.IRQ,
            bytes([BANK_SWAP_IRQ_HANDLER_ADDR & 0xFF, BANK_SWAP_IRQ_HANDLER_ADDR >> 8]),
        )
        fb.on_write(BANK_SWAP_IRQ_HANDLER_ADDR, HOSTDMA_SWAP_IRQ_HANDLER)
        # Stale bank-0 content from an earlier push — should NOT be shown.
        fb.on_write(VIC_BANK_0.BITMAP, b"\x00" * 8000)
        fb.on_write(VIC_BANK_0.SCREEN, b"\x00" * 1000)
        # The live frame: bank 2, white-on-black.
        fb.on_write(VIC_BANK_2.BITMAP, b"\xff" * 8000)
        fb.on_write(VIC_BANK_2.SCREEN, b"\x10" * 1000)
        fb.on_write(FRAME_TRACKER_ADDR + HOSTDMA_TRACKER_OFF_BANK, bytes([DD00_BANK_2]))
        self.assertEqual(fb.render()[100, 160].tolist(), [255, 255, 255])

    def test_on_write_clamps_past_top_of_ram(self):
        from c64cast.video.framebuffer import Framebuffer

        fb = Framebuffer()
        # Writing across the 64K boundary must truncate, not raise/overflow.
        fb.on_write(0xFFFE, b"\xaa\xbb\xcc\xdd")
        self.assertEqual(fb.ram[0xFFFE], 0xAA)
        self.assertEqual(fb.ram[0xFFFF], 0xBB)
        self.assertEqual(len(fb.ram), 0x10000)

    def test_on_write_empty_is_noop(self):
        from c64cast.video.framebuffer import Framebuffer

        fb = Framebuffer()
        before = bytes(fb.ram)
        fb.on_write(0x0400, b"")
        self.assertEqual(bytes(fb.ram), before)

    def test_render_text_solid_block_glyph(self):
        # SC_FULL_BLOCK ($A0) is the reverse-space glyph, solid in the real
        # character ROM and in the builtin fallback alike, so this pins
        # render behavior rather than whichever charset resolves here.
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.palette import C64_PALETTE_BGR

        fb = Framebuffer()
        fb.on_write(0xD021, b"\x00")  # bg0 = black
        fb.on_write(0x0400, bytes([SCREEN.SC_FULL_BLOCK]))  # cell (0,0)
        fb.on_write(0xD800, b"\x01")  # color RAM (0,0) = white
        img = fb.render()
        white = C64_PALETTE_BGR[1]
        self.assertTrue((img[0:8, 0:8] == white).all())

    def test_render_mcm_mono_cell(self):
        # MCM with color-RAM bit 3 clear behaves like standard text.
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.palette import C64_PALETTE_BGR

        fb = Framebuffer()
        fb.on_write(0xD016, b"\x18")  # multicolor on
        fb.on_write(0xD021, b"\x00")
        fb.on_write(0x0400, bytes([SCREEN.SC_FULL_BLOCK]))  # solid block
        fb.on_write(0xD800, b"\x01")  # bit3 clear → mono FG = white
        img = fb.render()
        self.assertTrue((img[0:8, 0:8] == C64_PALETTE_BGR[1]).all())

    def test_render_mcm_multicolor_cell(self):
        # MCM with color-RAM bit 3 set: a 0xFF glyph is all '11' bit-pairs,
        # which selects color3 = color RAM low 3 bits.
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.palette import C64_PALETTE_BGR

        fb = Framebuffer()
        fb.on_write(0xD016, b"\x18")
        fb.on_write(0x0400, bytes([SCREEN.SC_FULL_BLOCK]))  # all bit-pairs = 11
        fb.on_write(0xD800, b"\x0d")  # bit3 set + low3 = 5 (green)
        img = fb.render()
        # Multicolor halves horizontal resolution (doubled pixels).
        self.assertTrue((img[0:8, 0:8] == C64_PALETTE_BGR[5]).all())

    def test_render_mhires_cell(self):
        # Multicolor bitmap: bitmap byte 0xFF = all '11' pairs → color3 =
        # color RAM low nibble.
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.palette import C64_PALETTE_BGR

        fb = Framebuffer()
        fb.on_write(0xD011, b"\x3b")  # bitmap mode
        fb.on_write(0xD016, b"\x18")  # multicolor
        fb.on_write(0x2000, b"\xff" * 8)  # cell (0,0) bitmap all-set
        fb.on_write(0xD800, b"\x05")  # color RAM (0,0) = green
        img = fb.render()
        self.assertTrue((img[0:8, 0:8] == C64_PALETTE_BGR[5]).all())

    def test_render_mcm_reads_the_charset_d018_selects(self):
        """MCMDisplayMode points $D018 at the block charset it uploads to
        $3000; the preview drawing ROM glyphs there showed a different
        picture from the one on the C64."""
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.modes import MCMDisplayMode
        from c64cast.video.palette import C64_PALETTE_BGR

        api: Any = FakeAPI()
        MCMDisplayMode().setup(api)
        fb = Framebuffer()
        _replay(api, fb)
        fb.on_write(0xD022, b"\x02")  # bg1 = red
        fb.on_write(SCREEN.RAM, b"\x55")  # every quadrant '01' -> bg1
        fb.on_write(SCREEN.COLOR_RAM, b"\x08")
        img = fb.render()
        self.assertTrue((img[0:8, 0:8] == C64_PALETTE_BGR[2]).all())

    def test_render_text_reads_the_screen_matrix_d018_selects(self):
        from c64cast.hw.c64 import SCREEN
        from c64cast.video.framebuffer import Framebuffer
        from c64cast.video.palette import C64_PALETTE_BGR

        fb = Framebuffer()
        fb.on_write(0xD021, b"\x00")
        fb.on_write(0xD018, b"\x34")  # matrix at $0C00, ROM charset
        fb.on_write(0x0C00, bytes([SCREEN.SC_FULL_BLOCK]))
        fb.on_write(SCREEN.COLOR_RAM, b"\x01")
        img = fb.render()
        self.assertTrue((img[0:8, 0:8] == C64_PALETTE_BGR[1]).all())

    def test_charset_path_loaded(self):
        # char_rom.verify() only accepts a real charset, not 2 KB of
        # arbitrary bytes, so this dump is built to pass: reverse-video
        # half complements the normal half, $20 blank, $01 not.
        from c64cast.video.framebuffer import Framebuffer

        normal = bytearray()
        for code in range(0x80):
            normal += b"\x00" * 8 if code == 0x20 else bytes((code | 0x01,) * 8)
        custom = bytes(normal) + bytes((~b) & 0xFF for b in normal)
        with tempfile.NamedTemporaryFile("wb", suffix=".bin", delete=False) as f:
            f.write(custom)
            path = f.name
        try:
            fb = Framebuffer(charset_path=path)
            self.assertEqual(fb.charset, custom)
        finally:
            os.unlink(path)

    def test_short_charset_falls_back_with_warning(self):
        # Zero-padding a truncated file would show 1900 blank cells and
        # look like a render bug, so fall back to the builtin font loudly.
        from c64cast.hw import char_rom
        from c64cast.video.framebuffer import Framebuffer, _builtin_charset

        char_rom.invalidate_cache()
        self.addCleanup(char_rom.invalidate_cache)
        with tempfile.NamedTemporaryFile("wb", suffix=".bin", delete=False) as f:
            f.write(b"\xff" * 100)  # far short of 2KB
            path = f.name
        try:
            with self.assertLogs("c64cast.hw.char_rom", level="WARNING"):
                fb = Framebuffer(charset_path=path)
            self.assertEqual(fb.charset, _builtin_charset())
        finally:
            os.unlink(path)

    def test_missing_charset_path_warns_and_falls_back(self):
        # A configured-but-missing path once raised FileNotFoundError out
        # of __init__ and killed the run; the preview is a mirror, so it
        # degrades. char_rom, the single resolver every glyph consumer
        # goes through, is what warns.
        from c64cast.hw import char_rom
        from c64cast.video.framebuffer import Framebuffer

        char_rom.invalidate_cache()
        self.addCleanup(char_rom.invalidate_cache)
        with self.assertLogs("c64cast.hw.char_rom", level="WARNING"):
            fb = Framebuffer(charset_path="/nonexistent/charset.bin")
        self.assertEqual(len(fb.charset), 2048)


if __name__ == "__main__":
    unittest.main()
