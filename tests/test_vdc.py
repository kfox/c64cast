"""Offline contract tests for c64cast.hw.vdc — the C128 VDC support core.

No hardware: ``_fakes.FakeVdc`` emulates the ``$D600``/``$D601`` porthole
(register select, R31 auto-incrementing VRAM data, 16 KiB address aliasing,
block fill/copy, version + ready status), and the packer/simulator/CRT helpers
are pure. This pins the probe algorithms and the bitmap conversion so hardware
time is spent on hardware questions, not on debugging the byte math.
"""

from __future__ import annotations

import unittest

import numpy as np
from _fakes import FakeVdc

from c64cast.hw import vdc


def porthole(fake: FakeVdc) -> vdc.VdcPorthole:
    return vdc.VdcPorthole(fake.write, fake.read, block_wait=False)


class ProbeTest(unittest.TestCase):
    def test_version_from_status_bits(self):
        for v, name in vdc.VDC_VERSIONS.items():
            self.assertEqual(vdc.probe_version(porthole(FakeVdc(version=v))), name)

    def test_present_true_for_a_real_vdc_and_restores_r18_r19(self):
        fake = FakeVdc()
        fake.regs[vdc.R.UPDATE_HI], fake.regs[vdc.R.UPDATE_LO] = 0x12, 0x34
        self.assertTrue(vdc.probe_present(porthole(fake)))
        self.assertEqual((fake.regs[vdc.R.UPDATE_HI], fake.regs[vdc.R.UPDATE_LO]), (0x12, 0x34))

    def test_present_false_on_open_bus(self):
        # A plain C64: $D600/$D601 float, reads come back 0xFF, writes vanish.
        port = vdc.VdcPorthole(lambda *_: None, lambda _, n: b"\xff" * n)
        self.assertFalse(vdc.probe_present(port))

    def test_ram_size_16k_and_64k(self):
        self.assertEqual(vdc.probe_ram_size_kib(porthole(FakeVdc(ram_kib=16))), 16)
        self.assertEqual(vdc.probe_ram_size_kib(porthole(FakeVdc(ram_kib=64))), 64)

    def test_ram_size_probe_restores_the_byte_at_0x3fff(self):
        fake = FakeVdc(ram_kib=64)
        fake.ram[0x3FFF] = 0x5A
        vdc.probe_ram_size_kib(porthole(fake))
        self.assertEqual(fake.ram[0x3FFF], 0x5A)

    def test_ram_size_64k_when_0xbfff_already_holds_the_inverse_of_0x3fff(self):
        fake = FakeVdc(ram_kib=64)
        fake.ram[0x3FFF], fake.ram[0xBFFF] = 0x00, 0xFF
        self.assertEqual(vdc.probe_ram_size_kib(porthole(fake)), 64)

    def test_ram_size_unknown_when_only_the_read_of_0xbfff_fails(self):
        fake = FakeVdc()

        def read(addr: int, n: int) -> bytes | None:
            if addr == vdc.D601_DATA and fake.regs[vdc.R.UPDATE_HI] == 0xBF:
                return None
            return fake.read(addr, n)

        self.assertIsNone(vdc.probe_ram_size_kib(vdc.VdcPorthole(fake.write, read)))


class ReadyPollTest(unittest.TestCase):
    def test_read_reg_waits_for_a_pending_data_write(self):
        port = porthole(FakeVdc(busy_accesses=3))
        port.write_ram(0x1000, b"\x01")
        self.assertEqual(port.read_reg(vdc.R.UPDATE_LO), 0x01)

    def test_a_chip_that_never_reports_ready_does_not_hang_the_host(self):
        polls: list[int] = []
        writes: list[tuple[int, bytes]] = []

        def never_ready(addr: int, n: int) -> bytes:
            if len(polls) > vdc.READY_POLL_LIMIT:
                raise AssertionError("polled past READY_POLL_LIMIT")
            polls.append(addr)
            return bytes(n)

        vdc.VdcPorthole(lambda a, d: writes.append((a, d)), never_ready).write_reg(vdc.R.DATA, 7)
        self.assertEqual(writes[-1], (vdc.D601_DATA, b"\x07"))

    def test_a_failed_status_read_is_not_retried(self):
        reads: list[int] = []

        def failing(addr: int, n: int) -> None:
            reads.append(addr)

        self.assertIsNone(vdc.VdcPorthole(lambda *_: None, failing).read_reg(vdc.R.DATA))
        self.assertEqual(reads, [vdc.D600_ADDR_STATUS, vdc.D601_DATA])


