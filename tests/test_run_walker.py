"""video/run_walker.py and the Kawari sequencer built on it: frame_delta
payloads applied by a 6502, checked against frame_delta.apply."""

from __future__ import annotations

import unittest
from typing import Any

import numpy as np

from c64cast.hw import kawari
from c64cast.hw.c64 import CIA2, KERNAL, REU
from c64cast.video import frame_delta
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    FRAME_TRACKER_ADDR,
    KAWARI_COPY_CYCLES_PER_BYTE,
    KAWARI_DELTA_MAX_LAG,
    KAWARI_DELTA_OFF_ARMED,
    KAWARI_DELTA_OFF_HOLD,
    KAWARI_DELTA_OFF_STATE,
    KAWARI_DELTA_WALKER_ADDR,
    KAWARI_IRQ_CYCLES,
    KAWARI_MAX_RUN_BYTES,
    KAWARI_REU_SLOTS,
    REU_CHUNK_BYTES_MAX,
    kawari_delta_code,
    kawari_delta_tracker,
    kawari_reu_base,
    kawari_reu_slot,
)

FRAME = 16000
BLOCKS = (1, 2)
BLOCK_BYTES = 0x4000
_ARMED = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_ARMED
_HOLD = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_HOLD
_STATE = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_STATE
_VBLANK = 251
# The REU links: an Ultimate's, a TeensyROM+'s, whose short chunks and
# register read-backs the walker is built with there, and an Ultimate's with
# no NMI audio to keep its halts short. Only the TeensyROM+ reads the REU's
# bank back as written.
LINKS = ((40, False, True), (20, True, False), (REU_CHUNK_BYTES_MAX, False, True))


def ultimate_bank_readback(bank: int) -> int:
    """What an Ultimate's REU returns for $DF06, measured on an Ultimate II+
    with a 16 MB REU."""
    return bank & 0x07 | 0xF8


