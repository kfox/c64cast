"""The $D012 window gate shared by both host-DMA bank-swap IRQ handlers.

A host DMA write halts the 6510 for ~1 us/byte, so a bitmap push can defer the
line-251 raster IRQ ~128 lines into the visible frame. The gate is what stops
the swap from committing there and splitting the picture between two frames.

These execute the real handler bytes under py65: a byte-comparison test cannot
catch a wrong branch displacement or an off-by-one on a window edge, and the
window wraps through 0, which is exactly where an off-by-one would hide.
"""

from __future__ import annotations

import unittest
from collections.abc import Callable

from _handler_shape import exit_branches

from c64cast.hw import kawari
from c64cast.hw.c64 import (
    D018_HIRES_PAGE_A,
    D018_HIRES_PAGE_B,
    RASTER_COMMIT_LAST_SAFE_LINE,
    RASTER_VBLANK_LINE,
)
from c64cast.hw.uci import CONTROL_PUSH_CMD, UCI_CONTROL
from c64cast.video.modes_irq import _ANSWER_PENDING as ANSWER_PENDING
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    COMMIT_REPORT_ADDR,
    DD00_BANK_0,
    DD00_BANK_2,
    FLICKER_SWAP_IRQ_HANDLER,
    FLICKER_SWAP_REPORTING_IRQ_HANDLER,
    FLICKER_TRACKER_OFF_PHASE,
    FLICKER_TRACKER_OFF_READY,
    FRAME_TRACKER_ADDR,
    HOSTDMA_SWAP_IRQ_HANDLER,
    HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    HOSTDMA_TRACKER_OFF_READY,
    KAWARI_HIRES_COMMIT_LAST_SAFE_LINE,
    KAWARI_HIRES_FLIP_IRQ_HANDLER,
    KAWARI_HIRES_TRACKER_OFF_READY,
    PAGE_FLIP_COMMIT_LAST_SAFE_LINE,
    PALETTE_CUE_ADDR,
    ULTIMATE_PALETTE_CUE,
)

BG0 = 0x05

# Lines on which a commit is invisible. The set wraps through 0, and both edges
# are included because the handler's rotate-then-compare has to get both right.
IN_WINDOW = (RASTER_VBLANK_LINE, 0xFD, 0xFF, 0, 1, PAGE_FLIP_COMMIT_LAST_SAFE_LINE)
# Lines inside the picture, where a commit tears. The first is one past the
# window's far edge; the last is one short of the IRQ line, and 248-250 are
# the bottom cell row's last pixel lines, past its badline but still drawn.
OUT_OF_WINDOW = (
    PAGE_FLIP_COMMIT_LAST_SAFE_LINE + 1,
    51,
    128,
    200,
    248,
    249,
    RASTER_VBLANK_LINE - 1,
)