class PortholeRamTest(unittest.TestCase):
    def test_write_then_read_ram_round_trips(self):
        fake = FakeVdc()
        port = porthole(fake)
        port.write_ram(0x1000, bytes(range(32)))
        self.assertEqual(port.read_ram(0x1000, 32), bytes(range(32)))

    def test_write_ram_waits_for_the_chip_to_store_each_byte(self):
        for busy in (1, 3):
            with self.subTest(busy_accesses=busy):
                port = porthole(FakeVdc(busy_accesses=busy))
                port.write_ram(0x1000, bytes(range(1, 33)))
                self.assertEqual(port.read_ram(0x1000, 32), bytes(range(1, 33)))

    def test_block_fill_uses_hardware_and_is_cheap(self):
        fake = FakeVdc()
        calls = 0
        real_write = fake.write

        def counting_write(a, d):
            nonlocal calls
            calls += 1
            real_write(a, d)

        vdc.VdcPorthole(counting_write, fake.read, block_wait=False).block_fill(0x0000, 0xAA, 16000)
        self.assertEqual(fake.ram[:16000], b"\xaa" * 16000)
        self.assertLess(calls, 200)  # ~1 write per 256 bytes, not per byte

    def test_word_count_is_chunked_to_255_and_never_zero(self):
        fake = FakeVdc()
        seen: list[int] = []
        selected = 0

        def spy(addr, data):
            nonlocal selected
            for b in data:
                if addr == vdc.D600_ADDR_STATUS:
                    selected = b & 0x3F
                elif addr == vdc.D601_DATA and selected == vdc.R.WORD_COUNT:
                    seen.append(b)
            fake.write(addr, data)

        vdc.VdcPorthole(spy, fake.read, block_wait=False).block_fill(0x0000, 0x11, 1000)
        self.assertEqual(sum(seen), 999)  # the R31 write placed the first byte
        self.assertTrue(all(0 < c <= 255 for c in seen), seen)
        self.assertEqual(fake.ram[:1000], b"\x11" * 1000)
        self.assertEqual(fake.ram[1000], 0)  # and not one byte further

    def test_block_copy_spans_more_than_one_word_count_write(self):
        fake = FakeVdc()
        want = bytes((i * 3) & 0xFF for i in range(600))
        fake.ram[0:600] = want
        porthole(fake).block_copy(0x0000, 0x4000, 600)
        self.assertEqual(fake.ram[0x4000 : 0x4000 + 600], want)
        self.assertEqual(fake.ram[0x4000 + 600], 0)

    def test_block_copy_moves_a_span_within_vram(self):
        fake = FakeVdc()
        fake.ram[0:100] = bytes(range(100))
        porthole(fake).block_copy(0x0000, 0x4000, 100)
        self.assertEqual(fake.ram[0x4000 : 0x4000 + 100], bytes(range(100)))


class PackBitmapTest(unittest.TestCase):
    def test_shapes_and_sizes(self):
        idx = np.zeros((vdc.BITMAP_H, vdc.BITMAP_W), dtype=np.uint8)
        bitmap, attr = vdc.pack_bitmap_frame(idx)
        self.assertEqual(len(bitmap), vdc.BITMAP_BYTES)
        self.assertEqual(len(attr), vdc.ATTR_BYTES)

    def test_solid_image_is_all_background_bits(self):
        idx = np.full((vdc.BITMAP_H, vdc.BITMAP_W), 4, dtype=np.uint8)  # green
        bitmap, attr = vdc.pack_bitmap_frame(idx)
        self.assertEqual(bitmap, b"\x00" * vdc.BITMAP_BYTES)
        self.assertEqual(set(attr), {0x44})  # bg=fg=4

    def test_two_color_image_round_trips_through_the_simulator(self):
        idx = np.zeros((vdc.BITMAP_H, vdc.BITMAP_W), dtype=np.uint8)
        idx[:, ::2] = 15  # white vertical stripes on black — 2 colors per block
        bitmap, attr = vdc.pack_bitmap_frame(idx)
        shown = vdc.simulate_frame(bitmap, attr)
        self.assertEqual(shown.shape, (vdc.BITMAP_H, vdc.BITMAP_W, 3))
        expected = vdc.VDC_PALETTE[idx].astype(np.uint8)
        np.testing.assert_array_equal(shown, expected)

    def test_rejects_wrong_shape(self):
        with self.assertRaises(ValueError):
            vdc.pack_bitmap_frame(np.zeros((100, 100), dtype=np.uint8))