class _C64:
    """A C64 with a REU and a Kawari, whose raster IRQ `field` runs on a 6502.

    A Kawari copy reads its staging area when it finishes, not when it
    starts, so a walker that overwrote an area under a running copy shows
    in the picture. It finishes after `copy_reads` reads of the count, and
    `copy_cycles_per_byte` cycles a byte after it started, or between fields.
    `irq_cycles` lists each field's 6502 cycles plus the cycles its REU
    transfers halted the CPU. An `ultimate` REU reads its bank register back
    as an Ultimate's does. The REU holds `reu_bytes`, and refuses any address
    past its end."""

    def __init__(
        self,
        *,
        chunk_bytes: int = 40,
        verify: bool = False,
        ultimate: bool = True,
        reu_bytes: int = 16 << 20,
        copy_cycles_per_byte: float = 0.0,
    ):
        self.ultimate = ultimate
        self.ram = bytearray(0x10000)
        self.reu = bytearray(reu_bytes)
        base = kawari_reu_base(reu_bytes)
        assert base is not None
        self.reu_base = base
        self.vram = bytearray(0x10000)
        self.block = BLOCKS[0]
        self.copy_reads = 0
        self.copy_cycles_per_byte = copy_cycles_per_byte
        self._copy: tuple[int, int, int] | None = None
        self._copy_done_at = 0.0
        self._mpu: Any = None
        self._halted = 0
        self._busy = 0
        self._regs = {"flags": 0, "a": 0, "b": 0, "count": 0}
        self.irq_cycles: list[int] = []
        self.copies = 0
        code = kawari_delta_code(
            BLOCKS, BLOCK_BYTES, reu_base=base, chunk_bytes=chunk_bytes, verify=verify
        )
        self.ram[BANK_SWAP_IRQ_HANDLER_ADDR : BANK_SWAP_IRQ_HANDLER_ADDR + len(code.handler)] = (
            code.handler
        )
        self.ram[KAWARI_DELTA_WALKER_ADDR : KAWARI_DELTA_WALKER_ADDR + len(code.walker)] = (
            code.walker
        )
        tracker = kawari_delta_tracker(BLOCKS[0])
        self.ram[FRAME_TRACKER_ADDR : FRAME_TRACKER_ADDR + len(tracker)] = tracker

    def shown(self) -> bytes:
        start = self.block * BLOCK_BYTES
        return bytes(self.vram[start : start + FRAME])

    def arm(self, number: int, payload: bytes) -> None:
        start = kawari_reu_slot(self.reu_base, number)
        assert start + len(payload) <= len(self.reu)
        self.reu[start : start + len(payload)] = payload
        self.ram[_ARMED] = number

    def field(self, *, line: int = _VBLANK) -> None:
        from py65.devices.mpu6502 import MPU
        from py65.memory import ObservableMemory

        self._finish()
        mem = ObservableMemory(subject=self.ram)
        mem.subscribe_to_read([0xD012], lambda _a: line)
        mem.subscribe_to_read([0xD019], lambda _a: 0x01)
        mem.subscribe_to_read([kawari.DMA_COUNT, kawari.DMA_COUNT + 1], self._count)
        mem.subscribe_to_write(range(0xD02F, 0xD040), self._register)
        mem.subscribe_to_write([REU.COMMAND], self._reu_command)
        if self.ultimate:
            mem.subscribe_to_read([REU.REU_ADDR_HI], lambda a: ultimate_bank_readback(self.ram[a]))
        self._halted = 0
        mpu = self._mpu = MPU(memory=mem)
        mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        for _ in range(1_000_000):
            if mpu.pc == KERNAL.IRQ_HANDLER:
                self.irq_cycles.append(mpu.processorCycles + self._halted)
                return
            mpu.step()
        raise AssertionError("the IRQ never chained to the kernal")

    def fields(self, count: int) -> None:
        for _ in range(count):
            self.field()

    def until_idle(self, limit: int = 40) -> int:
        """Fields until the sequencer has nothing left to do."""
        for n in range(1, limit + 1):
            self.field()
            if self.ram[_STATE] == 0 and self.ram[_ARMED] == self.ram[FRAME_TRACKER_ADDR + 2]:
                return n
        raise AssertionError("the sequencer never went idle")

    def _count(self, addr: int) -> int:
        if self._copy is None:
            return 0
        if addr == kawari.DMA_COUNT:
            if self._busy <= 0 and self._cycles() >= self._copy_done_at:
                self._finish()
                return 0
            self._busy -= 1
        return 1

    def _cycles(self) -> int:
        return self._mpu.processorCycles + self._halted

    def _finish(self) -> None:
        if self._copy is None:
            return
        src, dest, count = self._copy
        bank = (3 - (self.ram[CIA2.PORT_A] & 3)) * 0x4000
        for i in range(count):
            self.vram[(dest + i) & 0xFFFF] = self.ram[bank | ((src + i) & 0x3FFF)]
        self._copy = None

    def _register(self, addr: int, value: int) -> int:
        regs = self._regs
        if addr == kawari.VIDEO_MEM_FLAGS:
            regs["flags"] = value
        elif addr in (kawari.DMA_COUNT, kawari.DMA_COUNT + 1):
            shift = 8 * (addr - kawari.DMA_COUNT)
            regs["count"] = (regs["count"] & ~(0xFF << shift)) | value << shift
        elif addr in (kawari.VIDEO_MEM_1_ADDR, kawari.VIDEO_MEM_1_ADDR + 1):
            shift = 8 * (addr - kawari.VIDEO_MEM_1_ADDR)
            regs["a"] = (regs["a"] & ~(0xFF << shift)) | value << shift
        elif addr in (kawari.VIDEO_MEM_2_ADDR, kawari.VIDEO_MEM_2_ADDR + 1):
            shift = 8 * (addr - kawari.VIDEO_MEM_2_ADDR)
            regs["b"] = (regs["b"] & ~(0xFF << shift)) | value << shift
        elif addr == kawari.VIDEO_MEM_1_VAL and value == kawari.DMA_COPY_DRAM:
            assert self._copy is None, "a copy started while another ran"
            assert regs["flags"] == kawari.FLAGS_BOTH_PORTS_DMA
            assert regs["count"] > 0
            self._copy = (regs["b"], regs["a"], regs["count"])
            self._busy = self.copy_reads
            self._copy_done_at = self._cycles() + regs["count"] * self.copy_cycles_per_byte
            self.copies += 1
        elif addr == kawari.HIRES_BLOCK:
            self.block = value
        return value

    def _reu_command(self, _addr: int, value: int) -> None:
        assert value == REU.CMD_FETCH_EXEC
        ram = self.ram
        c64 = ram[REU.C64_ADDR_LO] | ram[REU.C64_ADDR_HI] << 8
        reu = ram[REU.REU_ADDR_LO] | ram[REU.REU_ADDR_MI] << 8 | ram[REU.REU_ADDR_HI] << 16
        length = ram[REU.LENGTH_LO] | ram[REU.LENGTH_HI] << 8
        assert 0 < length <= 0xFF, "a transfer longer than one chunk"
        assert reu + length <= len(self.reu), f"a fetch from ${reu:06X}"
        ram[c64 : c64 + length] = self.reu[reu : reu + length]
        self._halted += length
        c64, reu = c64 + length, reu + length
        ram[REU.C64_ADDR_LO], ram[REU.C64_ADDR_HI] = c64 & 0xFF, c64 >> 8
        ram[REU.REU_ADDR_LO : REU.REU_ADDR_HI + 1] = reu.to_bytes(3, "little")


