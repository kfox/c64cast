"""hw/kawari.py: finding a VIC-II Kawari and writing its palette, and
host_palette = "auto" choosing its palette on a machine that is not an
Ultimate."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from c64cast.app.config import Config, SceneCfg
from c64cast.hw import hardware_palette as hp
from c64cast.hw import hw_provision, kawari
from c64cast.hw.c64 import CIA2
from c64cast.hw.kawari_composite import CompositeModel
from c64cast.video import modes_irq

# 6-bit channels as the hardware reported them, with a set high bit on white's
# unused upper bits to show they are masked off.
_PALETTE_6BIT = [(0, 0, 0), (0xFF, 63, 63), (43, 10, 10), (24, 54, 51)] + [(8, 16, 32)] * 12
# Composite values as a Kawari Large on firmware 1.19 reported them: 16
# lumas, 16 phases, 16 amplitudes.
_COMPOSITE = (
    [8, 63, 42, 55, 45, 51, 37, 59, 45, 37, 51, 42, 50, 59, 50, 55]
    + [0, 0, 80, 208, 32, 160, 241, 128, 96, 112, 80, 0, 0, 160, 241, 0]
    + [0, 0, 13, 10, 12, 11, 11, 15, 15, 11, 12, 0, 0, 13, 13, 0]
)
_BLACK_LEVEL, _BURST = 0x0C, 0x0C


class FakeKawari:
    """The registers c64cast touches on a Kawari, as the hardware answered them.

    `stale_unlocks` is how many unlock sequences are ignored before one takes:
    on hardware the first after a deactivate never did. A write to overlay
    offset `drop_offset` is lost, as a TeensyROM+ write the link absorbed is;
    one to `lose_offset` is lost and moves `write_loss_mark`, as a write an
    Ultimate's lossy redial dropped is.
    Without `composite_registers`, the composite registers ignore writes and
    a read of one answers with the last byte read, as on a build without
    them or one whose EEPROM bank names another chip model.

    Video memory, port A's auto-increment and index (the count's low byte) and
    the VMEM copy (into the overlay too) follow the Kawari's register doc;
    `copies` counts the copies. Any other address is plain C64 RAM, and
    `commit` runs a page-flip handler's palette cue against it, as the swap
    IRQ does when it shows a frame."""

    def __init__(
        self,
        *,
        model: int = 0,
        stale_unlocks: int = 0,
        stock: bool = False,
        overlay_reads_answered: int | None = None,
        active: bool = False,
        hires_mode: int = 0,
        cap_lo: int = 0b11001110,
        cap_hi: int = 0,
        drop_offset: int | None = None,
        lose_offset: int | None = None,
        version: tuple[int, int] = (1, 17),
        lose_trigger: bool = False,
        composite_registers: bool = True,
        stall_dma: bool = False,
    ):
        self.stock = stock
        self.overlay_reads_answered = overlay_reads_answered
        self.stale_unlocks = stale_unlocks
        self.active = active
        self.flags = 0
        self.port_addr = 0
        self.hires_mode = hires_mode
        self.drop_offset = drop_offset
        self.lose_offset = lose_offset
        self.losses = 0
        self.overlay = bytearray(256)
        self.overlay[kawari.OVERLAY_CHIP_MODEL] = model
        self.overlay[kawari.OVERLAY_VERSION : kawari.OVERLAY_VERSION + 2] = bytes(version)
        self.overlay[kawari.OVERLAY_CAP_LO] = cap_lo
        self.overlay[kawari.OVERLAY_CAP_HI] = cap_hi
        # Every start of the co-processor: its start address and speed.
        self.coprocessor_starts: list[tuple[int, int]] = []
        if cap_hi & kawari.CAP_HI_COPROCESSOR:
            # As a board on firmware 1.20 was found: reset, IRQ, NMI and hold
            # all set, at the slowest speed.
            self.overlay[kawari.OVERLAY_COPROCESSOR_START : 0x23] = b"\xff\xff\x0f"
            self.overlay[kawari.OVERLAY_COPROCESSOR_SPEED] = 3
        self.overlay[kawari.OVERLAY_VARIANT : kawari.OVERLAY_VARIANT + 6] = b"MAINLG"
        self.overlay[kawari.OVERLAY_LUMA : kawari.OVERLAY_COMPOSITE_END] = bytes(_COMPOSITE)
        self.overlay[0x80:0x82] = bytes([_BLACK_LEVEL, _BURST])
        self.composite_registers = composite_registers
        self.last_read = 0
        for i, rgb in enumerate(_PALETTE_6BIT):
            self.overlay[
                kawari.OVERLAY_PALETTE_RGB + 4 * i : kawari.OVERLAY_PALETTE_RGB + 4 * i + 3
            ] = bytes(rgb)
            self.overlay[kawari.OVERLAY_PALETTE_RGB + 4 * i + 3] = 0x3F
        self._sequence = b""
        self.flag_writes: list[int] = []
        self.unlock_bytes_while_active = 0
        self.persist_while_active = False
        self.written: set[int] = set()
        self.vram = bytearray(0x10000)
        self.port_b_addr = 0
        self.dma_count = 0
        self.copies = 0
        self.lose_trigger = lose_trigger
        self.stall_dma = stall_dma
        self.hires_block = 0
        self.ram = bytearray(0x10000)

    def write_memory(self, address: str, data_hex: str) -> None:
        if self.stock:
            return
        for i, value in enumerate(bytes.fromhex(data_hex)):
            self._write(int(address, 16) + i, value)

    def _write(self, addr: int, value: int) -> None:
        if not _KAWARI_REGISTERS[0] <= addr <= _KAWARI_REGISTERS[1]:
            self.ram[addr] = value
            return
        self.written.add(addr)
        if addr == kawari.VIDEO_MEM_FLAGS:
            self.flag_writes.append(value)
            if self.active:
                if value in kawari.UNLOCK:
                    self.unlock_bytes_while_active += 1
                if value & kawari.FLAGS_DEACTIVATE:
                    self.active = False
                else:
                    self.persist_while_active |= bool(value & kawari.FLAGS_PERSIST)
                    self.flags = value
                return
            self._sequence = (self._sequence + bytes([value]))[-4:]
            if self._sequence == kawari.UNLOCK:
                self._sequence = b""
                if self.stale_unlocks:
                    self.stale_unlocks -= 1
                else:
                    self.active, self.flags = True, 0
        elif not self.active:
            return
        elif addr == kawari.VIDEO_MEM_1_ADDR:
            self.port_addr = (self.port_addr & 0xFF00) | value
        elif addr == kawari.VIDEO_MEM_1_ADDR + 1:
            self.port_addr = (self.port_addr & 0x00FF) | (value << 8)
        elif addr in (kawari.DMA_COUNT, kawari.DMA_COUNT + 1):
            shift = 8 * (addr - kawari.DMA_COUNT)
            self.dma_count = (self.dma_count & ~(0xFF << shift)) | (value << shift)
        elif addr == kawari.VIDEO_MEM_2_ADDR:
            self.port_b_addr = (self.port_b_addr & 0xFF00) | value
        elif addr == kawari.VIDEO_MEM_2_ADDR + 1:
            self.port_b_addr = (self.port_b_addr & 0x00FF) | (value << 8)
        elif addr == kawari.VIDEO_MEM_1_VAL and (
            self.flags & kawari.FLAGS_BOTH_PORTS_DMA == kawari.FLAGS_BOTH_PORTS_DMA
        ):
            if self.stall_dma:
                return
            if value == kawari.DMA_COPY_VMEM and not self.lose_trigger:
                self._copy()
            elif value == kawari.DMA_FILL_VMEM:
                for i in range(self.dma_count):
                    self.vram[(self.port_addr + i) & 0xFFFF] = self.port_b_addr & 0xFF
                self.dma_count = 0
            elif value == kawari.DMA_COPY_DRAM:
                bank = (3 - (self.ram[0xDD00] & 3)) * 0x4000
                for i in range(self.dma_count):
                    src = bank | ((self.port_b_addr + i) & 0x3FFF)
                    self.vram[(self.port_addr + i) & 0xFFFF] = self.ram[src]
                self.dma_count = 0
        elif addr == kawari.VIDEO_MEM_1_VAL and self.flags & kawari.FLAGS_OVERLAY:
            if self.port_addr == self.drop_offset:
                self.drop_offset = None
            elif self.port_addr == self.lose_offset:
                self.lose_offset = None
                self.losses += 1
            elif self._takes(self.port_addr & 0xFF):
                if self.port_addr == kawari.OVERLAY_COPROCESSOR_CONTROL:
                    self._control_coprocessor(value)
                self.overlay[self.port_addr & 0xFF] = value
        elif addr == kawari.VIDEO_MEM_1_VAL:
            self.vram[(self.port_addr + (self.dma_count & 0xFF)) & 0xFFFF] = value
            if self.flags & 0x03 == kawari.FLAGS_PORT_A_INC:
                self.port_addr = (self.port_addr + 1) & 0xFFFF
        elif addr == kawari.HIRES_MODE:
            self.hires_mode = value
        elif addr == kawari.HIRES_BLOCK:
            self.hires_block = value

    def _control_coprocessor(self, value: int) -> None:
        was_in_reset = self.overlay[kawari.OVERLAY_COPROCESSOR_CONTROL] & 1
        if was_in_reset and value == kawari.COPROCESSOR_RUNNING:
            start = self.overlay[kawari.OVERLAY_COPROCESSOR_START :][:2]
            speed = self.overlay[kawari.OVERLAY_COPROCESSOR_SPEED]
            self.coprocessor_starts.append((int.from_bytes(start, "little"), speed))

    def _copy(self) -> None:
        self.copies += 1
        for i in range(self.dma_count):
            value = self.vram[(self.port_b_addr + i) & 0xFFFF]
            if self.flags & kawari.FLAGS_OVERLAY:
                if self._takes((self.port_addr + i) & 0xFF):
                    self.overlay[(self.port_addr + i) & 0xFF] = value
            else:
                self.vram[(self.port_addr + i) & 0xFFFF] = value
        self.dma_count = 0

    def _takes(self, offset: int) -> bool:
        return self.composite_registers or not _is_composite(offset)

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        if not _KAWARI_REGISTERS[0] <= address <= _KAWARI_REGISTERS[1]:
            return bytes(self.ram[address : address + length])
        if self.stock or not self.active:
            return b"\xff" * length
        if address == kawari.VIDEO_MEM_FLAGS:
            return bytes([self.flags])
        if address == kawari.HIRES_MODE:
            return bytes([self.hires_mode])
        if address == kawari.DMA_COUNT:
            return self.dma_count.to_bytes(2, "little")[:length]
        if address == kawari.VIDEO_MEM_1_VAL and self.flags & kawari.FLAGS_OVERLAY:
            if self.overlay_reads_answered is not None:
                if self.overlay_reads_answered == 0:
                    return None
                self.overlay_reads_answered -= 1
            if self._takes(self.port_addr & 0xFF):
                self.last_read = self.overlay[self.port_addr & 0xFF]
            return bytes([self.last_read])
        if address == kawari.VIDEO_MEM_1_VAL and not self.flags & kawari.FLAGS_BOTH_PORTS_DMA:
            return bytes([self.vram[(self.port_addr + (self.dma_count & 0xFF)) & 0xFFFF]])
        return b"\xff" * length

    def flush(self) -> None:
        pass

    def write_loss_mark(self) -> int:
        return self.losses

    def writes_lost_since(self, mark: int) -> bool:
        return self.losses != mark

    def palette_6bit(self) -> list[int]:
        return [self.overlay[o] & kawari.CHANNEL_MAX for o in kawari._PALETTE_OFFSETS]

    def composite(self) -> list[int]:
        return list(self.overlay[kawari.OVERLAY_LUMA : kawari.OVERLAY_COMPOSITE_END])

    def commit(self) -> None:
        """Run the page flips' palette cue (modes_irq._PAGE_FLIP_CUE) on a
        6502 whose memory is this C64."""
        from py65.devices.mpu6502 import MPU
        from py65.memory import ObservableMemory

        from c64cast.video import modes_irq

        mem = ObservableMemory()
        cue = modes_irq.PALETTE_CUE_ADDR
        mem[cue] = self.ram[cue]
        mem.subscribe_to_write(range(0xD000, 0xD100), lambda a, v: self._write(a, v))
        mem.subscribe_to_write([cue], lambda a, v: self.ram.__setitem__(a, v))
        code = modes_irq._PAGE_FLIP_CUE
        for i, b in enumerate(code):
            mem[0x1000 + i] = b
        mpu = MPU(memory=mem)
        mpu.pc = 0x1000
        while mpu.pc != 0x1000 + len(code):
            mpu.step()

    def cue(self) -> None:
        """What a cued frame's tracker write leaves in RAM."""
        from c64cast.video import modes_irq

        self.ram[modes_irq.PALETTE_CUE_ADDR] = 1