class BitmapRegisterProgramTest(unittest.TestCase):
    def test_program_is_self_contained(self):
        # Entered from C64 mode there is no working base timing to inherit, so
        # the program has to carry the timing registers itself.
        for reg in (
            vdc.R.H_TOTAL,
            vdc.R.H_DISPLAYED,
            vdc.R.V_TOTAL,
            vdc.R.V_DISPLAYED,
            vdc.R.V_SYNC_POS,
            vdc.R.CHAR_V_TOTAL,
            vdc.R.H_SCROLL_CTRL,
            vdc.R.CHARSET_ADDR,
        ):
            self.assertIn(reg, vdc.BITMAP_640x200_REGS)

    def test_timing_adds_up_to_264_scanlines(self):
        regs = vdc.BITMAP_640x200_REGS
        lines_per_row = regs[vdc.R.CHAR_V_TOTAL] + 1
        self.assertEqual((regs[vdc.R.V_TOTAL] + 1) * lines_per_row, 264)
        self.assertEqual(regs[vdc.R.V_DISPLAYED] * lines_per_row, vdc.BITMAP_H)

    def test_horizontal_scroll_is_not_left_at_zero(self):
        # hscroll 0 puts pixel column 0 off the left edge of the picture.
        regs = vdc.BITMAP_640x200_REGS
        self.assertEqual(regs[vdc.R.H_SCROLL_CTRL] & 0x0F, vdc.H_SCROLL_NEUTRAL)
        self.assertGreater(vdc.H_SCROLL_NEUTRAL, 0)

    def test_selects_bitmap_attributes_and_64k(self):
        regs = vdc.BITMAP_640x200_REGS
        self.assertTrue(regs[vdc.R.H_SCROLL_CTRL] & vdc.H_SCROLL_BITMAP_BIT)
        self.assertTrue(regs[vdc.R.H_SCROLL_CTRL] & vdc.H_SCROLL_ATTR_BIT)
        self.assertEqual(regs[vdc.R.CHARSET_ADDR] & vdc.CHARSET_64K_BITS, vdc.CHARSET_64K_BITS)
        self.assertEqual(regs[vdc.R.ATTR_HI] << 8 | regs[vdc.R.ATTR_LO], vdc.ATTR_BASE)


class QuantizeTest(unittest.TestCase):
    def test_exact_palette_colors_map_to_their_index(self):
        rgb = vdc.VDC_PALETTE.astype(np.uint8).reshape(1, 16, 3)
        np.testing.assert_array_equal(vdc.quantize_to_vdc(rgb)[0], np.arange(16))


class Crt128Test(unittest.TestCase):
    def test_autostart_signature_matches_the_789010_reference(self):
        self.assertEqual(
            vdc.c128_autostart_signature(0x800A),
            bytes([0x4C, 0x0A, 0x80, 0x4C, 0x0A, 0x80, 0x02, 0x43, 0x42, 0x4D]),
        )

    def test_container_structure(self):
        rom = vdc.c128_autostart_signature() + b"\x60"  # sig + RTS
        crt = vdc.build_c128_crt(rom)
        self.assertEqual(len(crt), 0x40 + 0x10 + 0x2000)
        self.assertEqual(crt[:16], b"C128 CARTRIDGE  ")
        self.assertEqual(int.from_bytes(crt[0x10:0x14], "big"), 0x40)  # header len
        self.assertEqual(crt[0x18], 0)  # EXROM
        self.assertEqual(crt[0x19], 0)  # GAME
        self.assertEqual(crt[0x40:0x44], b"CHIP")
        self.assertEqual(int.from_bytes(crt[0x4E:0x50], "big"), 0x2000)  # ROM size
        self.assertEqual(crt[0x50 : 0x50 + len(rom)], rom)  # payload at $8000

    def test_rejects_oversized_rom(self):
        with self.assertRaises(ValueError):
            vdc.build_c128_crt(b"\x00" * 0x2001)


if __name__ == "__main__":
    unittest.main()