class _HandlerHarness:
    """Runs one handler for a field at a chosen raster position."""

    CODE: bytes
    READY_OFF: int
    TRACKER: list[int]
    # The register a commit flips, and the value a staged frame flips it to.
    FLIP_REG = 0xDD00
    FLIP_TO = DD00_BANK_2
    # From the unittest.TestCase each concrete harness also inherits.
    assertEqual: Callable[..., None]
    assertNotEqual: Callable[..., None]

    def _memory(self):
        from py65.memory import ObservableMemory

        mem = ObservableMemory()
        for i, b in enumerate(self.CODE):
            mem[BANK_SWAP_IRQ_HANDLER_ADDR + i] = b
        mem[0xEA31] = 0x60  # RTS where the kernal handler would be
        for off, value in enumerate(self.TRACKER):
            mem[FRAME_TRACKER_ADDR + off] = value
        mem[0xDD00] = DD00_BANK_0
        mem[0xD021] = 0x00
        mem[0xD018] = 0x00
        return mem

    def _run_field(self, mem, line, raster=True):
        from py65.devices.mpu6502 import MPU

        mem[0xD019] = 0x01 if raster else 0x00
        mem[0xD012] = line
        mpu = MPU(memory=mem)
        mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        for _ in range(200):
            if mpu.pc == 0xEA31:
                return
            mpu.step()
        raise AssertionError("handler never chained to the kernal")

    def _stage(self, mem):
        """Arm a frame and advance to the field on which it would commit."""
        mem[FRAME_TRACKER_ADDR + self.READY_OFF] = 1

    def _committed(self, mem):
        return mem[self.FLIP_REG] == self.FLIP_TO

    def _still_staged(self, mem):
        return mem[FRAME_TRACKER_ADDR + self.READY_OFF] == 1

    def _watch_kawari(self, mem) -> list[tuple[int, int]]:
        """Every flip write and Kawari port A write, in order."""
        writes: list[tuple[int, int]] = []
        watched = [self.FLIP_REG, *range(kawari.VIDEO_MEM_1_ADDR, kawari.VIDEO_MEM_1_VAL + 1)]
        mem.subscribe_to_write(watched, lambda a, v: writes.append((a, v)))
        return writes

    def test_a_cued_frame_starts_the_palette_copy_after_its_flip(self):
        mem = self._memory()
        self._stage(mem)
        mem[PALETTE_CUE_ADDR] = 1
        writes = self._watch_kawari(mem)
        self._run_field(mem, RASTER_VBLANK_LINE)
        self.assertEqual(
            writes,
            [
                (self.FLIP_REG, self.FLIP_TO),
                (kawari.VIDEO_MEM_1_ADDR, kawari.OVERLAY_PALETTE_RGB),
                (kawari.VIDEO_MEM_1_ADDR + 1, 0x00),
                (kawari.VIDEO_MEM_1_VAL, kawari.DMA_COPY_VMEM),
            ],
        )
        self.assertEqual(mem[PALETTE_CUE_ADDR], 0)

    def test_a_deferred_cued_frame_keeps_its_cue(self):
        mem = self._memory()
        self._stage(mem)
        mem[PALETTE_CUE_ADDR] = 1
        writes = self._watch_kawari(mem)
        self._run_field(mem, 128)
        self.assertEqual(writes, [])
        self.assertEqual(mem[PALETTE_CUE_ADDR], 1)

    def test_an_uncued_frame_starts_no_copy(self):
        mem = self._memory()
        self._stage(mem)
        writes = self._watch_kawari(mem)
        self._run_field(mem, RASTER_VBLANK_LINE)
        self.assertEqual(writes, [(self.FLIP_REG, self.FLIP_TO)])


class _UltimateCueHarness(_HandlerHarness):
    def _watch_ultimate(self, mem) -> list[tuple[int, int]]:
        """Every flip write and UCI control write, in order."""
        writes: list[tuple[int, int]] = []
        mem.subscribe_to_write([self.FLIP_REG, UCI_CONTROL], lambda a, v: writes.append((a, v)))
        return writes

    def test_an_ultimate_cued_frame_pushes_the_loaded_command_after_its_flip(self):
        mem = self._memory()
        self._stage(mem)
        mem[PALETTE_CUE_ADDR] = ULTIMATE_PALETTE_CUE
        writes = self._watch_ultimate(mem)
        kawari_writes = self._watch_kawari(mem)
        self._run_field(mem, RASTER_VBLANK_LINE)
        self.assertEqual(writes, [(self.FLIP_REG, self.FLIP_TO), (UCI_CONTROL, CONTROL_PUSH_CMD)])
        self.assertEqual(kawari_writes, [(self.FLIP_REG, self.FLIP_TO)])
        self.assertEqual(mem[PALETTE_CUE_ADDR], 0)
        self.assertNotEqual(mem[ANSWER_PENDING], 0, "the push left no answer to accept")

    def test_a_deferred_ultimate_cue_pushes_nothing(self):
        mem = self._memory()
        self._stage(mem)
        mem[PALETTE_CUE_ADDR] = ULTIMATE_PALETTE_CUE
        writes = self._watch_ultimate(mem)
        self._run_field(mem, 128)
        self.assertEqual(writes, [])
        self.assertEqual(mem[PALETTE_CUE_ADDR], ULTIMATE_PALETTE_CUE)