_KAWARI_REGISTERS = (0xD02F, 0xD03F)


def _is_composite(offset: int) -> bool:
    return kawari.OVERLAY_LUMA <= offset < kawari.OVERLAY_COMPOSITE_END


class ProbeTest(unittest.TestCase):
    def test_reads_what_the_kawari_says_about_itself(self):
        found = kawari.probe(FakeKawari())  # type: ignore[arg-type]
        assert found is not None
        info = found.info
        self.assertEqual(info.model, "6567R8")
        self.assertEqual(info.version, (1, 17))
        self.assertEqual(info.variant, "MAINLG")
        self.assertTrue(info.configurable_rgb)
        self.assertEqual(len(info.palette_rgb), 16)
        self.assertEqual(info.palette_rgb[1], (255, 255, 255))
        self.assertEqual(info.palette_rgb[2], (174, 40, 40))

    def test_without_the_capability_the_palette_is_not_configurable(self):
        found = kawari.probe(FakeKawari(cap_lo=0b11000110))
        assert found is not None
        self.assertFalse(found.info.configurable_rgb)

    def test_a_second_unlock_after_a_stale_one_still_reads(self):
        self.assertIsNotNone(kawari.probe(FakeKawari(stale_unlocks=1)))

    def test_an_already_active_kawari_is_not_sent_the_unlock(self):
        bus = FakeKawari(active=True)
        self.assertIsNotNone(kawari.probe(bus))
        self.assertEqual(bus.unlock_bytes_while_active, 0)
        self.assertFalse(bus.persist_while_active)

    def test_leaves_the_extra_registers_locked(self):
        bus = FakeKawari()
        kawari.probe(bus)
        self.assertFalse(bus.active)
        self.assertEqual(bus.flag_writes[-1], kawari.FLAGS_DEACTIVATE)

    def test_a_hires_mode_left_on_is_turned_off(self):
        bus = FakeKawari(hires_mode=0x90)
        with self.assertLogs("c64cast.hw.kawari", level="INFO"):
            kawari.probe(bus)
        self.assertEqual(bus.hires_mode, 0)

    def test_a_stock_vic_is_not_a_kawari(self):
        bus = FakeKawari(stock=True)
        self.assertIsNone(kawari.probe(bus))

    def test_an_unknown_chip_model_is_not_read(self):
        bus = FakeKawari(model=len(kawari.CHIP_MODELS), hires_mode=0x90)
        self.assertIsNone(kawari.probe(bus))
        self.assertEqual(bus.hires_mode, 0x90)

    def test_an_unanswered_chip_model_read_is_no_answer_and_relocks(self):
        bus = FakeKawari(overlay_reads_answered=0)
        self.assertIsNone(kawari.probe(bus))
        self.assertFalse(bus.active)

    def test_an_unanswered_palette_byte_is_no_answer_and_relocks(self):
        bus = FakeKawari(overlay_reads_answered=20)
        self.assertIsNone(kawari.probe(bus))
        self.assertFalse(bus.active)

    def test_a_backend_that_cannot_read_is_no_answer(self):
        bus = SimpleNamespace(
            write_memory=lambda a, d: None,
            read_memory=lambda *a, **k: None,
            flush=lambda: None,
        )
        self.assertIsNone(kawari.probe(bus))  # type: ignore[arg-type]