class _Host:
    """What the host sends: a keyframe for each block first, then each frame
    as the runs that changed against the frame two before it."""

    def __init__(self, machine: _C64, *, max_runs: int = 256):
        self.machine = machine
        self.max_runs = max_runs
        self.sent: dict[int, bytes] = {}
        self.number = 0

    def send(self, frame: bytes, *, keyframe: bool = False, base: int | None = None) -> bytes:
        self.number = (self.number + 1) & 0xFF
        base = (self.number - 2) & 0xFF if base is None else base
        held = None if keyframe else self.sent.get(base)
        payload = frame_delta.encode(
            held,
            frame,
            number=self.number,
            base_number=base,
            max_runs=self.max_runs,
            max_run_bytes=KAWARI_MAX_RUN_BYTES,
        )
        self.sent[self.number] = frame
        self.machine.arm(self.number, payload)
        return payload


def _video(seed: int, frames: int, *, changes: int) -> list[bytes]:
    """Frames that each change `changes` scattered bytes of the last."""
    rng = np.random.default_rng(seed)
    frame = rng.integers(0, 256, FRAME, dtype=np.uint8)
    out = [frame.tobytes()]
    for _ in range(frames - 1):
        frame = frame.copy()
        at = rng.choice(FRAME, size=changes, replace=False)
        frame[at] ^= rng.integers(1, 256, changes, dtype=np.uint8)
        out.append(frame.tobytes())
    return out