class HostdmaGateTest(_UltimateCueHarness, unittest.TestCase):
    CODE = HOSTDMA_SWAP_IRQ_HANDLER
    READY_OFF = HOSTDMA_TRACKER_OFF_READY
    TRACKER = [BG0, DD00_BANK_2, 0x00]

    def test_commits_inside_the_window(self):
        for line in IN_WINDOW:
            with self.subTest(line=line):
                mem = self._memory()
                self._stage(mem)
                self._run_field(mem, line)
                self.assertTrue(self._committed(mem), f"no swap at raster {line}")
                self.assertEqual(mem[0xD021], BG0)
                self.assertFalse(self._still_staged(mem), "ready flag survived a commit")

    def test_a_late_irq_leaves_the_frame_staged(self):
        for line in OUT_OF_WINDOW:
            with self.subTest(line=line):
                mem = self._memory()
                self._stage(mem)
                self._run_field(mem, line)
                self.assertFalse(self._committed(mem), f"swap committed at raster {line}")
                self.assertEqual(mem[0xD021], 0x00, "bg0 committed without the bank")
                self.assertTrue(self._still_staged(mem), "a deferred frame was dropped")

    def test_a_deferred_frame_commits_on_a_later_field(self):
        """Deferral must cost a field of latency, not the frame."""
        mem = self._memory()
        self._stage(mem)
        self._run_field(mem, 128)
        self.assertFalse(self._committed(mem))
        self._run_field(mem, RASTER_VBLANK_LINE)
        self.assertTrue(self._committed(mem))
        self.assertFalse(self._still_staged(mem))


class KawariHiresGateTest(_HandlerHarness, unittest.TestCase):
    CODE = KAWARI_HIRES_FLIP_IRQ_HANDLER
    READY_OFF = KAWARI_HIRES_TRACKER_OFF_READY
    FLIP_REG = kawari.HIRES_BLOCK
    FLIP_TO = 2
    TRACKER = [FLIP_TO, 0x00]

    def test_commits_only_inside_the_window(self):
        last = KAWARI_HIRES_COMMIT_LAST_SAFE_LINE
        for lines, commits in (
            ((*IN_WINDOW[:-1], last), True),
            ((last + 1, *OUT_OF_WINDOW), False),
        ):
            for line in lines:
                with self.subTest(line=line):
                    mem = self._memory()
                    self._stage(mem)
                    self._run_field(mem, line)
                    self.assertEqual(self._committed(mem), commits)
                    self.assertEqual(self._still_staged(mem), not commits)

    def test_another_irq_source_flips_nothing(self):
        mem = self._memory()
        self._stage(mem)
        self._run_field(mem, RASTER_VBLANK_LINE, raster=False)
        self.assertFalse(self._committed(mem))

    def test_a_frame_still_being_copied_waits(self):
        for register in (kawari.DMA_COUNT, kawari.DMA_COUNT + 1):
            with self.subTest(register=hex(register)):
                mem = self._memory()
                self._stage(mem)
                mem[register] = 1
                self._run_field(mem, RASTER_VBLANK_LINE)
                self.assertFalse(self._committed(mem))
                mem[register] = 0
                self._run_field(mem, RASTER_VBLANK_LINE)
                self.assertTrue(self._committed(mem))

    def test_the_vic_bank_is_left_alone(self):
        mem = self._memory()
        self._stage(mem)
        self._run_field(mem, RASTER_VBLANK_LINE)
        self.assertEqual(mem[0xDD00], DD00_BANK_0)


class FlickerGateTest(_UltimateCueHarness, unittest.TestCase):
    CODE = FLICKER_SWAP_IRQ_HANDLER
    READY_OFF = FLICKER_TRACKER_OFF_READY
    TRACKER = [BG0, DD00_BANK_2, 0x00, 0x00, D018_HIRES_PAGE_A, D018_HIRES_PAGE_B]

    def _stage(self, mem):
        """Flicker commits only on phase 0, so arm on the field before one."""
        self._run_field(mem, RASTER_VBLANK_LINE)  # phase -> 1
        assert mem[FRAME_TRACKER_ADDR + FLICKER_TRACKER_OFF_PHASE] == 1
        mem[FRAME_TRACKER_ADDR + FLICKER_TRACKER_OFF_READY] = 1

    def test_commits_inside_the_window(self):
        for line in IN_WINDOW:
            with self.subTest(line=line):
                mem = self._memory()
                self._stage(mem)
                self._run_field(mem, line)
                self.assertTrue(self._committed(mem), f"no swap at raster {line}")
                self.assertEqual(mem[0xD021], BG0)
                self.assertFalse(self._still_staged(mem), "ready flag survived a commit")

    def test_a_late_irq_leaves_the_frame_staged(self):
        for line in OUT_OF_WINDOW:
            with self.subTest(line=line):
                mem = self._memory()
                self._stage(mem)
                self._run_field(mem, line)
                self.assertFalse(self._committed(mem), f"swap committed at raster {line}")
                self.assertTrue(self._still_staged(mem), "a deferred frame was dropped")

    def test_a_deferred_frame_waits_for_the_next_phase_zero(self):
        """Both gates apply, so the retry is two fields out, not one."""
        mem = self._memory()
        self._stage(mem)
        self._run_field(mem, 128)  # phase 0, but late — defer
        self.assertFalse(self._committed(mem))
        self._run_field(mem, RASTER_VBLANK_LINE)  # in window, but phase 1
        self.assertFalse(self._committed(mem), "committed on the wrong phase")
        self._run_field(mem, RASTER_VBLANK_LINE)  # phase 0, in window
        self.assertTrue(self._committed(mem))

    def test_the_alternation_free_runs_while_a_commit_is_deferred(self):
        """The gate covers the commit only. If it ever caught the $D018 toggle,
        a slow link would drop fields out of the fusion cadence and the blend
        would break down exactly when the host is busiest."""
        mem = self._memory()
        self._stage(mem)
        seen = []
        for _ in range(6):
            self._run_field(mem, 128)  # every field lands deep in the picture
            seen.append(mem[0xD018])
        self.assertEqual(
            seen,
            [D018_HIRES_PAGE_A, D018_HIRES_PAGE_B] * 3,
            "the alternation stalled while a frame was deferred",
        )
        self.assertFalse(self._committed(mem), "a commit slipped through the gate")