class WritePaletteTest(unittest.TestCase):
    def setUp(self):
        self.bus = FakeKawari()
        found = kawari.probe(self.bus)
        assert found is not None
        self.chip = found
        self.table = [(7 * i) % 64 for i in range(kawari.PALETTE_CHANNELS)]

    def test_writes_every_channel_and_reads_it_back(self):
        self.assertEqual(self.chip.write_palette(self.table), tuple(self.table))
        self.assertEqual(self.bus.palette_6bit(), self.table)

    def test_never_persists_and_locks_again(self):
        self.chip.write_palette(self.table)
        self.assertFalse(self.bus.persist_while_active)
        self.assertFalse(self.bus.active)

    def test_touches_no_register_past_port_a(self):
        self.bus.written.clear()
        self.chip.write_palette(self.table)
        self.assertLessEqual(
            self.bus.written,
            {
                kawari.VIDEO_MEM_FLAGS,
                kawari.VIDEO_MEM_1_ADDR,
                kawari.VIDEO_MEM_1_ADDR + 1,
                kawari.VIDEO_MEM_1_VAL,
            },
        )

    def test_a_dropped_write_shows_in_the_read_back(self):
        self.bus.drop_offset = kawari.OVERLAY_PALETTE_RGB + 1
        back = self.chip.write_palette(self.table)
        self.assertNotEqual(back, tuple(self.table))

    def test_without_a_read_back_only_the_activation_is_read(self):
        with mock.patch.object(self.bus, "read_memory", wraps=self.bus.read_memory) as read:
            self.assertEqual(
                self.chip.write_palette(self.table, read_back=False), tuple(self.table)
            )
        self.assertEqual({call.args[0] for call in read.call_args_list}, {kawari.VIDEO_MEM_FLAGS})
        self.assertEqual(self.bus.palette_6bit(), self.table)

    def test_a_kawari_that_will_not_activate_is_no_answer(self):
        self.bus.stock = True
        self.assertIsNone(self.chip.write_palette(self.table))


class CompositeProbeTest(unittest.TestCase):
    def test_reads_the_composite_values_when_the_registers_take_a_write(self):
        bus = FakeKawari()
        found = kawari.probe(bus)
        assert found is not None
        self.assertEqual(found.info.composite, tuple(_COMPOSITE))
        self.assertEqual(found.info.between, tuple(bus.overlay[0x80:0xA0]))

    def test_registers_that_ignore_a_write_are_left_alone(self):
        found = kawari.probe(FakeKawari(composite_registers=False))
        assert found is not None
        self.assertIsNone(found.info.composite)

    def test_a_kawari_without_composite_output_is_not_asked(self):
        found = kawari.probe(FakeKawari(cap_lo=0b11001010))
        assert found is not None
        self.assertIsNone(found.info.composite)

    def test_an_unanswered_composite_read_leaves_the_composite_output_alone(self):
        # 84 reads describe the Kawari, 80 more its composite values and the
        # bytes between, and the 165th is the register the write test flips.
        for answered in (100, 164):
            with self.subTest(answered=answered):
                bus = FakeKawari(overlay_reads_answered=answered)
                found = kawari.probe(bus)
                assert found is not None
                self.assertIsNone(found.info.composite)
                self.assertEqual(bus.composite(), _COMPOSITE)

    def test_the_probe_leaves_the_composite_values_as_they_were(self):
        bus = FakeKawari()
        kawari.probe(bus)
        self.assertEqual(bus.composite(), _COMPOSITE)
        self.assertFalse(bus.persist_while_active)


class WriteCompositeTest(unittest.TestCase):
    def setUp(self):
        self.bus = FakeKawari()
        found = kawari.probe(self.bus)
        assert found is not None
        self.chip = found
        self.table = [(7 * i) % 64 for i in range(kawari.PALETTE_CHANNELS)]
        self.composite = [20 + i for i in range(16)] + [16 * i for i in range(16)] + list(range(16))

    def test_writes_both_tables_and_reads_them_back(self):
        back = self.chip.write_palette(self.table, self.composite)
        self.assertEqual(back, (*self.table, *self.composite))
        self.assertEqual(self.bus.composite(), self.composite)

    def test_a_dropped_composite_write_shows_in_the_read_back(self):
        self.bus.drop_offset = kawari.OVERLAY_PHASE + 3
        back = self.chip.write_palette(self.table, self.composite)
        self.assertNotEqual(back, (*self.table, *self.composite))


def _a_kawari(fake: FakeKawari) -> kawari.Kawari:
    found = kawari.probe(fake)
    assert found is not None
    return found