class ApplyTest(unittest.TestCase):
    def test_every_frame_shows_as_frame_delta_applies_it(self):
        for chunk_bytes, verify, ultimate in LINKS:
            for seed, changes in ((1, 3), (2, 400), (3, 3000), (4, 12000)):
                with self.subTest(chunk_bytes=chunk_bytes, seed=seed, changes=changes):
                    machine = _C64(chunk_bytes=chunk_bytes, verify=verify, ultimate=ultimate)
                    machine.copy_reads = 30
                    host = _Host(machine)
                    for frame in _video(seed, 8, changes=changes):
                        host.send(frame)
                        machine.until_idle()
                        self.assertEqual(machine.shown(), frame)

    def test_frames_alternate_blocks(self):
        machine = _C64()
        host = _Host(machine)
        for n, frame in enumerate(_video(5, 4, changes=10)):
            host.send(frame)
            machine.until_idle()
            self.assertEqual(machine.block, BLOCKS[(n + 1) % 2])

    def test_a_keyframe_applies_over_whatever_the_block_holds(self):
        machine = _C64()
        host = _Host(machine)
        frames = _video(6, 5, changes=50)
        for frame in frames[:3]:
            host.send(frame)
            machine.until_idle()
        host.send(frames[4], keyframe=True)
        machine.until_idle()
        self.assertEqual(machine.shown(), frames[4])

    def test_the_empty_delta_shows_its_base(self):
        machine = _C64()
        host = _Host(machine)
        a, b = _video(7, 2, changes=50)
        for frame in (a, b, a):
            host.send(frame)
            machine.until_idle()
        self.assertEqual(machine.shown(), a)


class BaseTest(unittest.TestCase):
    def setUp(self):
        self.machine = _C64()
        self.host = _Host(self.machine)
        self.frames = _video(8, 6, changes=200)
        for frame in self.frames[:2]:
            self.host.send(frame)
            self.machine.until_idle()

    def test_a_delta_on_another_base_is_skipped(self):
        shown, block = self.machine.shown(), self.machine.block
        self.host.send(self.frames[2], base=self.host.number)
        self.machine.until_idle()
        self.assertEqual((self.machine.shown(), self.machine.block), (shown, block))

    def test_the_deltas_after_a_skip_wait_for_keyframes(self):
        self.host.send(self.frames[2], base=self.host.number)
        self.machine.until_idle()
        self.host.send(self.frames[3])
        self.machine.until_idle()
        self.assertEqual(self.machine.shown(), self.frames[1])
        for frame in self.frames[4:]:
            self.host.send(frame, keyframe=True)
            self.machine.until_idle()
            self.assertEqual(self.machine.shown(), frame)

    def test_a_slot_that_does_not_hold_its_number_is_skipped(self):
        shown = self.machine.shown()
        payload = self.host.send(self.frames[2])
        stale = bytearray(payload)
        stale[frame_delta.NUMBER] = (self.host.number - KAWARI_REU_SLOTS) & 0xFF
        self.machine.arm(self.host.number, bytes(stale))
        self.machine.until_idle()
        self.assertEqual(self.machine.shown(), shown)