class _ReportsCommits:
    """The variants an Ultimate 64 runs (c64cast#834) store the bank they
    commit to $D7FF, where the host reads it back, and nothing else."""

    def _memory(self):
        mem = super()._memory()  # type: ignore[misc]
        mem[COMMIT_REPORT_ADDR] = DD00_BANK_0
        return mem

    def test_reports_the_bank_it_commits(self):
        mem = self._memory()
        self._stage(mem)  # type: ignore[attr-defined]
        self._run_field(mem, RASTER_VBLANK_LINE)  # type: ignore[attr-defined]
        self.assertEqual(mem[COMMIT_REPORT_ADDR], DD00_BANK_2)  # type: ignore[attr-defined]

    def test_a_deferred_commit_reports_nothing(self):
        mem = self._memory()
        self._stage(mem)  # type: ignore[attr-defined]
        self._run_field(mem, 128)  # type: ignore[attr-defined]
        self.assertEqual(mem[COMMIT_REPORT_ADDR], DD00_BANK_0)  # type: ignore[attr-defined]


class HostdmaReportingGateTest(_ReportsCommits, HostdmaGateTest):
    CODE = HOSTDMA_SWAP_REPORTING_IRQ_HANDLER


class FlickerReportingGateTest(_ReportsCommits, FlickerGateTest):
    CODE = FLICKER_SWAP_REPORTING_IRQ_HANDLER


class GateShapeTest(unittest.TestCase):
    def test_every_branch_targets_the_kernal_chain(self):
        """Includes the gate's BCS. A branch that lands mid-handler instead of
        on the chain would skip the kernal's SCNKEY and kill the keyboard."""
        for name, code in (
            ("hostdma", HOSTDMA_SWAP_IRQ_HANDLER),
            ("flicker", FLICKER_SWAP_IRQ_HANDLER),
            ("hostdma reporting", HOSTDMA_SWAP_REPORTING_IRQ_HANDLER),
            ("flicker reporting", FLICKER_SWAP_REPORTING_IRQ_HANDLER),
        ):
            with self.subTest(handler=name):
                targets, chain = exit_branches(code)
                self.assertIn(len(targets), (3, 4), f"expected every exit branch, got {targets}")
                for t in targets:
                    self.assertEqual(t, chain, f"branch to ${t:04X} misses chain ${chain:04X}")

    def test_no_aliased_raster_line_opens_the_window_on_a_visible_line(self):
        """$D012 is 8 bits and cannot tell line n from n+256. The window is only
        safe if every line that aliases into it really is in vblank on both
        systems — PAL has 312 lines, NTSC 262."""
        bias = (0x100 - RASTER_VBLANK_LINE) & 0xFF
        limit = bias + RASTER_COMMIT_LAST_SAFE_LINE + 1

        def accepts(line):
            return ((line & 0xFF) + bias) & 0xFF < limit

        for total in (262, 312):
            with self.subTest(system=total):
                for line in range(total):
                    visible = RASTER_COMMIT_LAST_SAFE_LINE < line < RASTER_VBLANK_LINE
                    if visible:
                        self.assertFalse(
                            accepts(line), f"line {line} is in the picture but passes the gate"
                        )


if __name__ == "__main__":
    unittest.main()