class HiresTest(unittest.TestCase):
    def test_the_hires_capability_is_bit_7(self):
        self.assertTrue(_a_kawari(FakeKawari()).info.has_hires)
        self.assertFalse(_a_kawari(FakeKawari(cap_lo=0b01001110)).info.has_hires)

    def test_entering_shows_the_block_and_stays_active(self):
        fake = FakeKawari()
        self.assertTrue(_a_kawari(fake).enter_hires(kawari.HIRES_160X200, 2))
        self.assertEqual((fake.hires_mode, fake.hires_block), (kawari.HIRES_160X200, 2))
        self.assertTrue(fake.active)

    def test_leaving_turns_hires_off_and_locks(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        found.enter_hires(kawari.HIRES_160X200, 1)
        found.leave_hires()
        self.assertEqual((fake.hires_mode, fake.hires_block, fake.active), (0, 0, False))

    def test_a_kawari_that_will_not_activate_does_nothing(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        fake.stock = True
        self.assertFalse(found.enter_hires(kawari.HIRES_160X200, 1))
        self.assertFalse(found.fill_vram(0, 16, 0))

    def test_a_fill_sets_only_its_range(self):
        fake = FakeKawari()
        self.assertTrue(_a_kawari(fake).fill_vram(0x4000, 0x10, 0xAB))
        self.assertEqual(fake.vram[0x3FFF:0x4011], b"\0" + b"\xab" * 0x10 + b"\0")

    def test_a_copy_reads_its_source_from_any_bank(self):
        fake = FakeKawari()
        _a_kawari(fake).enter_hires(kawari.HIRES_160X200, 1)
        for src in (0x2000, 0x6000, 0xA000, 0xE000):
            with self.subTest(src=hex(src)):
                fake.ram[src : src + 4] = bytes([src >> 8, 2, 3, 4])
                for address, data in kawari.dram_copy_spans(src, 0x8000, 4):
                    fake.write_memory(f"{address:04X}", data.hex())
                self.assertEqual(fake.vram[0x8000:0x8004], bytes([src >> 8, 2, 3, 4]))

    def test_a_fill_outside_hires_locks_the_registers_again(self):
        for stall in (False, True):
            with self.subTest(stall=stall), mock.patch.object(kawari, "DMA_WAIT_S", 0.01):
                fake = FakeKawari(stall_dma=stall)
                self.assertEqual(_a_kawari(fake).fill_vram(0x4000, 4, 0), not stall)
                self.assertFalse(fake.active)

    def test_leaving_turns_hires_off_after_a_lost_write(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        found.enter_hires(kawari.HIRES_160X200, 1)
        write = fake.write_memory
        lost: list[str] = []

        def lossy(address: str, data_hex: str) -> None:
            if int(address, 16) == kawari.HIRES_MODE and not lost:
                lost.append(data_hex)
            else:
                write(address, data_hex)

        with mock.patch.object(fake, "write_memory", lossy):
            found.leave_hires()
        self.assertTrue(lost)
        self.assertEqual((fake.hires_mode, fake.active), (0, False))

    def test_leaving_over_a_dead_link_says_the_picture_may_stay(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        found.enter_hires(kawari.HIRES_160X200, 1)
        with (
            mock.patch.object(fake, "read_memory", return_value=None),
            mock.patch.object(fake, "write_memory"),
            self.assertLogs("c64cast.hw.kawari", "WARNING") as cm,
        ):
            found.leave_hires()
        self.assertIn("hires", cm.output[0])

    def test_leaving_selects_vic_bank_0_behind_a_late_palette(self):
        # A video's shot pusher stops after its display mode is torn down, so
        # it can stage a palette once the flip IRQ's teardown has pinned bank 0.
        fake = FakeKawari()
        found = _a_kawari(fake)
        found.enter_hires(kawari.HIRES_160X200, 1)
        fake.ram[CIA2.PORT_A] = CIA2.PORT_A_BANK_0
        self.assertTrue(found.stage_palette([0] * kawari.PALETTE_CHANNELS, lambda: False))
        found.leave_hires()
        self.assertEqual(fake.ram[CIA2.PORT_A], CIA2.PORT_A_BANK_0)

    def test_a_table_staged_and_never_copied_does_not_shift_the_next_one(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        composite = tuple(_COMPOSITE)
        self.assertTrue(
            found.stage_palette([9] * kawari.PALETTE_CHANNELS, lambda: False, composite)
        )
        found.drop_palette()
        table = list(range(kawari.PALETTE_CHANNELS))
        self.assertTrue(found.stage_palette(table, lambda: False, composite))
        fake.cue()
        fake.commit()
        self.assertEqual(fake.palette_6bit(), table)

    def test_an_unanswered_read_sends_no_unlock_to_active_registers(self):
        fake = FakeKawari()
        found = _a_kawari(fake)
        found.enter_hires(kawari.HIRES_160X200, 1)
        read = fake.read_memory
        answers = iter([None])
        with mock.patch.object(
            fake, "read_memory", lambda a, n, timeout=1.0: next(answers, read(a, n))
        ):
            self.assertIsNotNone(found.write_palette([0] * kawari.PALETTE_CHANNELS))
        self.assertEqual(fake.unlock_bytes_while_active, 0)

    def test_an_unanswered_read_costs_no_unlock_sequence(self):
        fake = FakeKawari(stale_unlocks=1)
        read = fake.read_memory
        answers = iter([None])
        with mock.patch.object(
            fake, "read_memory", lambda a, n, timeout=1.0: next(answers, read(a, n))
        ):
            self.assertIsNotNone(kawari.probe(fake))

    def test_a_dma_that_never_finishes_gives_up(self):
        fake = FakeKawari(stall_dma=True)
        found = _a_kawari(fake)
        with mock.patch.object(kawari, "DMA_WAIT_S", 0.01):
            self.assertFalse(found.fill_vram(0, 4, 0))


class CoprocessorTest(unittest.TestCase):
    """The 6502 co-processor in a Kawari on firmware 1.20 or later."""

    CONTROL = kawari.OVERLAY_COPROCESSOR_CONTROL

    def found(self, **options) -> tuple[FakeKawari, kawari.Kawari]:
        bus = FakeKawari(cap_hi=kawari.CAP_HI_COPROCESSOR, **options)
        found = kawari.probe(bus)
        assert found is not None
        return bus, found

    def test_the_capability_is_cap_hi_bit_0(self):
        self.assertTrue(self.found()[1].info.has_coprocessor)
        without = kawari.probe(FakeKawari(cap_hi=0b10))
        assert without is not None
        self.assertFalse(without.info.has_coprocessor)

    def test_a_program_left_running_is_stopped_at_the_probe(self):
        bus = FakeKawari(cap_hi=kawari.CAP_HI_COPROCESSOR)
        bus.overlay[self.CONTROL] = kawari.COPROCESSOR_RUNNING
        kawari.probe(bus)
        self.assertEqual(bus.overlay[self.CONTROL], kawari.COPROCESSOR_IN_RESET)

    def test_the_probe_leaves_the_control_byte_of_a_board_without_one_alone(self):
        bus = FakeKawari()
        bus.overlay[self.CONTROL] = 0x55
        kawari.probe(bus)
        self.assertEqual(bus.overlay[self.CONTROL], 0x55)

    def test_starting_runs_from_the_address_at_full_speed(self):
        bus, found = self.found()
        self.assertTrue(found.start_coprocessor(0x7E12))
        self.assertEqual(bus.coprocessor_starts, [(0x7E12, kawari.COPROCESSOR_FULL_SPEED)])

    def test_starting_again_resets_a_running_program(self):
        bus, found = self.found()
        found.start_coprocessor(0x0200)
        found.start_coprocessor(0x0300)
        self.assertEqual([address for address, _speed in bus.coprocessor_starts], [0x0200, 0x0300])

    def test_stopping_holds_it_in_reset(self):
        bus, found = self.found()
        found.start_coprocessor(0x0200)
        self.assertTrue(found.stop_coprocessor())
        self.assertEqual(bus.overlay[self.CONTROL], kawari.COPROCESSOR_IN_RESET)

    def test_outside_hires_the_registers_are_locked_again(self):
        bus, found = self.found()
        found.start_coprocessor(0x0200)
        self.assertFalse(bus.active)

    def test_during_hires_the_ports_go_back_to_dma(self):
        bus, found = self.found()
        found.enter_hires(kawari.HIRES_160X200, 1)
        found.start_coprocessor(0x0200)
        self.assertEqual(bus.flags, kawari.FLAGS_BOTH_PORTS_DMA)
        self.assertIsNotNone(found.read_vram(0x0200))
        self.assertEqual(bus.flags, kawari.FLAGS_BOTH_PORTS_DMA)

    def test_loaded_bytes_read_back_from_video_memory(self):
        bus, found = self.found()
        found.enter_hires(kawari.HIRES_160X200, 1)
        self.assertTrue(found.load_vram(0x0200, b"\xa9\x01\x60", 0x6000))
        self.assertEqual(bus.vram[0x0200:0x0203], b"\xa9\x01\x60")
        self.assertEqual([found.read_vram(0x0200 + i) for i in range(3)], [0xA9, 0x01, 0x60])

    def test_a_read_is_not_offset_by_a_count_left_in_the_index_registers(self):
        bus, found = self.found()
        found.stage_palette([0] * kawari.PALETTE_CHANNELS, stop=lambda: False)
        found.drop_palette()
        self.assertEqual(bus.dma_count, kawari.PALETTE_BYTES)
        bus.vram[0x0200] = 0xA5
        self.assertEqual(found.read_vram(0x0200), 0xA5)

    def test_an_unanswered_read_is_none(self):
        bus, found = self.found()
        answer = bus.read_memory

        def unanswered(address: int, length: int) -> bytes | None:
            return None if address == kawari.VIDEO_MEM_1_VAL else answer(address, length)

        with mock.patch.object(bus, "read_memory", unanswered):
            self.assertIsNone(found.read_vram(0x0200))
        self.assertFalse(bus.active)

    def test_a_kawari_that_will_not_activate_fails_every_operation(self):
        bus, found = self.found()
        bus.stock = True
        self.assertIsNone(found.read_vram(0x0200))
        self.assertFalse(found.start_coprocessor(0x0200))
        self.assertFalse(found.stop_coprocessor())

    def test_a_load_the_link_lost_copies_nothing(self):
        bus, found = self.found()
        found.enter_hires(kawari.HIRES_160X200, 1)
        with mock.patch.object(bus, "write_memory"):
            self.assertFalse(found.load_vram(0x0200, b"\xa9\x01", 0x6000))
        self.assertEqual(bus.vram[0x0200:0x0202], b"\0\0")

    def test_a_load_whose_copy_never_finishes_fails(self):
        _bus, found = self.found(stall_dma=True)
        found.enter_hires(kawari.HIRES_160X200, 1)
        with mock.patch.object(kawari, "DMA_WAIT_S", 0.0):
            self.assertFalse(found.load_vram(0x0200, b"\xa9", 0x6000))


class HiresPaletteTest(unittest.TestCase):
    """The palette while a hires picture shows: every operation leaves the
    registers active with both ports set to DMA, which the flip IRQ needs."""

    def setUp(self):
        self.bus = FakeKawari()
        self.chip = _a_kawari(self.bus)
        self.chip.enter_hires(kawari.HIRES_160X200, 1)
        self.channels = [(i * 5) % 64 for i in range(kawari.PALETTE_CHANNELS)]
        self.composite = [20 + i for i in range(16)] + [16 * i for i in range(16)] + list(range(16))
        self._assert_ready_for_flips()

    def _assert_ready_for_flips(self):
        self.assertTrue(self.bus.active)
        self.assertEqual(self.bus.flags, kawari.FLAGS_BOTH_PORTS_DMA)

    def _flip_with_a_cue(self):
        from c64cast.hw.asm6502 import assemble

        code = assemble(kawari.COPY_HIRES_PALETTE_ASM, 0)
        a = at = 0
        while at < len(code):
            operand = code[at + 1] | code[at + 2] << 8
            if code[at] == 0xA9:  # LDA #
                a, at = code[at + 1], at + 2
            elif code[at] == 0xAD:  # LDA absolute
                a, at = self.bus.ram[operand], at + 3
            else:
                self.assertEqual(code[at], 0x8D)  # STA absolute
                self.bus._write(operand, a)
                at += 3

    def test_a_written_palette_lands_and_flips_go_on(self):
        self.assertEqual(
            self.chip.write_palette(self.channels, self.composite),
            (*self.channels, *self.composite),
        )
        self._assert_ready_for_flips()

    def test_a_palette_is_not_written_over_a_running_copy(self):
        self.bus.dma_count = 8000
        with mock.patch.object(kawari, "DMA_WAIT_S", 0.01):
            self.assertIsNone(self.chip.write_palette(self.channels))
        self._assert_ready_for_flips()

    def test_a_staged_palette_shows_at_the_cued_flip(self):
        spare_and_between = (*kawari._SPARE_OFFSETS, *kawari._BETWEEN_OFFSETS)
        kept = [self.bus.overlay[o] for o in spare_and_between]
        before = self.bus.palette_6bit()
        for composite, shown in ((None, _COMPOSITE), (self.composite, self.composite)):
            with self.subTest(composite=composite is not None):
                self.assertTrue(self.chip.stage_palette(self.channels, lambda: False, composite))
                self._assert_ready_for_flips()
                self.assertEqual(self.bus.palette_6bit(), before)
                # A frame's copy reuses every register between the staging and
                # the cue.
                for address, data in kawari.dram_copy_spans(0xE000, 0x4000, 8000):
                    self.bus.write_memory(f"{address:04X}", data.hex())
                self._flip_with_a_cue()
                self.assertEqual(self.bus.palette_6bit(), self.channels)
                self.assertEqual(self.bus.composite(), shown)
                self.assertEqual([self.bus.overlay[o] for o in spare_and_between], kept)
                self.assertTrue(self.chip.check_palette(self.channels, composite))
                self.assertTrue(self.bus.active)
                self.chip.write_palette(before)

    def test_staging_waits_for_a_running_copy(self):
        self.bus.dma_count = 8000
        with mock.patch.object(kawari, "DMA_WAIT_S", 0.01):
            self.assertFalse(self.chip.stage_palette(self.channels, lambda: False))
        self.assertEqual(self.bus.dma_count, 8000)

    def test_a_table_the_link_lost_is_not_staged(self):
        write = self.bus.write_memory

        def lossy(address: str, data_hex: str) -> None:
            if int(address, 16) != kawari.HIRES_PALETTE_STAGING:
                write(address, data_hex)

        with mock.patch.object(self.bus, "write_memory", lossy):
            self.assertFalse(self.chip.stage_palette(self.channels, lambda: False))

    def test_a_dropped_palette_leaves_the_registers_active(self):
        self.chip.drop_palette()
        self._assert_ready_for_flips()


class _KawariApi(FakeKawari):
    profile = SimpleNamespace(supports_read=True, supports_system_mode=False, family="tr")
    kawari: kawari.Kawari | None = None


class AutoPaletteTest(unittest.TestCase):
    def setUp(self):
        from c64cast.video import palette as pal

        before = pal.C64_PALETTE_BGR.copy(), pal.active_host_palette_name()
        self.addCleanup(lambda: pal.set_host_palette(before[0], name=before[1]))
        hw_provision.forget_resolved_palette()
        self.addCleanup(hw_provision.forget_resolved_palette)
        env = mock.patch.dict(os.environ, {"C64CAST_DATA_DIR": tempfile.mkdtemp()})
        env.start()
        self.addCleanup(env.stop)
        self.pal = pal

    def test_auto_takes_a_kawaris_live_palette_as_bgr(self):
        hw_provision.resolve_palette(Config(), _KawariApi())
        self.assertTrue(self.pal.active_host_palette_name().startswith("kawari-live:"))
        self.assertEqual(tuple(self.pal.C64_PALETTE_BGR[2]), (40.0, 40.0, 174.0))

    def test_a_configured_palette_still_finds_the_kawari(self):
        cfg = Config()
        cfg.hardware.host_palette = "pepto"
        api = _KawariApi()
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO"):
            hw_provision.resolve_palette(cfg, api)
        self.assertIsInstance(api.kawari, kawari.Kawari)
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_auto_assumes_pepto_for_a_stock_vic(self):
        hw_provision.resolve_palette(Config(), _KawariApi(stock=True))
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_a_backend_without_reads_asks_nothing(self):
        api = _KawariApi()
        api.profile = SimpleNamespace(supports_read=False, supports_system_mode=False)
        hw_provision.resolve_palette(Config(), api)
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")
        self.assertEqual(api.flag_writes, [])

    def test_skip_probe_asks_nothing(self):
        cfg = Config()
        cfg.debug.skip_probe = True
        api = _KawariApi()
        hw_provision.resolve_palette(cfg, api)
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")
        self.assertEqual(api.flag_writes, [])


def _bgr(rgb6: list[tuple[int, int, int]]) -> np.ndarray:
    return np.asarray(
        [[kawari.to_8bit(b), kawari.to_8bit(g), kawari.to_8bit(r)] for r, g, b in rgb6],
        dtype=np.uint8,
    )


class KawariWriterTest(unittest.TestCase):
    def setUp(self):
        self.bus = FakeKawari()
        found = kawari.probe(self.bus)
        assert found is not None
        self.chip = found
        self.record = Path(tempfile.mkdtemp()) / "kawari-palette.json"
        self.machine = _bgr(_PALETTE_6BIT)
        self.scene = self.machine.copy()
        self.scene[8] = (kawari.to_8bit(10), kawari.to_8bit(30), kawari.to_8bit(60))

    def _writer(self) -> hp.KawariPaletteWriter:
        return hp.KawariPaletteWriter(self.chip, self.record, playback_reads=self.bus)

    def test_the_machine_palette_is_the_one_found_at_startup(self):
        machine = self._writer().read_machine()
        assert machine is not None
        np.testing.assert_array_equal(machine, self.machine)

    def test_a_push_lands_in_six_bits_and_reads_back(self):
        self.assertTrue(self._writer().push(self.scene))
        self.assertEqual(self.bus.palette_6bit()[24:27], [60, 30, 10])

    def test_a_push_over_playback_reads_reads_every_register_back(self):
        with mock.patch.object(self.bus, "read_memory", wraps=self.bus.read_memory) as read:
            self._writer().push(self.scene)
        overlay_reads = [c for c in read.call_args_list if c.args[0] == kawari.VIDEO_MEM_1_VAL]
        self.assertEqual(len(overlay_reads), kawari.PALETTE_CHANNELS + kawari.COMPOSITE_BYTES)

    def test_a_push_without_playback_reads_reads_no_register_back(self):
        writer = hp.KawariPaletteWriter(self.chip, self.record, playback_reads=None)
        with mock.patch.object(self.bus, "read_memory", wraps=self.bus.read_memory) as read:
            self.assertTrue(writer.push(self.scene))
        self.assertEqual({call.args[0] for call in read.call_args_list}, {kawari.VIDEO_MEM_FLAGS})
        self.assertEqual(self.bus.palette_6bit()[24:27], [60, 30, 10])

    def test_a_write_lost_without_playback_reads_fails_the_push(self):
        self.bus.lose_offset = kawari.OVERLAY_PALETTE_RGB + 4 * 8
        writer = hp.KawariPaletteWriter(self.chip, self.record, playback_reads=None)
        self.assertFalse(writer.push(self.scene))

    def test_a_write_the_link_dropped_fails_the_push(self):
        self.bus.drop_offset = kawari.OVERLAY_PALETTE_RGB + 4 * 8
        self.assertFalse(self._writer().push(self.scene))

    def test_a_pushed_table_is_recorded_and_putting_the_machines_back_clears_it(self):
        writer = self._writer()
        writer.push(self.scene)
        saved = json.loads(self.record.read_text())
        np.testing.assert_array_equal(saved["shows"], [self.scene])
        np.testing.assert_array_equal(saved["machine"], self.machine)
        writer.push(self.machine)
        self.assertFalse(self.record.exists())

    def test_a_run_that_died_has_its_palette_put_back(self):
        self._writer().push(self.scene)
        found = kawari.probe(self.bus)
        assert found is not None
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            back = hp.put_back_a_dead_runs_kawari_palette(found, self.record)
        assert back is not None
        np.testing.assert_array_equal(hp._kawari_bgr(back), self.machine)
        self.assertEqual(self.bus.palette_6bit(), [c & 63 for rgb in _PALETTE_6BIT for c in rgb])
        self.assertFalse(self.record.exists())

    def test_a_record_still_matching_the_machine_is_not_taken_as_its_palette(self):
        self._writer().push(self.scene)
        found = kawari.probe(self.bus)
        assert found is not None
        self.assertIsNone(
            hp.KawariPaletteWriter(found, self.record, playback_reads=self.bus).read_machine()
        )
        self.assertTrue(self.record.exists())

    def test_an_unreadable_record_is_ignored(self):
        self.record.write_text("{")
        self.assertIsNone(hp.put_back_a_dead_runs_kawari_palette(self.chip, self.record))

    def test_a_record_the_machine_no_longer_matches_is_dropped(self):
        self.record.write_text(
            json.dumps({"machine": self.scene.tolist(), "shows": self.scene.tolist()})
        )
        machine = self._writer().read_machine()
        assert machine is not None
        np.testing.assert_array_equal(machine, self.machine)
        self.assertFalse(self.record.exists())


class KawariCompositeWriterTest(unittest.TestCase):
    """A Kawari whose composite registers take a write gets each table on
    both outputs."""

    def setUp(self):
        self.bus = FakeKawari()
        found = kawari.probe(self.bus)
        assert found is not None
        self.chip = found
        self.record = Path(tempfile.mkdtemp()) / "kawari-palette.json"
        self.machine = _bgr(_PALETTE_6BIT)
        self.scene = self.machine.copy()
        self.scene[8] = (kawari.to_8bit(10), kawari.to_8bit(30), kawari.to_8bit(60))
        self.writer = hp.KawariPaletteWriter(self.chip, self.record, playback_reads=self.bus)

    def _model_for(self, table_bgr: np.ndarray) -> list[int]:
        model = CompositeModel(self.chip.info.palette_rgb, _COMPOSITE)
        return list(model.composite_for(table_bgr[:, ::-1]))

    def test_a_push_sends_the_composite_values_its_colors_need(self):
        self.assertTrue(self.writer.push(self.scene))
        self.assertEqual(self.bus.composite(), self._model_for(self.scene))
        self.assertNotEqual(self.bus.composite(), _COMPOSITE)

    def test_pushing_the_machines_table_back_restores_its_composite_values(self):
        self.writer.push(self.scene)
        self.writer.push(self.machine)
        self.assertEqual(self.bus.composite(), _COMPOSITE)

    def test_a_dropped_composite_write_fails_the_push(self):
        self.bus.drop_offset = kawari.OVERLAY_LUMA + 8
        self.assertFalse(self.writer.push(self.scene))

    def test_without_composite_registers_only_the_rgb_table_changes(self):
        bus = FakeKawari(composite_registers=False)
        found = kawari.probe(bus)
        assert found is not None
        writer = hp.KawariPaletteWriter(found, self.record, playback_reads=bus)
        self.assertTrue(writer.push(self.scene))
        self.assertEqual(bus.composite(), _COMPOSITE)
        self.assertNotIn("machine_composite", json.loads(self.record.read_text()))

    def test_without_composite_registers_a_shot_copies_only_the_rgb_table(self):
        bus = FakeKawari(composite_registers=False)
        found = kawari.probe(bus)
        assert found is not None
        writer = hp.KawariPaletteWriter(found, self.record, playback_reads=bus)
        between = bytes(bus.overlay[0x80:0xA0])
        writer.load(self.scene, lambda: False)
        bus.cue()
        writer.go(True)
        bus.commit()
        writer.ack(True)
        self.assertEqual(bus.palette_6bit(), hp._kawari_channels(self.scene))
        self.assertEqual(bytes(bus.overlay[0x80:0xA0]), between)
        self.assertEqual(bus.composite(), _COMPOSITE)

    def test_staging_both_tables_takes_longer_to_load(self):
        self.assertEqual(self.writer.load_time_s, hp.COMPOSITE_LOAD_TIME_S)
        bus = FakeKawari(composite_registers=False)
        found = kawari.probe(bus)
        assert found is not None
        rgb_only = hp.KawariPaletteWriter(found, self.record, playback_reads=bus)
        self.assertLess(rgb_only.load_time_s, hp.COMPOSITE_LOAD_TIME_S)

    def test_a_run_that_died_has_its_composite_values_put_back(self):
        self.writer.push(self.scene)
        self.assertEqual(json.loads(self.record.read_text())["machine_composite"], _COMPOSITE)
        found = kawari.probe(self.bus)
        assert found is not None
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            back = hp.put_back_a_dead_runs_kawari_palette(found, self.record)
        assert back is not None
        self.assertEqual(self.bus.composite(), _COMPOSITE)
        self.assertEqual(back.info.composite, tuple(_COMPOSITE))

    def test_a_record_with_a_short_composite_list_is_ignored(self):
        self.writer.push(self.scene)
        saved = json.loads(self.record.read_text())
        saved["machine_composite"] = saved["machine_composite"][:-1]
        self.record.write_text(json.dumps(saved))
        found = kawari.probe(self.bus)
        assert found is not None
        self.assertIsNone(hp.put_back_a_dead_runs_kawari_palette(found, self.record))

    def test_a_dead_runs_palette_goes_back_where_the_composite_registers_no_longer_take_a_write(
        self,
    ):
        self.writer.push(self.scene)
        self.bus.composite_registers = False
        found = kawari.probe(self.bus)
        assert found is not None
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            back = hp.put_back_a_dead_runs_kawari_palette(found, self.record)
        assert back is not None
        self.assertIsNone(back.info.composite)
        np.testing.assert_array_equal(hp._kawari_bgr(back), self.machine)
        self.assertFalse(self.record.exists())

    def test_a_shot_changes_both_tables_in_one_copy(self):
        self.writer.load(self.scene, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        self.bus.commit()
        self.writer.ack(True)
        self.assertEqual(self.bus.copies, 1)
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.scene))
        self.assertEqual(self.bus.composite(), self._model_for(self.scene))

    def test_a_shots_copy_leaves_the_bytes_between_the_tables_as_they_were(self):
        between = bytes(self.bus.overlay[0x80:0xA0])
        self.writer.load(self.scene, lambda: False)
        self.bus.cue()
        self.bus.commit()
        self.assertEqual(bytes(self.bus.overlay[0x80:0xA0]), between)

    def test_a_composite_value_the_copy_lost_fails_the_ack(self):
        self.writer.load(self.scene, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        self.bus.commit()
        self.bus.overlay[kawari.OVERLAY_AMPLITUDE + 8] ^= 1
        with self.assertRaises(RuntimeError):
            self.writer.ack(True)


class ShotPushTest(unittest.TestCase):
    """A shot's table: staged by `load`, copied in by the commit that shows
    the cued frame, checked by `ack`."""

    def setUp(self):
        self.bus = FakeKawari()
        found = kawari.probe(self.bus)
        assert found is not None
        self.chip = found
        self.record = Path(tempfile.mkdtemp()) / "kawari-palette.json"
        self.machine = _bgr(_PALETTE_6BIT)
        self.shot = self.machine.copy()
        self.shot[5] = (kawari.to_8bit(1), kawari.to_8bit(2), kawari.to_8bit(3))
        self.shot[9] = (kawari.to_8bit(40), kawari.to_8bit(50), kawari.to_8bit(60))
        self.writer = hp.KawariPaletteWriter(self.chip, self.record, playback_reads=self.bus)

    def _record_shows(self) -> list[np.ndarray]:
        return [np.asarray(t) for t in json.loads(self.record.read_text())["shows"]]

    def _show_shot(self) -> None:
        self.writer.load(self.shot, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        self.bus.commit()

    def _cue_state(self) -> bytes:
        start = modes_irq.PALETTE_CUE_STATE_ADDR
        return bytes(self.bus.ram[start : start + modes_irq.PALETTE_CUE_STATE_LEN])

    def test_a_shot_changes_the_palette_and_leaves_the_kawari_locked(self):
        self.assertTrue(self.writer.load(self.shot, lambda: False))
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.machine))
        self.bus.cue()
        self.writer.go(True)
        self.bus.commit()
        self.writer.ack(True)
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.shot))
        self.assertEqual(self.bus.copies, 1)
        self.assertFalse(self.bus.active)
        self.assertFalse(self.bus.persist_while_active)

    def test_the_palette_waits_for_the_commit_that_shows_the_cued_frame(self):
        self.writer.load(self.shot, lambda: False)
        self.writer.go(True)
        self.bus.commit()
        self.assertEqual(self.bus.copies, 0, "a commit with no cue started the copy")
        self.bus.cue()
        self.assertEqual(self.bus.copies, 0, "the cue alone started the copy")
        self.bus.commit()
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.shot))
        self.assertEqual(self._cue_state(), bytes(modes_irq.PALETTE_CUE_STATE_LEN))

    def test_the_ack_waits_for_the_commit(self):
        self.writer.load(self.shot, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        with mock.patch.object(hp.time, "sleep", side_effect=lambda _s: self.bus.commit()) as nap:
            self.writer.ack(True)
        nap.assert_called()
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.shot))

    def test_a_cue_the_c64_never_takes_fails_the_ack_and_is_withdrawn(self):
        self.writer.load(self.shot, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        with mock.patch.object(hp, "COPY_WAIT_S", 0.0), self.assertRaises(RuntimeError):
            self.writer.ack(True)
        self.assertEqual(self._cue_state(), bytes(modes_irq.PALETTE_CUE_STATE_LEN))
        self.assertFalse(self.bus.active)
        self.bus.commit()
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.machine))
        self.assertTrue(any(np.array_equal(t, self.shot) for t in self._record_shows()))

    def test_a_shot_keeps_the_spare_bytes_the_kawari_had(self):
        self._show_shot()
        self.writer.ack(True)
        spare = [self.bus.overlay[o] for o in kawari._SPARE_OFFSETS]
        self.assertEqual(spare, [0x3F] * kawari.PALETTE_COLORS)

    def test_a_copy_that_never_ran_fails_the_ack(self):
        self.bus.lose_trigger = True
        self._show_shot()
        with self.assertRaises(RuntimeError):
            self.writer.ack(True)
        self.assertFalse(self.bus.active)

    def test_a_stopped_load_is_dropped(self):
        self.assertFalse(self.writer.load(self.shot, lambda: True))
        self.writer.abort(True)
        self.assertFalse(self.bus.active)
        self.assertEqual(self.bus.copies, 0)

    def test_an_abort_withdraws_the_cue(self):
        self.writer.load(self.shot, lambda: False)
        self.bus.cue()
        self.writer.go(True)
        self.writer.abort(True)
        later = self.machine.copy()
        later[3] = (0, 0, 0)
        self.assertTrue(self.writer.load(later, lambda: False))
        self.bus.commit()
        self.assertEqual(self.bus.copies, 0, "the withdrawn cue copied the next shot's table")
        self.assertEqual(self._cue_state(), bytes(modes_irq.PALETTE_CUE_STATE_LEN))

    def test_until_the_ack_the_record_names_both_tables(self):
        self.writer.load(self.shot, lambda: False)
        shows = self._record_shows()
        self.assertEqual(len(shows), 2)
        np.testing.assert_array_equal(shows[0], self.machine)
        np.testing.assert_array_equal(shows[1], self.shot)
        self.bus.cue()
        self.writer.go(True)
        self.bus.commit()
        self.writer.ack(True)
        shows = self._record_shows()
        self.assertEqual(len(shows), 1)
        np.testing.assert_array_equal(shows[0], self.shot)

    def test_an_abort_after_the_copy_keeps_its_table_in_the_record(self):
        self._show_shot()
        self.writer.abort(True)
        later = self.machine.copy()
        later[3] = (0, 0, 0)
        self.writer.load(later, lambda: False)
        shows = self._record_shows()
        self.assertTrue(any(np.array_equal(t, self.shot) for t in shows))

    def test_a_run_that_died_mid_shot_has_its_palette_put_back(self):
        self._show_shot()
        found = kawari.probe(self.bus)
        assert found is not None
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            back = hp.put_back_a_dead_runs_kawari_palette(found, self.record)
        assert back is not None
        np.testing.assert_array_equal(hp._kawari_bgr(back), self.machine)
        self.assertEqual(self.bus.palette_6bit(), hp._kawari_channels(self.machine))