class OrderTest(unittest.TestCase):
    def test_frames_armed_together_are_each_shown_in_turn(self):
        machine = _C64()
        host = _Host(machine)
        frames = _video(9, 4, changes=100)
        for frame in frames[:KAWARI_DELTA_MAX_LAG]:
            host.send(frame)
        shown = []
        for _ in range(60):
            machine.field()
            if not shown or shown[-1] != machine.shown():
                shown.append(machine.shown())
        self.assertEqual(shown[1:], frames[:KAWARI_DELTA_MAX_LAG])

    def test_a_host_that_overran_the_ring_is_followed_to_its_newest_frame(self):
        machine = _C64()
        host = _Host(machine)
        frames = _video(10, KAWARI_DELTA_MAX_LAG + 1, changes=100)
        for frame in frames[:-1]:
            host.send(frame)
        host.send(frames[-1], keyframe=True)
        machine.until_idle()
        self.assertEqual(machine.shown(), frames[-1])
        self.assertEqual(machine.copies, -(-FRAME // KAWARI_MAX_RUN_BYTES))

    def test_the_c64_never_writes_the_armed_number(self):
        machine = _C64()
        host = _Host(machine)
        host.send(_video(11, 1, changes=1)[0])
        machine.until_idle()
        self.assertEqual(machine.ram[_ARMED], host.number)


class ResumeTest(unittest.TestCase):
    def test_a_frame_too_large_for_one_irq_is_applied_across_several(self):
        machine = _C64()
        host = _Host(machine, max_runs=300)
        frames = _video(12, 3, changes=4000)
        for frame in frames[:2]:
            host.send(frame)
            machine.until_idle()
        payload = host.send(frames[2])
        self.assertGreater(frame_delta.header(payload).runs, 200)
        fields = machine.until_idle()
        self.assertGreater(fields, 2)
        self.assertEqual(machine.shown(), frames[2])

    def test_walks_resumed_in_every_slot_stay_in_the_slots_bank(self):
        """An Ultimate's REU reads its bank back wrong once the bank is past
        7, and every slot's is."""
        machine = _C64()
        host = _Host(machine, max_runs=300)
        frames = _video(17, KAWARI_REU_SLOTS + 2, changes=4000)
        self.assertGreater(machine.reu_base >> 16, 0x07)
        for frame in frames:
            host.send(frame)
            self.assertGreater(machine.until_idle(), 2)
            self.assertEqual(machine.shown(), frame)

    def test_walks_resumed_in_every_slot_of_a_512k_reu(self):
        for ultimate in (True, False):
            with self.subTest(ultimate=ultimate):
                machine = _C64(ultimate=ultimate, reu_bytes=512 << 10)
                host = _Host(machine, max_runs=300)
                for frame in _video(18, KAWARI_REU_SLOTS + 2, changes=4000):
                    host.send(frame)
                    machine.until_idle()
                    self.assertEqual(machine.shown(), frame)

    def test_a_copy_still_running_stops_the_walk_until_a_later_field(self):
        machine = _C64()
        machine.copy_reads = 10_000
        host = _Host(machine)
        frame = _video(13, 1, changes=1)[0]
        host.send(frame)
        machine.field()
        self.assertEqual(machine.copies, 1)
        machine.until_idle()
        self.assertEqual(machine.shown(), frame)

    def test_the_flip_waits_for_the_commit_window(self):
        machine = _C64()
        host = _Host(machine)
        frame = _video(14, 1, changes=1)[0]
        host.send(frame)
        for _ in range(10):
            machine.field(line=100)
        self.assertEqual(machine.block, BLOCKS[0])
        machine.field()
        self.assertEqual(machine.shown(), frame)

    def test_nothing_moves_while_held(self):
        machine = _C64()
        host = _Host(machine)
        host.send(_video(15, 1, changes=1)[0])
        machine.ram[_HOLD] = 1
        machine.fields(5)
        self.assertEqual((machine.block, machine.copies), (BLOCKS[0], 0))
        machine.ram[_HOLD] = 0
        machine.until_idle()
        self.assertEqual(machine.block, BLOCKS[1])


class BudgetTest(unittest.TestCase):
    def test_no_irq_runs_past_its_cycles(self):
        """Scattered small runs spend the budget, and the longest runs
        follow, so some IRQ ends on a longest run begun just short of it.
        The Kawari copies at its own pace, which the longest chunks outrun."""
        for chunk_bytes, verify, ultimate in LINKS:
            with self.subTest(chunk_bytes=chunk_bytes):
                machine = _C64(
                    chunk_bytes=chunk_bytes,
                    verify=verify,
                    ultimate=ultimate,
                    copy_cycles_per_byte=KAWARI_COPY_CYCLES_PER_BYTE,
                )
                host = _Host(machine)
                base = _video(16, 1, changes=0)[0]
                for _ in range(2):
                    host.send(base, keyframe=True)
                    machine.until_idle()
                frame = bytearray(base)
                for offset in range(0, 600, 20):
                    frame[offset] ^= 1
                for offset in range(1000, FRAME):
                    frame[offset] ^= 1
                machine.irq_cycles.clear()
                host.send(bytes(frame))
                machine.until_idle()
                self.assertEqual(machine.shown(), frame)
                self.assertLessEqual(max(machine.irq_cycles), KAWARI_IRQ_CYCLES)
                self.assertGreater(max(machine.irq_cycles), KAWARI_IRQ_CYCLES * 3 // 4)


if __name__ == "__main__":
    unittest.main()