class _KawariBackend(_KawariApi):
    hardware_palette = None


class KawariProvisionTest(unittest.TestCase):
    def setUp(self):
        hw_provision.forget_resolved_palette()
        self.addCleanup(hw_provision.forget_resolved_palette)
        env = mock.patch.dict(os.environ, {"C64CAST_DATA_DIR": tempfile.mkdtemp()})
        env.start()
        self.addCleanup(env.stop)

    def _provision(self, api) -> hp.HardwarePalette | None:
        cfg = Config()
        cfg.color.hardware_palette = "source"
        cfg.scenes = [SceneCfg(type="video")]
        api.kawari = kawari.probe(api)
        with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
            return hp.provision_hardware_palette(api, cfg, is_ensemble=False)

    def test_a_kawari_with_a_configurable_palette_gets_its_writer(self):
        api = _KawariBackend()
        control = self._provision(api)
        assert control is not None
        self.assertEqual(control.channel_bits, 6)
        self.assertTrue(control.follows_shots)
        self.assertIs(api.hardware_palette, control)

    def test_a_kawari_without_one_is_skipped(self):
        self.assertIsNone(self._provision(_KawariBackend(cap_lo=0b11000110)))

    def test_a_kawari_that_cannot_copy_into_its_palette_keeps_one_per_video(self):
        control = self._provision(_KawariBackend(version=(1, 15)))
        assert control is not None
        self.assertFalse(control.follows_shots)

    def test_the_first_firmware_that_can_copy_follows_shots(self):
        control = self._provision(_KawariBackend(version=kawari.OVERLAY_COPY_FIRMWARE))
        assert control is not None
        self.assertTrue(control.follows_shots)

    def test_a_kawari_behind_an_ultimate_keeps_one_palette_per_video(self):
        api = _KawariBackend()
        api.profile = SimpleNamespace(
            supports_read=True, supports_system_mode=False, family="ultimate"
        )
        control = self._provision(api)
        assert control is not None
        self.assertFalse(control.follows_shots)


class DeadRunTest(unittest.TestCase):
    """A run that died left its scene's colors on the Kawari."""

    def setUp(self):
        from c64cast.app.paths import kawari_palette_record_path
        from c64cast.video import palette as pal

        before = pal.C64_PALETTE_BGR.copy(), pal.active_host_palette_name()
        self.addCleanup(lambda: pal.set_host_palette(before[0], name=before[1]))
        hw_provision.forget_resolved_palette()
        self.addCleanup(hw_provision.forget_resolved_palette)
        env = mock.patch.dict(os.environ, {"C64CAST_DATA_DIR": tempfile.mkdtemp()})
        env.start()
        self.addCleanup(env.stop)
        self.pal = pal
        self.api = _KawariBackend()
        self.machine = _bgr(_PALETTE_6BIT)
        scene = self.machine.copy()
        scene[8] = (kawari.to_8bit(10), kawari.to_8bit(30), kawari.to_8bit(60))
        found = kawari.probe(self.api)
        assert found is not None
        hp.KawariPaletteWriter(found, kawari_palette_record_path(), playback_reads=self.api).push(
            scene
        )
        self.record = kawari_palette_record_path()

    def _machine_6bit(self) -> list[int]:
        return [c & 63 for rgb in _PALETTE_6BIT for c in rgb]

    def test_auto_aims_at_the_palette_the_dead_run_found(self):
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            hw_provision.resolve_palette(Config(), self.api)
        np.testing.assert_array_equal(self.pal.C64_PALETTE_BGR, self.machine)
        self.assertEqual(self.api.palette_6bit(), self._machine_6bit())
        self.assertFalse(self.record.exists())

    def test_a_run_that_pushes_nothing_still_puts_it_back(self):
        cfg = Config()
        cfg.hardware.host_palette = "pepto"
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            hw_provision.resolve_palette(cfg, self.api)
        self.assertEqual(self.api.palette_6bit(), self._machine_6bit())

    def test_a_put_back_that_fails_keeps_the_record_and_pushes_nothing(self):
        self.api.drop_offset = kawari.OVERLAY_PALETTE_RGB + 4 * 8
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            hw_provision.resolve_palette(Config(), self.api)
        self.assertTrue(self.record.exists())
        cfg = Config()
        cfg.color.hardware_palette = "source"
        cfg.scenes = [SceneCfg(type="video")]
        with self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"):
            self.assertIsNone(hp.provision_hardware_palette(self.api, cfg, is_ensemble=False))
        self.assertTrue(self.record.exists())


if __name__ == "__main__":
    unittest.main()
