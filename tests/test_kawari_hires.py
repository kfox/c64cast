"""video/modes/kawari_hires.py: sixteen-color pictures on a VIC-II Kawari,
staged in C64 RAM and copied into its video memory."""

from __future__ import annotations

import itertools
import math
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import numpy as np
from _fakes import quiet_logging
from py65.devices.mpu6502 import MPU
from py65.memory import ObservableMemory
from test_kawari import FakeKawari
from test_run_walker import ultimate_bank_readback

from c64cast.app import scene_factory
from c64cast.app.config import Config, SceneCfg
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.hw import hardware_palette as hp
from c64cast.hw import hw_provision, kawari
from c64cast.hw.backend import (
    TEENSYROM_PROFILE,
    ULTIMATE_II_PLUS_LINK_COST,
    ULTIMATE_PROFILE,
    C64Backend,
)
from c64cast.hw.c64 import CYCLES_PER_FRAME_NTSC, KERNAL, REU, cpu_clock
from c64cast.hw.delivery import CONFIRM_TRIES
from c64cast.scenes import scenes
from c64cast.scenes.setup_progress import BAR_ROW, make_setup_bar
from c64cast.video import frame_delta, modes_irq
from c64cast.video.kawari_unpack import JOB_BYTES, unpack_cycles
from c64cast.video.modes import kawari_hires as hires
from c64cast.video.modes import packed
from c64cast.video.modes.packed import PackedComposeBuffers, pack_pixels
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    FRAME_TRACKER_ADDR,
    KAWARI_DELTA_APPLIED,
    KAWARI_DELTA_MAX_LAG,
    KAWARI_DELTA_OFF_ARMED,
    KAWARI_DELTA_OFF_HELD_SHOWN,
    KAWARI_DELTA_OFF_HOLD,
    KAWARI_DELTA_OFF_STATE,
    KAWARI_DELTA_OFF_TAKEN,
    KAWARI_HIRES_TRACKER_OFF_HOLD,
    KAWARI_HIRES_TRACKER_OFF_READY,
    KAWARI_PALETTE_CUE,
    KAWARI_REU_SLOT_STRIDE,
    KAWARI_REU_SLOTS,
    PALETTE_CUE_ADDR,
    kawari_reu_base,
    kawari_reu_slot,
)

_READY = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY
_FLIP_HOLD = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_HOLD
FRAME_BYTES = 16000
BLOCKS = hires.Kawari160DisplayMode.blocks


class _Machine(FakeKawari):
    """A C64 with a Kawari, as far as the mode's setup, push and teardown
    reach it. `staged_bytes` counts what is written to the staging areas, and
    a write to `lose_address` is lost."""

    span_window_bytes = 32

    def __init__(self, *, family: str = "tr", **kwargs):
        super().__init__(**kwargs)
        self.profile = SimpleNamespace(family=family, supports_reu=False)
        self.kawari: kawari.Kawari | None = None
        self.staged_bytes = 0
        self.lose_address: int | None = None
        self.losses = 0

    def write_memory_file(self, address: str, data: bytes) -> None:
        self.write_memory(address, bytes(data).hex())

    def write_spans(self, spans) -> None:
        for address, data in spans:
            if address == self.lose_address:
                self.losses += 1
                continue
            if any(a <= address < a + hires.PART_BYTES for a in hires.STAGING_ADDRS):
                self.staged_bytes += len(data)
            self.write_memory(f"{address:04X}", data.hex())

    def write_regs(self, address: str, *values: int) -> None:
        self.write_memory(address, bytes(values).hex())

    def invalidate_cache(self) -> None:
        pass

    def flip(self) -> None:
        """What the raster IRQ does with an armed frame."""
        if self.ram[_READY]:
            self._write(kawari.HIRES_BLOCK, self.ram[FRAME_TRACKER_ADDR])
            self.ram[_READY] = 0


def _api(machine: _Machine) -> C64Backend:
    return cast(C64Backend, machine)


def _set_up(
    machine: _Machine,
    mode_class: type[hires.KawariHiresDisplayMode] = hires.Kawari160DisplayMode,
    *,
    nmi_audio: bool = True,
) -> hires.KawariHiresDisplayMode:
    found = kawari.probe(machine)
    assert found is not None
    machine.kawari = found
    mode = mode_class()
    mode.nmi_audio = nmi_audio
    mode.setup(_api(machine))
    return mode


@contextmanager
def _first_release_lost(machine: _Machine, hold: int, *, times: int = 1) -> Iterator[None]:
    """The link loses the first `times` writes that would clear `hold`."""
    write = machine.write_memory
    left = times

    def lossy(address: str, data_hex: str) -> None:
        nonlocal left
        if left and (int(address, 16), data_hex) == (hold, "00"):
            left -= 1
            machine.losses += 1
            return
        write(address, data_hex)

    with mock.patch.object(machine, "write_memory", lossy):
        yield


def _frame(color_bgr: tuple[int, int, int]) -> np.ndarray:
    return np.full((360, 640, 3), color_bgr, dtype=np.uint8)


def _block(machine: _Machine, block: int) -> bytes:
    start = block * hires.Kawari160DisplayMode.block_bytes
    return bytes(machine.vram[start : start + FRAME_BYTES])


class PackTest(unittest.TestCase):
    def test_the_left_pixel_is_the_high_nibble(self):
        indices = np.zeros((200, 160), dtype=np.int64)
        indices[0, 0], indices[0, 1], indices[199, 159] = 2, 7, 5
        packed = pack_pixels(indices)
        self.assertEqual(len(packed), FRAME_BYTES)
        self.assertEqual(packed[0], 0x27)
        self.assertEqual(packed[-1], 0x05)


class ComposeTest(unittest.TestCase):
    def test_black_and_white_frames_take_their_own_colors(self):
        mode = hires.Kawari160DisplayMode()
        self.assertEqual(set(mode.compose(_frame((0, 0, 0)))["pixels"]), {0x00})
        self.assertEqual(set(mode.compose(_frame((255, 255, 255)))["pixels"]), {0x11})

    def test_every_dither_changes_a_ramp(self):
        ramp = np.repeat(np.linspace(0, 255, 640, dtype=np.uint8)[None, :, None], 360, axis=0)
        ramp = np.repeat(ramp, 3, axis=2)
        for perceptual in (False, True):
            plain = hires.Kawari160DisplayMode(perceptual=perceptual).compose(ramp)["pixels"]
            for method in ("ordered", "blue_noise", "floyd-steinberg", "atkinson"):
                with self.subTest(method=method, perceptual=perceptual):
                    mode = hires.Kawari160DisplayMode(
                        dither_method=method, dither_strength=1.0, perceptual=perceptual
                    )
                    self.assertFalse(np.array_equal(mode.compose(ramp)["pixels"], plain))

    def test_a_still_picture_is_error_diffused_once(self):
        mode = hires.Kawari160DisplayMode(dither_method="floyd-steinberg")
        still = _frame((100, 100, 100))
        generation = packed.palette_generation()
        with mock.patch.object(packed, "error_diffuse", wraps=packed.error_diffuse) as scan:
            first = mode.compose(still)["pixels"]
            np.testing.assert_array_equal(mode.compose(still)["pixels"], first)
            self.assertEqual(scan.call_count, 1)
            mode.compose(_frame((0, 0, 0)))
            self.assertEqual(scan.call_count, 2)
            mode.dither_strength = 1.0
            mode.compose(_frame((0, 0, 0)))
            self.assertEqual(scan.call_count, 3)
            with mock.patch.object(packed, "palette_generation", return_value=generation + 1):
                mode.compose(_frame((0, 0, 0)))
            self.assertEqual(scan.call_count, 4)

    def test_a_fade_dims_both_pixels_of_a_byte(self):
        mode = hires.Kawari160DisplayMode()
        mode.fade_alpha = 0.0
        faded = mode.apply_fade({"pixels": np.full(FRAME_BYTES, 0x17, dtype=np.uint8)})
        self.assertEqual(set(faded["pixels"]), {0x00})


class SetupTest(unittest.TestCase):
    def test_needs_a_kawari(self):
        machine = _Machine()
        machine.kawari = None
        with self.assertRaisesRegex(RuntimeError, "Kawari"):
            hires.Kawari160DisplayMode().setup(_api(machine))

    def test_needs_the_hires_modes(self):
        with self.assertRaisesRegex(RuntimeError, "hires"):
            _set_up(_Machine(cap_lo=0b01001110))

    def test_needs_a_teensyrom_or_an_ultimate(self):
        with self.assertRaisesRegex(RuntimeError, "TeensyROM"):
            _set_up(_Machine(family="fake"))

    def test_the_flip_irq_line_is_inside_the_frame(self):
        machine = _Machine()
        machine.ram[0xD011] = 0x9B
        _set_up(machine)
        self.assertEqual(machine.ram[0xD011] & 0x80, 0)

    def test_the_text_screen_is_blank_before_it_shows(self):
        # What a SID scope leaves: bitmap mode, its pointer and its cell colors.
        machine = _Machine()
        machine.ram[0xD018] = 0x18
        machine.ram[0xD011] = 0x3B
        machine.ram[0x0400 : 0x0400 + 1000] = b"\x51" * 1000
        machine.ram[0xD800 : 0xD800 + 1000] = b"\x01" * 1000
        machine.ram[0xD021] = 0x06
        shown: list[tuple[int, int, bytes, bytes]] = []
        write = machine.write_memory

        def record(address: str, data_hex: str) -> None:
            if int(address, 16) == 0xD011:
                shown.append(
                    (
                        machine.ram[0xD018],
                        machine.ram[0xD021],
                        bytes(machine.ram[0x0400:0x07E8]),
                        bytes(machine.ram[0xD800:0xDBE8]),
                    )
                )
            write(address, data_hex)

        with mock.patch.object(machine, "write_memory", record):
            _set_up(machine)
        self.assertEqual(shown, [(0x14, 0, bytes(1000), bytes(1000))])

    def test_shows_a_black_160x200_picture(self):
        machine = _Machine()
        machine.vram[:] = b"\x55" * len(machine.vram)
        _set_up(machine)
        self.assertEqual(machine.hires_mode, kawari.HIRES_160X200)
        self.assertEqual(machine.hires_block, BLOCKS[0])
        for block in BLOCKS:
            self.assertEqual(_block(machine, block), bytes(FRAME_BYTES))


class PushTest(unittest.TestCase):
    def setUp(self):
        self.machine = _Machine()
        self.mode = _set_up(self.machine)
        self.white = self.mode.compose(_frame((255, 255, 255)))

    def test_a_frame_lands_in_the_hidden_block_and_is_armed(self):
        self.mode.push(_api(self.machine), self.white)
        hidden = BLOCKS[1]
        self.assertEqual(_block(self.machine, hidden), self.white["pixels"].tobytes())
        self.assertEqual(
            bytes(self.machine.ram[FRAME_TRACKER_ADDR : FRAME_TRACKER_ADDR + 2]),
            bytes([hidden, 1]),
        )
        self.machine.flip()
        self.assertEqual(self.machine.hires_block, hidden)

    def test_the_next_frame_goes_to_the_block_that_left_the_screen(self):
        black = self.mode.compose(_frame((0, 0, 0)))
        self.mode.push(_api(self.machine), self.white)
        self.machine.flip()
        self.mode.push(_api(self.machine), black)
        self.assertEqual(_block(self.machine, BLOCKS[0]), black["pixels"].tobytes())
        self.assertEqual(_block(self.machine, BLOCKS[1]), self.white["pixels"].tobytes())

    def test_only_changed_bytes_cross_the_link(self):
        self.mode.push(_api(self.machine), self.white)
        self.machine.flip()
        self.assertEqual(self.machine.staged_bytes, FRAME_BYTES)
        pixels = self.white["pixels"].copy()
        pixels[[5, 9000, 9010]] = 0x23
        self.machine.staged_bytes = 0
        self.mode.push(_api(self.machine), {"pixels": pixels})
        self.assertEqual(self.machine.staged_bytes, 1 + 11)
        self.assertEqual(_block(self.machine, BLOCKS[0]), pixels.tobytes())

    def test_a_frame_already_showing_is_not_sent_again(self):
        self.mode.push(_api(self.machine), self.white)
        self.machine.flip()
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[_READY], 0)

    def test_a_repeated_frame_that_never_flipped_is_sent_again(self):
        self.mode.push(_api(self.machine), self.white)
        with (
            mock.patch.object(hires, "COMMIT_WAIT_TIMEOUT_S", 0.01),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[_READY], 0)
        self.machine.staged_bytes = 0
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.staged_bytes, FRAME_BYTES)
        self.assertEqual(self.machine.ram[_READY], 1)

    def test_a_cue_rides_its_frame_and_no_other(self):
        self.assertTrue(self.mode.cues_palette_changes)
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[PALETTE_CUE_ADDR], 0)
        self.machine.flip()
        self.mode.cue_palette_change(KAWARI_PALETTE_CUE)
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[PALETTE_CUE_ADDR], KAWARI_PALETTE_CUE)
        self.assertEqual(self.machine.ram[_READY], 1)
        self.machine.flip()
        self.machine.ram[PALETTE_CUE_ADDR] = 0
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[PALETTE_CUE_ADDR], 0)

    def test_a_cue_no_frame_carried_does_not_outlive_the_scene(self):
        self.mode.cue_palette_change(KAWARI_PALETTE_CUE)
        self.mode.teardown(_api(self.machine))
        self.mode.setup(_api(self.machine))
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[PALETTE_CUE_ADDR], 0)

    def test_a_frame_the_link_lost_part_of_is_not_shown_and_is_sent_whole(self):
        self.mode.push(_api(self.machine), self.white)
        self.machine.flip()
        self.mode.cue_palette_change(KAWARI_PALETTE_CUE)
        black = self.mode.compose(_frame((0, 0, 0)))
        self.machine.lose_address = hires.STAGING_ADDRS[1]
        self.mode.push(_api(self.machine), black)
        self.assertEqual(self.machine.ram[_READY], 0)
        self.machine.lose_address = None
        self.mode.push(_api(self.machine), black)
        self.assertEqual(_block(self.machine, BLOCKS[0]), black["pixels"].tobytes())
        self.assertEqual(self.machine.ram[PALETTE_CUE_ADDR], KAWARI_PALETTE_CUE)

    def test_a_lost_arm_is_not_waited_for(self):
        self.machine.lose_address = FRAME_TRACKER_ADDR
        self.mode.push(_api(self.machine), self.white)
        self.machine.lose_address = None
        self.mode.push(_api(self.machine), self.white)
        self.machine.flip()
        self.assertEqual(self.machine.hires_block, BLOCKS[1])

    def test_a_copy_that_does_not_finish_arms_nothing_and_is_retried(self):
        self.machine.stall_dma = True
        with (
            mock.patch.object(hires, "DMA_WAIT_S", 0.01),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            self.mode.push(_api(self.machine), self.white)
        self.assertEqual(self.machine.ram[_READY], 0)
        self.machine.stall_dma = False
        self.mode.push(_api(self.machine), self.white)
        self.assertEqual(_block(self.machine, BLOCKS[1]), self.white["pixels"].tobytes())

    def test_a_frame_that_never_flips_is_withdrawn(self):
        black = self.mode.compose(_frame((0, 0, 0)))
        self.mode.push(_api(self.machine), self.white)
        with (
            mock.patch.object(hires, "COMMIT_WAIT_TIMEOUT_S", 0.01),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            self.mode.push(_api(self.machine), black)
        self.assertEqual(self.machine.ram[_READY], 0)
        self.mode.push(_api(self.machine), black)
        self.machine.flip()
        self.assertEqual(self.machine.hires_block, BLOCKS[1])
        self.assertEqual(_block(self.machine, BLOCKS[1]), black["pixels"].tobytes())


class Kawari320Test(unittest.TestCase):
    """The 320x200 picture, whose four parts take turns in two staging areas."""

    HALF = 0x8000
    BYTES = 32000

    def setUp(self):
        self.machine = _Machine()
        self.machine.vram[:] = b"\x55" * len(self.machine.vram)
        self.mode = _set_up(self.machine, hires.Kawari320DisplayMode)
        rng = np.random.default_rng(320)
        self.first, self.second = (
            packed.PackedComposeBuffers(pixels=rng.integers(0, 256, self.BYTES, dtype=np.uint8))
            for _ in range(2)
        )

    def _picture(self, block: int) -> bytes:
        return bytes(self.machine.vram[block * self.HALF :][: self.BYTES])

    def test_setup_shows_black_in_the_320x200_mode(self):
        self.assertEqual(self.machine.hires_mode, kawari.HIRES_320X200)
        self.assertEqual(self.machine.hires_block, 0)
        for block in (0, 1):
            self.assertEqual(self._picture(block), bytes(self.BYTES))

    def test_a_frame_is_320_pixels_wide(self):
        self.assertEqual(len(self.mode.compose(_frame((0, 0, 0)))["pixels"]), self.BYTES)

    def test_pictures_alternate_between_the_halves_and_spare_the_palette_slot(self):
        slot = slice(kawari.PALETTE_SLOT, kawari.PALETTE_SLOT + kawari.COMPOSITE_COPY_BYTES)
        waiting = bytes(self.machine.vram[slot])
        self.mode.push(_api(self.machine), self.first)
        self.machine.flip()
        self.assertEqual(self.machine.hires_block, 1)
        self.mode.push(_api(self.machine), self.second)
        self.machine.flip()
        self.assertEqual(self.machine.hires_block, 0)
        self.assertEqual(self._picture(1), self.first["pixels"].tobytes())
        self.assertEqual(self._picture(0), self.second["pixels"].tobytes())
        self.assertEqual(bytes(self.machine.vram[slot]), waiting)

    def _show(self, pixels: np.ndarray) -> int:
        """Push `pixels`, flip to them, and return how many bytes were staged."""
        before = self.machine.staged_bytes
        self.mode.push(_api(self.machine), {"pixels": pixels})
        self.machine.flip()
        self.assertEqual(self._picture(self.machine.hires_block), pixels.tobytes())
        return self.machine.staged_bytes - before

    def test_a_block_that_has_held_no_frame_is_sent_whole(self):
        first = self.first["pixels"]
        changed = first.copy()
        changed[0] ^= 0xFF
        self.assertEqual(self._show(first), self.BYTES)
        self.assertEqual(self._show(changed), self.BYTES)

    def test_only_the_stretch_the_hidden_block_lacks_is_sent(self):
        first, second = self.first["pixels"], self.second["pixels"]
        self._show(first)
        self._show(second)
        for start, end in ((4000, 28000), (10, 11), (0, self.BYTES), (100, 20000)):
            with self.subTest(start=start, end=end):
                hidden = self.machine.hires_block ^ 1
                held = np.frombuffer(self._picture(hidden), dtype=np.uint8)
                frame = held.copy()
                frame[start:end] ^= 0xFF
                self.assertEqual(self._show(frame), end - start)

    def test_parts_take_turns_in_the_staging_areas_across_frames(self):
        self._show(self.first["pixels"])
        self._show(self.second["pixels"])
        three_parts = self.first["pixels"].copy()
        three_parts[4000:28000] ^= 0xFF
        one_part = self.second["pixels"].copy()
        one_part[0] ^= 0xFF
        with mock.patch.object(hires, "dram_copy_spans", wraps=hires.dram_copy_spans) as copy:
            self._show(three_parts)
            self._show(one_part)
        areas = [call.args[0] for call in copy.call_args_list]
        odd, even = areas[:2]
        self.assertNotEqual(odd, even)
        self.assertEqual(areas, [odd, even, odd, even])

    def test_going_back_to_the_hidden_frame_only_flips(self):
        self._show(self.first["pixels"])
        self._show(self.second["pixels"])
        self.assertEqual(self._show(self.first["pixels"]), 0)
        self.assertEqual(self.machine.hires_block, 1)

    def test_after_a_withdrawn_frame_both_blocks_are_sent_whole(self):
        first, second = self.first["pixels"], self.second["pixels"]
        self._show(first)
        self._show(second)
        self.mode.push(_api(self.machine), {"pixels": ~second})
        with (
            mock.patch.object(hires, "COMMIT_WAIT_TIMEOUT_S", 0.01),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            self.mode.push(_api(self.machine), {"pixels": ~second})
        self.assertEqual(self._show(second), self.BYTES)
        self.assertEqual(self._show(first), self.BYTES)

    def test_after_a_push_that_lost_a_write_both_blocks_are_sent_whole(self):
        first, second = self.first["pixels"], self.second["pixels"]
        self._show(first)
        self._show(second)
        self.machine.lose_address = hires.STAGING_ADDRS[1]
        self.mode.push(_api(self.machine), {"pixels": ~first})
        self.assertEqual(self.machine.ram[_READY], 0)
        self.machine.lose_address = None
        self.assertEqual(self._show(first), self.BYTES)
        self.assertEqual(self._show(second), self.BYTES)

    def test_a_second_setup_sends_both_blocks_whole(self):
        first, second = self.first["pixels"], self.second["pixels"]
        self._show(first)
        self._show(second)
        self.mode.teardown(_api(self.machine))
        self.mode.setup(_api(self.machine))
        self.assertEqual(self._show(first), self.BYTES)
        self.assertEqual(self._show(second), self.BYTES)


class _RunsCoprocessor(_Machine):
    """A Kawari whose co-processor, where `cap_hi` gives it one, runs what is
    in its video memory. `unpack` runs it until it waits for a job."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._mpu: MPU | None = None

    def _control_coprocessor(self, value: int) -> None:
        super()._control_coprocessor(value)
        if value != kawari.COPROCESSOR_RUNNING:
            self._mpu = None
            return
        start = int.from_bytes(self.overlay[kawari.OVERLAY_COPROCESSOR_START :][:2], "little")
        self._mpu = MPU(memory=self.vram, pc=start)
        # What leaving reset pushes.
        self.vram[0x01FB:0x01FE] = b"\x55\x55\x55"

    def unpack(self, cycles: float = math.inf) -> None:
        """Stops after `cycles` of its own too."""
        mpu = self._mpu
        assert mpu is not None, "the co-processor is in reset"
        limit = mpu.processorCycles + cycles
        # The poll loop is loads of absolute addresses, compares and branches,
        # never this many together while a frame is being unpacked.
        idle = 0
        for _ in range(1_000_000):
            idle = idle + 1 if self.vram[mpu.pc] in (0xAE, 0xE8, 0xEC, 0xF0, 0xD0) else 0
            if idle > 12 or mpu.processorCycles >= limit:
                return
            mpu.step()
        raise AssertionError("the co-processor never came back for a job")


class _CoprocessorMachine(_RunsCoprocessor):
    """A C64 behind a TeensyROM+ whose Kawari has a co-processor. `field` is
    one raster IRQ."""

    def __init__(self, **kwargs):
        super().__init__(cap_hi=kawari.CAP_HI_COPROCESSOR, **kwargs)
        self.holds: list[int] = []

    def write_memory(self, address: str, data_hex: str) -> None:
        if int(address, 16) == _FLIP_HOLD:
            self.holds.append(int(data_hex, 16))
        super().write_memory(address, data_hex)

    def field(self, *, line: int = 251) -> None:
        mem = ObservableMemory(subject=self.ram)
        registers = range(0xD02F, 0xD040)
        mem.subscribe_to_read(registers, lambda a: (self.read_memory(a, 1) or b"\xff")[0])
        mem.subscribe_to_read(
            [kawari.DMA_COUNT, kawari.DMA_COUNT + 1],
            lambda a: self.dma_count.to_bytes(2, "little")[a - kawari.DMA_COUNT],
        )
        mem.subscribe_to_write(registers, self._register)
        mem.subscribe_to_read([0xD012], lambda _a: line)
        mem.subscribe_to_read([0xD019], lambda _a: 0x01)
        mpu = MPU(memory=mem, pc=BANK_SWAP_IRQ_HANDLER_ADDR)
        for _ in range(500):
            if mpu.pc == KERNAL.IRQ_HANDLER:
                return
            mpu.step()
        raise AssertionError("the IRQ never chained to the kernal")

    def _register(self, addr: int, value: int) -> int:
        self._write(addr, value)
        return value

    def flip(self) -> None:
        self.unpack()
        self.field()


class CoprocessorTest(unittest.TestCase):
    """Frames cross the link packed, and the co-processor unpacks them."""

    MODES = (hires.Kawari160DisplayMode, hires.Kawari320DisplayMode)

    def _each_mode(self):
        for mode_class in self.MODES:
            with self.subTest(mode=mode_class.name):
                machine = _CoprocessorMachine()
                machine.vram[:] = b"\x55" * len(machine.vram)
                yield machine, _set_up(machine, mode_class)

    def _shown(self, machine: _Machine, mode: hires.KawariHiresDisplayMode) -> bytes:
        start = machine.hires_block * mode.block_bytes
        return bytes(machine.vram[start : start + mode.frame_bytes])

    def _show(self, machine, mode, pixels: np.ndarray) -> int:
        """Push `pixels`, flip to them, and return how many bytes were staged."""
        before = machine.staged_bytes
        mode.push(_api(machine), {"pixels": pixels})
        machine.flip()
        self.assertEqual(self._shown(machine, mode), pixels.tobytes())
        self.assertEqual(machine.ram[_READY], 0)
        return machine.staged_bytes - before

    def test_setup_shows_black_with_the_program_waiting(self):
        for machine, mode in self._each_mode():
            for block in mode.unpack_layout.blocks:
                start = block * mode.block_bytes
                self.assertEqual(
                    machine.vram[start : start + mode.frame_bytes], bytes(mode.frame_bytes)
                )
            self.assertEqual(machine.hires_block, mode.unpack_layout.blocks[0])
            self.assertEqual(
                machine.coprocessor_starts,
                [(mode.unpack_layout.done + 1, kawari.COPROCESSOR_FULL_SPEED)],
            )
            machine.unpack()

    def test_a_video_plays_from_small_payloads(self):
        for machine, mode in self._each_mode():
            sizes = [self._show(machine, mode, f["pixels"]) for f in _video(mode, 6)]
            self.assertGreater(sizes[0], mode.frame_bytes)
            self.assertLess(max(sizes[1:]), mode.frame_bytes // 20)
            self.assertEqual(len(machine.coprocessor_starts), 1)

    def test_frames_with_nothing_in_common_all_arrive(self):
        for machine, mode in self._each_mode():
            for seed in range(3):
                self._show(machine, mode, _picture(mode, seed)["pixels"])

    def test_a_frame_still_being_unpacked_is_not_shown(self):
        for machine, mode in self._each_mode():
            mode.push(_api(machine), _picture(mode, 1))
            machine.field()
            self.assertEqual(machine.hires_block, mode.unpack_layout.blocks[0])
            self.assertEqual(machine.ram[_READY], 1)
            machine.flip()
            self.assertEqual(machine.hires_block, mode.unpack_layout.blocks[1])

    def test_a_frame_that_never_flips_restarts_the_program(self):
        for machine, mode in self._each_mode():
            first, second, third = (_picture(mode, seed)["pixels"] for seed in range(3))
            self._show(machine, mode, first)
            mode.push(_api(machine), {"pixels": second})
            with (
                mock.patch.object(hires, "COMMIT_WAIT_TIMEOUT_S", 0.01),
                self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
            ):
                mode.push(_api(machine), {"pixels": third})
            self._show(machine, mode, third)
            self._show(machine, mode, second)
            self.assertEqual(len(machine.coprocessor_starts), 2)

    def test_a_repeated_frame_that_never_flips_restarts_the_program(self):
        for machine, mode in self._each_mode():
            pixels = _picture(mode, 1)["pixels"]
            mode.push(_api(machine), {"pixels": pixels})
            with (
                mock.patch.object(hires, "COMMIT_WAIT_TIMEOUT_S", 0.01),
                self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
            ):
                mode.push(_api(machine), {"pixels": pixels})
            self._show(machine, mode, pixels)
            self.assertEqual(len(machine.coprocessor_starts), 2)

    def test_a_lost_write_restarts_the_program_and_sends_the_frame_whole(self):
        for lose_address in (*hires.STAGING_ADDRS, FRAME_TRACKER_ADDR):
            for machine, mode in self._each_mode():
                first, second = (_picture(mode, seed)["pixels"] for seed in range(2))
                self._show(machine, mode, first)
                self._show(machine, mode, second)
                machine.lose_address = lose_address
                mode.push(_api(machine), {"pixels": first})
                machine.lose_address = None
                self.assertGreater(machine.losses, 0)
                self.assertGreater(self._show(machine, mode, first), mode.frame_bytes)
                self._show(machine, mode, second)

    def test_a_frame_that_lost_its_payload_is_not_shown_by_the_restart(self):
        for machine, mode in self._each_mode():
            machine.lose_address = hires.STAGING_ADDRS[0]
            mode.push(_api(machine), {"pixels": np.zeros(mode.frame_bytes, np.uint8)})
            machine.lose_address = None
            self.assertEqual(machine.ram[_READY], 1)
            assert machine.kawari is not None
            start = machine.kawari.start_coprocessor

            def then_an_irq(address: int, machine=machine, start=start) -> bool:
                started = start(address)
                machine.field()
                return started

            with mock.patch.object(machine.kawari, "start_coprocessor", then_an_irq):
                mode.push(_api(machine), _picture(mode, 1))
            self.assertEqual(machine.hires_block, mode.unpack_layout.blocks[0])

    def test_a_job_left_in_video_memory_is_not_taken(self):
        for mode_class in self.MODES:
            with self.subTest(mode=mode_class.name):
                machine = _CoprocessorMachine()
                machine.vram[:] = b"\x01" * len(machine.vram)
                mode = _set_up(machine, mode_class)
                machine.unpack()
                self.assertEqual(machine.vram[mode.unpack_layout.done], 0)

    def test_a_program_that_does_not_load_shows_nothing_and_is_tried_again(self):
        for machine, mode in self._each_mode():
            pixels = _picture(mode, 1)["pixels"]
            mode._forget_frames()
            with mock.patch.object(machine.kawari, "load_vram", return_value=False):
                mode.push(_api(machine), {"pixels": pixels})
            self.assertEqual((machine.staged_bytes, machine.ram[_READY]), (0, 0))
            self._show(machine, mode, pixels)

    def test_setup_fails_when_the_program_does_not_load(self):
        with (
            mock.patch.object(kawari.Kawari, "load_vram", return_value=False),
            self.assertRaisesRegex(RuntimeError, "co-processor"),
        ):
            _set_up(_CoprocessorMachine())

    def test_a_palette_change_holds_the_flip_off_the_registers(self):
        for machine, mode in self._each_mode():
            assert machine.kawari is not None
            mode.push(_api(machine), _picture(mode, 1))
            machine.unpack()
            machine.holds.clear()
            write_flags = kawari._write_flags

            def with_an_irq(bus, flags, machine=machine, write_flags=write_flags):
                write_flags(bus, flags)
                machine.field()

            with mock.patch.object(kawari, "_write_flags", with_an_irq):
                channels = [21] * kawari.PALETTE_CHANNELS
                self.assertEqual(machine.kawari.write_palette(channels), tuple(channels))
            self.assertEqual(machine.holds, [1, 0])
            machine.field()
            self.assertEqual(machine.hires_block, mode.unpack_layout.blocks[1])

    def test_a_hold_whose_release_was_lost_is_released_again(self):
        for machine, mode in self._each_mode():
            assert machine.kawari is not None
            with _first_release_lost(machine, _FLIP_HOLD):
                machine.kawari.write_palette([21] * kawari.PALETTE_CHANNELS)
            self.assertEqual(machine.losses, 1)
            self._show(machine, mode, _picture(mode, 1)["pixels"])

    def test_a_hold_that_is_never_released_is_logged(self):
        machine = _CoprocessorMachine()
        _set_up(machine)
        assert machine.kawari is not None
        with (
            _first_release_lost(machine, _FLIP_HOLD, times=CONFIRM_TRIES),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            machine.kawari.write_palette([21] * kawari.PALETTE_CHANNELS)

    def test_a_cued_frame_changes_the_palette_with_its_flip(self):
        for machine, mode in self._each_mode():
            assert machine.kawari is not None
            channels = [33] * kawari.PALETTE_CHANNELS
            self.assertTrue(machine.kawari.stage_palette(channels, lambda: False))
            mode.cue_palette_change(KAWARI_PALETTE_CUE)
            mode.push(_api(machine), _picture(mode, 1))
            self.assertNotEqual(machine.palette_6bit(), channels)
            machine.flip()
            self.assertEqual(machine.palette_6bit(), channels)

    def test_painted_rows_reach_the_picture_on_screen(self):
        for machine, mode in self._each_mode():
            row = np.full(mode.frame_target_size[0] // 2, 0x11, dtype=np.uint8)
            mode.paint_shown_rows(_api(machine), 2, row)
            self.assertEqual(self._shown(machine, mode)[2 * len(row) : 3 * len(row)], row.tobytes())

    def test_teardown_stops_the_program_and_lifts_the_hold(self):
        for machine, mode in self._each_mode():
            assert machine.kawari is not None
            with mock.patch.object(hires, "uninstall_bank_swap_irq"):
                mode.teardown(_api(machine))
            self.assertIsNone(machine._mpu)
            self.assertFalse(machine.active)
            machine.holds.clear()
            machine.kawari.write_palette([0] * kawari.PALETTE_CHANNELS)
            self.assertEqual(machine.holds, [])

    def test_a_second_scene_on_the_same_kawari_starts_afresh(self):
        for machine, mode in self._each_mode():
            self._show(machine, mode, _picture(mode, 1)["pixels"])
            with mock.patch.object(hires, "uninstall_bank_swap_irq"):
                mode.teardown(_api(machine))
            mode.setup(_api(machine))
            self._show(machine, mode, _picture(mode, 2)["pixels"])


class StagingAreaTest(unittest.TestCase):
    def test_no_rom_covers_a_staging_area(self):
        for start in hires.STAGING_ADDRS:
            with self.subTest(start=hex(start)):
                end = start + hires.PART_BYTES
                for window in (range(0x1000, 0x2000), range(0x8000, 0x10000)):
                    self.assertFalse(range(max(start, window.start), min(end, window.stop)))


class TeardownTest(unittest.TestCase):
    def test_turns_hires_off_and_locks_the_kawari(self):
        machine = _Machine()
        mode = _set_up(machine)
        with mock.patch.object(hires, "uninstall_bank_swap_irq") as uninstall:
            mode.teardown(_api(machine))
        uninstall.assert_called_once()
        self.assertEqual((machine.hires_mode, machine.active), (0, False))

    def test_a_mode_never_set_up_touches_nothing(self):
        machine = _Machine()
        with mock.patch.object(hires, "uninstall_bank_swap_irq") as uninstall:
            hires.Kawari160DisplayMode().teardown(_api(machine))
        uninstall.assert_not_called()


class WiringTest(unittest.TestCase):
    def test_a_scene_that_names_it_gets_it(self):
        mode = scene_factory._build_display_mode("kawari160")
        self.assertIsInstance(mode, hires.Kawari160DisplayMode)

    def test_the_320_mode_is_built_by_name(self):
        mode = scene_factory._build_display_mode("kawari320")
        self.assertIsInstance(mode, hires.Kawari320DisplayMode)

    def test_color_match_auto_is_perceptual_for_both(self):
        for display in ("kawari160", "kawari320"):
            with self.subTest(display=display):
                self.assertTrue(scene_factory.resolve_color_match("auto", display))

    def test_a_video_takes_both(self):
        with tempfile.NamedTemporaryFile(suffix=".mp4") as clip:
            for display in ("kawari160", "kawari320"):
                with self.subTest(display=display):
                    scene_factory.validate_scene_cfg(
                        SceneCfg(type="video", display=display, file=clip.name),
                        Config(),
                        audio_enabled=False,
                    )

    def test_random_never_picks_either(self):
        for display in ("kawari160", "kawari320"):
            self.assertNotIn(display, scene_factory.QUANTIZING_DISPLAYS)
            self.assertNotIn(display, scene_factory.SLIDESHOW_RANDOM_DISPLAYS)

    def test_a_sid_player_cannot_share_the_irq(self):
        cfg = Config()
        with tempfile.NamedTemporaryFile(suffix=".sid") as tune:
            for display in ("kawari160", "kawari320"):
                s = SceneCfg(type="generative", audio_source="sid", file=tune.name, display=display)
                with self.subTest(display=display), self.assertRaisesRegex(ValueError, "IRQ"):
                    scene_factory._validate_generative(s, cfg)


_HOLD = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_HOLD
_ARMED = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_ARMED
_STATE = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_STATE
_VBLANK = 251


_REU_SIZES = {"128 KB": 128 << 10, "512 KB": 512 << 10, "16 MB": 16 << 20}


class _Ultimate(_RunsCoprocessor):
    """A C64 with a Kawari behind an Ultimate II+, whose REU the host writes
    and whose raster IRQ `field` runs on a 6502. `holds` lists each value
    stored to the hold byte with the count of flushes made before it.

    The REU is `reu_size` as the firmware labels it, and refuses any address
    past its end. A TeensyROM+ `profile` puts a TeensyROM+ in the Ultimate's
    place, whose REU reads its bank back as written."""

    def __init__(self, *, reu_size: str = "16 MB", profile=ULTIMATE_PROFILE, **kwargs):
        super().__init__(family=profile.family, **kwargs)
        self.profile = profile
        self.reu_size = reu_size
        self.reu = bytearray(_REU_SIZES[reu_size])
        self.reu_writes = 0
        self.flushes = 0
        self.holds: list[tuple[int, int]] = []
        self.dram_copies = 0
        self.payloads: list[bytes] = []
        # How much of the next REU write arrives before the connection drops.
        self.cut_off_after: float | None = None
        # The one buffer the firmware receives every command into.
        self._received = bytearray(b"\xff" * 0x10000)
        # What the last `field` took, the CPU's halts for the REU included.
        self.irq_cycles = 0

    def reu_write(self, reu_offset: int, data: bytes) -> None:
        assert reu_offset + len(data) <= len(self.reu), f"a write to ${reu_offset:06X}"
        arrived = data
        if self.cut_off_after is not None:
            arrived = data[: int(len(data) * self.cut_off_after)]
            self.cut_off_after = None
            self.losses += 1
        self._received[: len(arrived)] = arrived
        # The firmware stores the length the command announced.
        self.reu[reu_offset : reu_offset + len(data)] = self._received[: len(data)]
        self.reu_writes += 1
        self.payloads.append(bytes(data))

    def flush(self) -> None:
        self.flushes += 1

    def write_memory(self, address: str, data_hex: str) -> None:
        if int(address, 16) == self.lose_address:
            self.losses += 1
            return
        super().write_memory(address, data_hex)

    def _write(self, addr: int, value: int) -> None:
        if addr == _HOLD:
            self.holds.append((value, self.flushes))
        super()._write(addr, value)

    def field(self, *, line: int = _VBLANK) -> None:
        """One raster IRQ through whatever handler the mode installed."""
        mem = ObservableMemory(subject=self.ram)
        mem.subscribe_to_read(
            [kawari.DMA_COUNT, kawari.DMA_COUNT + 1],
            lambda a: self.dma_count.to_bytes(2, "little")[a - kawari.DMA_COUNT],
        )
        mem.subscribe_to_read(
            [kawari.VIDEO_MEM_1_VAL], lambda a: (self.read_memory(a, 1) or b"\xff")[0]
        )
        mem.subscribe_to_read([0xD012], lambda _a: line)
        mem.subscribe_to_read([0xD019], lambda _a: 0x01)
        mem.subscribe_to_write(range(0xD02F, 0xD040), self._register)
        mem.subscribe_to_write([REU.COMMAND], self._reu_command)
        if self.profile.family == "ultimate":
            mem.subscribe_to_read([REU.REU_ADDR_HI], lambda a: ultimate_bank_readback(self.ram[a]))
        self.irq_cycles = 0
        mpu = MPU(memory=mem)
        mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        for _ in range(100_000):
            if mpu.pc == KERNAL.IRQ_HANDLER:
                self.irq_cycles += mpu.processorCycles
                return
            mpu.step()
        raise AssertionError("the IRQ never chained to the kernal")

    def _register(self, addr: int, value: int) -> int:
        if addr == kawari.VIDEO_MEM_1_VAL and value == kawari.DMA_COPY_DRAM:
            self.dram_copies += 1
        self._write(addr, value)
        return value

    def _reu_command(self, _addr: int, value: int) -> None:
        assert value == REU.CMD_FETCH_EXEC
        ram = self.ram
        c64 = ram[REU.C64_ADDR_LO] | ram[REU.C64_ADDR_HI] << 8
        reu = ram[REU.REU_ADDR_LO] | ram[REU.REU_ADDR_MI] << 8 | ram[REU.REU_ADDR_HI] << 16
        length = ram[REU.LENGTH_LO] | ram[REU.LENGTH_HI] << 8
        assert reu + length <= len(self.reu), f"a fetch from ${reu:06X}"
        ram[c64 : c64 + length] = self.reu[reu : reu + length]
        self.irq_cycles += length
        c64, reu = c64 + length, reu + length
        ram[REU.C64_ADDR_LO], ram[REU.C64_ADDR_HI] = c64 & 0xFF, c64 >> 8
        ram[REU.REU_ADDR_LO : REU.REU_ADDR_HI + 1] = reu.to_bytes(3, "little")


def _set_up_ultimate(
    machine: _Ultimate,
    mode_class: type[hires.KawariHiresDisplayMode] = hires.Kawari160DisplayMode,
    *,
    nmi_audio: bool = True,
) -> hires.KawariHiresDisplayMode:
    with (
        mock.patch.object(hw_provision, "read_reu_config", return_value=(True, machine.reu_size)),
        mock.patch.object(modes_irq, "wait_out_reu_copy"),
    ):
        return _set_up(machine, mode_class, nmi_audio=nmi_audio)


class _Clock:
    """`time.monotonic` for the mode, moved on by hand; each read is a
    minute after the last unless `step` says otherwise."""

    def __init__(self, step: float = 60.0):
        self.now = 1000.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def _with_clock(test: unittest.TestCase, clock: _Clock) -> None:
    patcher = mock.patch.object(hires.time, "monotonic", clock)
    patcher.start()
    test.addCleanup(patcher.stop)


def _picture(mode: hires.KawariHiresDisplayMode, seed: int) -> PackedComposeBuffers:
    rng = np.random.default_rng(seed)
    return {"pixels": rng.integers(0, 256, mode.frame_bytes, dtype=np.uint8)}


def _push_cut_off(
    machine: _Ultimate,
    mode: hires.KawariHiresDisplayMode,
    picture: PackedComposeBuffers,
    share: float,
    *,
    armed: bool,
) -> None:
    """Push with only `share` of the payload arriving. The redial after it
    delivers the frame's number too, if `armed`."""
    machine.cut_off_after = share
    machine.lose_address = None if armed else _ARMED
    mode.push(_api(machine), picture)
    machine.lose_address = None


def _push_lost_unnoticed(
    machine: _Ultimate, mode: hires.KawariHiresDisplayMode, picture: PackedComposeBuffers
) -> None:
    """Push while the kernel takes writes the Ultimate never gets."""
    with (
        mock.patch.object(machine, "reu_write"),
        mock.patch.object(machine, "write_memory"),
    ):
        mode.push(_api(machine), picture)


def _video(mode: hires.KawariHiresDisplayMode, frames: int) -> list[PackedComposeBuffers]:
    """Frames that each change a few bytes of the one before."""
    pixels = _picture(mode, 99)["pixels"]
    out = []
    for n in range(frames):
        pixels = pixels.copy()
        pixels[n * 7 % mode.frame_bytes] ^= 0xFF
        out.append({"pixels": pixels})
    return out


# Wider than a run costs the C64 on any link, so no cost merges across it.
_WIDE_GAP = 200
_SLOTS_16M = modes_irq.KAWARI_REU_BASE

_MODES: tuple[tuple[type[hires.KawariHiresDisplayMode], int], ...] = (
    (hires.Kawari160DisplayMode, 2),
    (hires.Kawari320DisplayMode, 4),
)


class UltimateSetupTest(unittest.TestCase):
    def test_needs_the_reu_enabled_at_a_size_it_can_tell(self):
        for answer in ((False, "16 MB"), (None, None), (True, None), (True, "64 GB")):
            with (
                self.subTest(answer=answer),
                mock.patch.object(hw_provision, "read_reu_config", return_value=answer),
                self.assertRaisesRegex(RuntimeError, "REU"),
            ):
                _set_up(_Ultimate())

    def test_refuses_a_reu_too_small_for_the_slots(self):
        machine = _Ultimate(reu_size="128 KB")
        with self.assertRaisesRegex(RuntimeError, "128 KiB REU"):
            _set_up_ultimate(machine)
        self.assertEqual(machine.reu_writes, 0)

    def test_takes_no_palette_cues(self):
        self.assertFalse(_set_up_ultimate(_Ultimate()).cues_palette_changes)

    def test_a_field_with_nothing_armed_changes_nothing(self):
        machine = _Ultimate()
        _set_up_ultimate(machine)
        machine.field()
        self.assertEqual((machine.hires_block, machine.dram_copies), (BLOCKS[0], 0))


class UltimatePushTest(unittest.TestCase):
    """Each frame crosses the link once, as the runs it changed, into the
    REU, and the C64 does the rest a field at a time."""

    def _set_up(
        self,
        mode_class: type[hires.KawariHiresDisplayMode] = hires.Kawari160DisplayMode,
        *,
        nmi_audio: bool = True,
    ) -> None:
        self.machine = _Ultimate()
        self.mode = _set_up_ultimate(self.machine, mode_class, nmi_audio=nmi_audio)
        self.api = _api(self.machine)
        self.blocks = mode_class.blocks
        self.clock = _Clock()
        _with_clock(self, self.clock)

    def _shown(self) -> bytes:
        start = self.machine.hires_block * self.mode.block_bytes
        return bytes(self.machine.vram[start : start + self.mode.frame_bytes])

    def _fields(self, count: int) -> None:
        for _ in range(count):
            self.machine.field()

    def _until_shown(self, picture: PackedComposeBuffers, limit: int = 12) -> int:
        """Fields until `picture` is on screen."""
        for n in range(1, limit + 1):
            self.machine.field()
            if self._shown() == picture["pixels"].tobytes():
                return n
        raise AssertionError("the frame never showed")

    def _until_applied(self, limit: int = 12) -> None:
        for _ in range(limit):
            self.machine.field()
            if self.machine.ram[_STATE] == KAWARI_DELTA_APPLIED:
                return
        raise AssertionError("the frame was never applied")

    def _header(self, number: int) -> frame_delta.Header:
        start = kawari_reu_slot(_SLOTS_16M, number)
        return frame_delta.header(bytes(self.machine.reu[start : start + 0x8000]))

    def test_a_frame_flips_once_its_runs_are_copied(self):
        for mode_class, _parts in _MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                picture = _picture(self.mode, 1)
                self.mode.push(self.api, picture)
                self._until_applied()
                self.assertEqual(self.machine.hires_block, self.blocks[0])
                self._fields(1)
                self.assertEqual(self.machine.hires_block, self.blocks[1])
                self.assertEqual(self._shown(), picture["pixels"].tobytes())

    def test_frames_alternate_blocks_through_every_slot(self):
        for mode_class, _parts in _MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                for n in range(KAWARI_REU_SLOTS + 2):
                    picture = _picture(self.mode, 10 + n)
                    self.mode.push(self.api, picture)
                    self._until_shown(picture)
                    self.assertEqual(self.machine.hires_block, self.blocks[(n + 1) % 2])

    def test_only_the_runs_a_frame_changed_cross_the_link(self):
        for mode_class, _parts in _MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                first, second = _picture(self.mode, 30), _picture(self.mode, 31)
                for picture in (first, second):
                    self.mode.push(self.api, picture)
                    self._until_shown(picture)
                third: PackedComposeBuffers = {"pixels": first["pixels"].copy()}
                third["pixels"][100:110] ^= 0xFF
                third["pixels"][5000] ^= 0x0F
                self.mode.push(self.api, third)
                self._until_shown(third)
                self.assertEqual(self.machine.reu_writes, 3)
                self.assertLess(len(self.machine.payloads[-1]), 40)

    def test_a_payload_cut_off_on_its_way_is_not_applied(self):
        for mode_class, _parts in _MODES:
            for share, armed in itertools.product((0.0, 0.1, 0.5, 0.97), (True, False)):
                with self.subTest(mode=mode_class.name, share=share, armed=armed):
                    self._set_up(mode_class)
                    pictures = [_picture(self.mode, seed) for seed in range(5)]
                    for picture in pictures[:2]:
                        self.mode.push(self.api, picture)
                        self._until_shown(picture)
                    copies = self.machine.dram_copies
                    _push_cut_off(self.machine, self.mode, pictures[2], share, armed=armed)
                    self._fields(3)
                    self.assertEqual(self.machine.dram_copies, copies)
                    for picture in pictures[3:]:
                        self.mode.push(self.api, picture)
                        self._until_shown(picture)

    def test_the_first_frame_for_each_block_is_a_keyframe(self):
        self._set_up()
        for picture in _video(self.mode, 3):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        keyframes = [frame_delta.header(p).keyframe for p in self.machine.payloads]
        self.assertEqual(keyframes, [True, True, False])

    def test_each_block_gets_a_keyframe_every_interval(self):
        self._set_up()
        for picture in _video(self.mode, hires.KEYFRAME_INTERVAL + 3):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        keyframes = [
            n for n, p in enumerate(self.machine.payloads) if frame_delta.header(p).keyframe
        ]
        interval = hires.KEYFRAME_INTERVAL
        self.assertEqual(keyframes, [0, 1, interval, interval + 1])

    def test_frames_armed_together_are_shown_in_turn(self):
        self._set_up()
        pictures = [_picture(self.mode, 20 + n) for n in range(3)]
        for picture in pictures:
            self.mode.push(self.api, picture)
        for picture in pictures:
            self._until_shown(picture)

    def test_a_frame_before_the_link_is_free_is_dropped(self):
        self._set_up()
        self.clock.step = 0.001
        first, second = _picture(self.mode, 60), _picture(self.mode, 61)
        self.mode.push(self.api, first)
        self.mode.push(self.api, second)
        self.assertEqual(self.machine.reu_writes, 1)
        self.clock.now += 1.0
        self.mode.push(self.api, second)
        self.assertEqual(self.machine.reu_writes, 2)

    def test_the_link_paces_the_frames_where_it_is_the_slower(self):
        self._set_up()
        self.machine.profile = replace(ULTIMATE_PROFILE).with_link_cost(ULTIMATE_II_PLUS_LINK_COST)
        self.clock.step = 0.0
        self.mode.push(self.api, _picture(self.mode, 62))
        free_at = self.mode._link_free_at - self.clock.now
        payload = self.machine.payloads[-1]
        link_s = (
            ULTIMATE_II_PLUS_LINK_COST.per_byte_s * len(payload)
            + ULTIMATE_II_PLUS_LINK_COST.floor_s
        ) / hires.VIDEO_LINK_SHARE
        self.assertAlmostEqual(free_at, link_s, places=4)

    def test_the_c64_paces_the_frames_where_it_is_the_slower(self):
        """A keyframe's runs take the C64 more fields than the link takes
        to carry them on an Ultimate 64."""
        for nmi_audio in (True, False):
            with self.subTest(nmi_audio=nmi_audio):
                self._set_up(nmi_audio=nmi_audio)
                self.clock.step = 0.0
                self.mode.push(self.api, _picture(self.mode, 63))
                free_at = self.mode._link_free_at - self.clock.now
                fields = 0
                while self.machine.ram[_STATE] != KAWARI_DELTA_APPLIED:
                    self.machine.field()
                    fields += 1
                field_s = 1 / 59.826
                self.assertAlmostEqual(free_at, (fields + 1) * field_s, places=3)

    def test_the_c64_pays_for_each_run_it_walks(self):
        """A delta of many one-byte runs is small, but its runs alone take
        the C64 several fields."""
        for nmi_audio in (True, False):
            with self.subTest(nmi_audio=nmi_audio):
                self._pays_for_each_run(nmi_audio=nmi_audio)

    def _pays_for_each_run(self, *, nmi_audio: bool) -> None:
        self._set_up(nmi_audio=nmi_audio)
        base = _picture(self.mode, 64)
        for picture in (base, _picture(self.mode, 65)):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        scattered = base["pixels"].copy()
        scattered[::_WIDE_GAP] ^= 0xFF
        self.clock.now += 60.0
        self.clock.step = 0.0
        self.mode.push(self.api, {"pixels": scattered})
        runs = frame_delta.header(self.machine.payloads[-1]).runs
        self.assertEqual(runs, -(-self.mode.frame_bytes // _WIDE_GAP))
        free_at = self.mode._link_free_at - self.clock.now
        fields = 0
        while self.machine.ram[_STATE] != KAWARI_DELTA_APPLIED:
            self.machine.field()
            fields += 1
        self.assertGreater(fields, 1)
        # A walk takes one more run once its budget is spent, so it can
        # finish a field before the host's count of whole budgets.
        field_s = 1 / 59.826
        self.assertGreaterEqual(free_at, (fields + 1) * field_s - 1e-3)
        self.assertLess(free_at, (fields + 2) * field_s)

    def test_a_frame_the_c64_paces_sends_its_narrow_gaps(self):
        """Merging a gap costs the link its bytes and saves the C64 a run,
        which on an Ultimate 64 shortens the frame's interval."""
        self._set_up(nmi_audio=False)
        base = _picture(self.mode, 66)
        for picture in (base, _picture(self.mode, 67)):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        scattered = base["pixels"].copy()
        scattered[::40] ^= 0xFF
        self.clock.now += 60.0
        self.clock.step = 0.0
        self.mode.push(self.api, {"pixels": scattered})
        payload = self.machine.payloads[-1]
        uncosted = frame_delta.encode(
            base["pixels"],
            scattered,
            number=1,
            max_runs=hires.KAWARI_MAX_RUNS,
            max_run_bytes=modes_irq.KAWARI_MAX_RUN_BYTES,
        )
        self.assertLess(frame_delta.header(payload).runs, frame_delta.header(uncosted).runs)
        self.assertEqual(frame_delta.apply(base["pixels"].tobytes(), payload), scattered.tobytes())
        free_at = self.mode._link_free_at - self.clock.now
        self.assertLess(free_at, self._interval_s(uncosted))
        self._until_shown({"pixels": scattered})

    def _interval_s(self, payload: bytes) -> float:
        runs = frame_delta.header(payload).runs
        return self.mode._pace(self.machine.profile, len(payload), runs, None).interval_s

    def test_each_pushed_frame_is_logged_with_its_size_and_pace(self):
        self._set_up()
        self.clock.step = 0.0
        with self.assertLogs("c64cast.video.modes.kawari_hires", "DEBUG") as logs:
            self.mode.push(self.api, _picture(self.mode, 68))
        payload = self.machine.payloads[-1]
        pace = self.mode._pace(
            self.machine.profile, len(payload), frame_delta.header(payload).runs, None
        )
        (line,) = logs.output
        self.assertIn(f"{len(payload)} bytes", line)
        self.assertIn(f"{frame_delta.header(payload).runs} runs", line)
        self.assertIn(f"{pace.fields} fields", line)
        self.assertIn(f"{pace.interval_s * 1e3:.1f} ms", line)
        self.assertIn("(keyframe)", line)
        self.assertEqual(logs.records[0].levelname, "DEBUG")

    def test_a_delta_frame_is_logged_without_the_keyframe_mark(self):
        self._set_up()
        base = _picture(self.mode, 68)
        for picture in (base, _picture(self.mode, 69)):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        self.clock.now += 60.0
        self.clock.step = 0.0
        changed = base["pixels"].copy()
        changed[:40] ^= 0xFF
        with self.assertLogs("c64cast.video.modes.kawari_hires", "DEBUG") as logs:
            self.mode.push(self.api, {"pixels": changed})
        self.assertFalse(frame_delta.header(self.machine.payloads[-1]).keyframe)
        (line,) = logs.output
        self.assertNotIn("keyframe", line)

    def test_the_c64_never_writes_the_armed_number(self):
        self._set_up()
        self.mode.push(self.api, _picture(self.mode, 5))
        armed = self.machine.ram[_ARMED]
        self._fields(6)
        self.assertEqual(self.machine.ram[_ARMED], armed)

    def test_a_still_is_written_once(self):
        self._set_up()
        picture = _picture(self.mode, 6)
        self.mode.push(self.api, picture)
        self.mode.push(self.api, picture)
        self.assertEqual(self.machine.reu_writes, 1)

    def test_a_frame_whose_arming_was_lost_is_sent_again(self):
        self._set_up()
        picture = _picture(self.mode, 7)
        self.machine.lose_address = _ARMED
        self.mode.push(self.api, picture)
        self.machine.lose_address = None
        self.mode.push(self.api, picture)
        self.assertEqual(self.machine.reu_writes, 2)
        self._until_shown(picture)

    def test_after_a_lost_write_each_block_gets_a_keyframe(self):
        self._set_up()
        pictures = _video(self.mode, 6)
        for picture in pictures[:3]:
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        self.machine.cut_off_after = 1.0
        self.mode.push(self.api, pictures[3])
        self._until_shown(pictures[3])
        for picture in pictures[4:]:
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        keyframes = [frame_delta.header(p).keyframe for p in self.machine.payloads]
        self.assertEqual(keyframes, [True, True, False, False, True, True])

    def test_a_still_whose_loss_shows_after_its_push_is_sent_again(self):
        self._set_up()
        first, still = _picture(self.mode, 1), _picture(self.mode, 2)
        self.mode.push(self.api, first)
        self._until_shown(first)
        _push_lost_unnoticed(self.machine, self.mode, still)
        self.machine.losses += 1
        self.mode.push(self.api, still)
        self._until_shown(still)

    def test_teardown_waits_out_a_copy_the_irq_may_be_making(self):
        self._set_up()
        with mock.patch.object(modes_irq, "wait_out_reu_copy") as drain:
            self.mode.teardown(self.api)
        drain.assert_called_once_with()

    def test_nothing_moves_while_a_copy_runs(self):
        self._set_up()
        picture = _picture(self.mode, 8)
        self.mode.push(self.api, picture)
        self._fields(1)
        copies = self.machine.dram_copies
        self.machine.dma_count = 100
        self._fields(4)
        self.assertEqual(
            (self.machine.hires_block, self.machine.dram_copies), (self.blocks[0], copies)
        )
        self.machine.dma_count = 0
        self._until_shown(picture)

    def test_the_flip_waits_for_the_commit_window(self):
        self._set_up()
        self.mode.push(self.api, _picture(self.mode, 9))
        self._until_applied()
        self.machine.field(line=100)
        self.assertEqual(self.machine.hires_block, self.blocks[0])
        self._fields(1)
        self.assertEqual(self.machine.hires_block, self.blocks[1])


class UltimateCoprocessorTest(unittest.TestCase):
    """Over an Ultimate the C64 copies each packed frame out of the REU into
    video memory, and flips once the co-processor has unpacked it."""

    MODES = (hires.Kawari160DisplayMode, hires.Kawari320DisplayMode)

    def _set_up(self, mode_class: type[hires.KawariHiresDisplayMode], **kwargs) -> None:
        self.machine = _Ultimate(cap_hi=kawari.CAP_HI_COPROCESSOR, **kwargs)
        self.machine.vram[:] = b"\x55" * len(self.machine.vram)
        self.mode = _set_up_ultimate(self.machine, mode_class)
        self.api = _api(self.machine)
        self.blocks = mode_class.unpack_layout.blocks
        self.clock = _Clock()
        _with_clock(self, self.clock)

    def _each_mode(self) -> Iterator[None]:
        for mode_class in self.MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                yield

    def _shown(self) -> bytes:
        start = self.machine.hires_block * self.mode.block_bytes
        return bytes(self.machine.vram[start : start + self.mode.frame_bytes])

    def _fields(self, count: int) -> None:
        for _ in range(count):
            self.machine.field()
            self.machine.unpack()

    def _until_shown(self, picture: PackedComposeBuffers, limit: int = 12) -> None:
        for _ in range(limit):
            self._fields(1)
            if self._shown() == picture["pixels"].tobytes():
                return
        raise AssertionError("the frame never showed")

    def _until_applied(self) -> None:
        for _ in range(12):
            self.machine.field()
            if self.machine.ram[_STATE] == KAWARI_DELTA_APPLIED:
                return
        raise AssertionError("the frame was never applied")

    def test_setup_shows_black_with_the_program_waiting(self):
        for _ in self._each_mode():
            self.assertEqual(self.machine.hires_block, self.blocks[0])
            for block in self.blocks:
                start = block * self.mode.block_bytes
                picture = self.machine.vram[start : start + self.mode.frame_bytes]
                self.assertEqual(picture, bytes(self.mode.frame_bytes))
            self.assertEqual(len(self.machine.coprocessor_starts), 1)
            self._fields(2)
            self.assertEqual(self.machine.hires_block, self.blocks[0])

    def test_a_video_plays_through_every_slot_and_keyframe(self):
        for _ in self._each_mode():
            for n, picture in enumerate(_video(self.mode, hires.KEYFRAME_INTERVAL + 5), start=1):
                self.mode.push(self.api, picture)
                self._until_shown(picture)
                self.assertEqual(self.machine.hires_block, self.blocks[n & 1])
            interval = hires.KEYFRAME_INTERVAL
            sizes = [len(p) for p in self.machine.payloads]
            keyframes = [
                n for n, p in enumerate(self.machine.payloads) if frame_delta.header(p).keyframe
            ]
            self.assertEqual(keyframes, [0, 1, interval, interval + 1])
            self.assertLess(max(sizes[2:interval]), self.mode.frame_bytes // 20)

    def test_the_frame_numbers_wrap(self):
        self._set_up(hires.Kawari160DisplayMode)
        last = 0xFC
        self.mode._frame_number = last
        for offset in (KAWARI_DELTA_OFF_ARMED, KAWARI_DELTA_OFF_TAKEN, KAWARI_DELTA_OFF_HELD_SHOWN):
            self.machine.ram[FRAME_TRACKER_ADDR + offset] = last
        for picture in _video(self.mode, 8):
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        self.assertEqual(self.machine.ram[_ARMED], 4)

    def test_frames_with_nothing_in_common_fit_their_slots(self):
        for _ in self._each_mode():
            for seed in range(KAWARI_REU_SLOTS + 1):
                picture = _picture(self.mode, seed)
                self.mode.push(self.api, picture)
                self._until_shown(picture)
            largest = max(len(p) for p in self.machine.payloads)
            self.assertGreater(largest, self.mode.frame_bytes)
            self.assertLessEqual(largest, KAWARI_REU_SLOT_STRIDE)

    def test_a_frame_still_being_unpacked_is_not_shown(self):
        for _ in self._each_mode():
            picture = _picture(self.mode, 1)
            self.mode.push(self.api, picture)
            self._until_applied()
            for _field in range(3):
                self.machine.field()
            self.assertEqual(self.machine.hires_block, self.blocks[0])
            self.machine.unpack()
            self.machine.field()
            self.assertEqual(self._shown(), picture["pixels"].tobytes())

    def test_the_flip_waits_for_the_commit_window(self):
        for _ in self._each_mode():
            self.mode.push(self.api, _picture(self.mode, 9))
            self._until_applied()
            self.machine.unpack()
            self.machine.field(line=100)
            self.assertEqual(self.machine.hires_block, self.blocks[0])
            self.machine.field()
            self.assertEqual(self.machine.hires_block, self.blocks[1])

    def test_frames_armed_together_are_shown_in_turn(self):
        for _ in self._each_mode():
            pictures = _video(self.mode, 4)
            for picture in pictures:
                self.mode.push(self.api, picture)
            for picture in pictures:
                self._until_shown(picture)

    def test_a_host_that_overran_the_slots_is_followed_again_at_a_keyframe(self):
        """However many frames were passed over, nothing but whole frames in
        their order ever shows."""
        for overrun in (KAWARI_DELTA_MAX_LAG + 1, KAWARI_DELTA_MAX_LAG + 2):
            for _ in self._each_mode():
                pictures = _video(self.mode, 2 * hires.KEYFRAME_INTERVAL + 4)
                whole = {p["pixels"].tobytes(): n for n, p in enumerate(pictures)}
                for picture in pictures[:3]:
                    self.mode.push(self.api, picture)
                    self._until_shown(picture)
                for picture in pictures[3 : 3 + overrun]:
                    self.mode.push(self.api, picture)
                shown = [2]
                for n, picture in enumerate(pictures[3 + overrun :], start=4 + overrun):
                    self.mode.push(self.api, picture)
                    # Time enough for a keyframe that is mostly noise.
                    for _field in range(8 if n == len(pictures) else 4):
                        self._fields(1)
                        shown.append(whole[self._shown()])
                self.assertEqual(shown, sorted(shown))
                self.assertEqual(shown[-1], len(pictures) - 1)
                self.assertIn(hires.KEYFRAME_INTERVAL + 1, shown)

    def test_the_next_frame_comes_when_the_c64_can_take_it(self):
        """The host cannot read when a frame has flipped, so its count of
        fields is never short, and never more than one too many."""
        for _ in self._each_mode():
            still = _picture(self.mode, 3)["pixels"]
            scattered = still.copy()
            scattered[::30] ^= 0xFF
            for pixels in (still, _picture(self.mode, 4)["pixels"], scattered):
                self.clock.now += 60.0
                self.clock.step = 0.0
                self.mode.push(self.api, {"pixels": pixels})
                fields = self._fields_until_the_next_can_be_taken(pixels.tobytes())
                payload = self.machine.payloads[-1]
                runs = frame_delta.header(payload).runs
                pace = self.mode._pace(
                    self.machine.profile, len(payload), runs, self._unpack_s(payload)
                )
                self.assertGreaterEqual(pace.fields, fields)
                self.assertLessEqual(pace.fields, fields + 1)
                self.assertAlmostEqual(self.mode._link_free_at - self.clock.now, pace.interval_s)

    def _fields_until_the_next_can_be_taken(self, picture: bytes) -> int:
        """Fields from the IRQ that takes a frame to the one that flips to
        it, with the co-processor run for what each IRQ leaves of its field."""
        for n in range(40):
            self.machine.field()
            if self._shown() == picture:
                return n
            left = CYCLES_PER_FRAME_NTSC - self.machine.irq_cycles
            self.machine.unpack(kawari.COPROCESSOR_CLOCK_RATIO * left)
        raise AssertionError("the frame never showed")

    def _unpack_s(self, payload: bytes) -> float:
        data = b"".join(run for _offset, run in frame_delta.runs(payload))
        cycles = unpack_cycles(data[:-JOB_BYTES], self.mode.frame_bytes)
        return cycles / (kawari.COPROCESSOR_CLOCK_RATIO * cpu_clock("NTSC"))

    def test_after_a_lost_write_each_block_gets_a_keyframe(self):
        self._set_up(hires.Kawari160DisplayMode)
        pictures = _video(self.mode, 6)
        for n, picture in enumerate(pictures):
            self.machine.cut_off_after = 1.0 if n == 3 else None
            self.mode.push(self.api, picture)
            self._until_shown(picture)
        keyframes = [frame_delta.header(p).keyframe for p in self.machine.payloads]
        self.assertEqual(keyframes, [True, True, False, False, True, True])

    def _push_lost(self, picture: PackedComposeBuffers) -> None:
        def lose(*_args) -> None:
            self.machine.losses += 1

        with (
            mock.patch.object(self.machine, "reu_write", lose),
            mock.patch.object(self.machine, "write_memory", lose),
        ):
            self.mode.push(self.api, picture)

    def test_a_video_goes_on_after_a_frame_that_never_arrived(self):
        """The C64 passes over the frame after it, which is for the block on
        screen."""
        for _ in self._each_mode():
            pictures = _video(self.mode, 9)
            for picture in pictures[:3]:
                self.mode.push(self.api, picture)
                self._until_shown(picture)
            self._push_lost(pictures[3])
            self.mode.push(self.api, pictures[4])
            self._fields(8)
            for picture in pictures[5:]:
                self.mode.push(self.api, picture)
                self._until_shown(picture)

    def test_a_video_goes_on_after_a_payload_cut_off_on_its_way(self):
        for share, armed in itertools.product((0.1, 0.5, 0.97), (True, False)):
            for _ in self._each_mode():
                with self.subTest(share=share, armed=armed):
                    pictures = _video(self.mode, 9)
                    for picture in pictures[:3]:
                        self.mode.push(self.api, picture)
                        self._until_shown(picture)
                    _push_cut_off(self.machine, self.mode, pictures[3], share, armed=armed)
                    self._fields(3)
                    self.mode.push(self.api, pictures[4])
                    self._fields(8)
                    for picture in pictures[5:]:
                        self.mode.push(self.api, picture)
                        self._until_shown(picture)

    def test_a_still_that_never_arrived_is_shown(self):
        for _ in self._each_mode():
            first, still = _picture(self.mode, 1), _picture(self.mode, 2)
            self.mode.push(self.api, first)
            self._until_shown(first)
            self._push_lost(still)
            for _push in range(5):
                self.mode.push(self.api, still)
                self._fields(8)
            self.assertEqual(self._shown(), still["pixels"].tobytes())
            sent = len(self.machine.payloads)
            self.mode.push(self.api, still)
            self.assertEqual(len(self.machine.payloads), sent)

    def test_a_loss_that_shows_after_the_push_is_made_good(self):
        """The scene's own check of the link finds it before the next push."""
        for _ in self._each_mode():
            first, still = _picture(self.mode, 1), _picture(self.mode, 2)
            self.mode.push(self.api, first)
            self._until_shown(first)
            self.mode.push(self.api, first)
            _push_lost_unnoticed(self.machine, self.mode, still)
            self.machine.losses += 1
            self.mode.push(self.api, still)
            self.assertTrue(self.mode.push_again)
            while self.mode.push_again:
                self._fields(8)
                self.mode.push(self.api, still)
            self._fields(8)
            self.assertEqual(self._shown(), still["pixels"].tobytes())

    def test_a_held_picture_is_asked_for_until_it_shows(self):
        """A paused scene pushes only while `push_again` is set."""
        for _ in self._each_mode():
            first, held = _picture(self.mode, 1), _picture(self.mode, 2)
            self.mode.push(self.api, first)
            self._until_shown(first)
            self.assertFalse(self.mode.push_again)
            self.clock.step = 0.02
            self.clock.now += 60.0
            self._push_lost(held)
            pushes = 0
            while self.mode.push_again:
                pushes += 1
                self.assertLess(pushes, 100)
                self.mode.push(self.api, held)
                self._fields(1)
            self._fields(8)
            self.assertEqual(self._shown(), held["pixels"].tobytes())

    def test_nothing_moves_while_a_palette_is_written(self):
        for _ in self._each_mode():
            picture = _picture(self.mode, 11)
            self.mode.push(self.api, picture)
            self._until_applied()
            self.machine.unpack()
            self.machine.ram[_HOLD] = 1
            self._fields(3)
            self.assertEqual(self.machine.hires_block, self.blocks[0])
            self.machine.ram[_HOLD] = 0
            self._until_shown(picture)

    def test_painted_rows_reach_the_picture_on_screen(self):
        for _ in self._each_mode():
            rows = np.full(1600, 0x11, dtype=np.uint8)
            self.mode.paint_shown_rows(self.api, 10, rows)
            start = 10 * self.mode.frame_target_size[0] // 2
            self.assertEqual(self._shown()[start : start + len(rows)], rows.tobytes())

    def test_teardown_stops_the_program(self):
        for _ in self._each_mode():
            with mock.patch.object(modes_irq, "wait_out_reu_copy"):
                self.mode.teardown(self.api)
            self.assertEqual(
                self.machine.overlay[kawari.OVERLAY_COPROCESSOR_CONTROL],
                kawari.COPROCESSOR_IN_RESET,
            )
            self.assertEqual(self.machine.hires_mode, 0)

    def test_a_kawari_without_one_is_sent_runs(self):
        machine = _Ultimate()
        _set_up_ultimate(machine)
        self.assertEqual(machine.coprocessor_starts, [])
        self.assertEqual(machine.hires_block, BLOCKS[0])


class TransportTest(unittest.TestCase):
    """Which way frames cross: as runs through the REU, which the C64
    applies, or as parts the host stages and copies."""

    def _set_up_on(self, profile) -> _Machine:
        machine = _Machine()
        machine.profile = profile
        with mock.patch.object(modes_irq, "wait_out_reu_copy"):
            _set_up(machine)
        return machine

    def _installed_handler(self, profile) -> bytes:
        machine = self._set_up_on(profile)
        start = modes_irq.BANK_SWAP_IRQ_HANDLER_ADDR
        return bytes(machine.ram[start : start + len(modes_irq.KAWARI_HIRES_FLIP_IRQ_HANDLER)])

    def test_a_teensyrom_keeps_the_host_path_with_its_reu_on_or_off(self):
        for supports_reu in (False, True):
            profile = replace(
                TEENSYROM_PROFILE, supports_reu=supports_reu, reu_size_bytes=512 << 10
            )
            with self.subTest(supports_reu=supports_reu):
                self.assertFalse(hires.reu_transport(profile))
                self.assertEqual(
                    self._installed_handler(profile), modes_irq.KAWARI_HIRES_FLIP_IRQ_HANDLER
                )

    def test_a_teensyrom_can_be_sent_through_its_reu(self):
        self.addCleanup(setattr, hires, "REU_TRANSPORT_ON_TEENSYROM", False)
        hires.REU_TRANSPORT_ON_TEENSYROM = True
        on = replace(TEENSYROM_PROFILE, supports_reu=True, reu_size_bytes=512 << 10)
        self.assertTrue(hires.reu_transport(on))
        self.assertNotEqual(self._installed_handler(on), modes_irq.KAWARI_HIRES_FLIP_IRQ_HANDLER)
        for off in (
            replace(on, supports_reu=False),
            replace(on, reu_size_bytes=128 << 10),
            replace(on, reu_size_bytes=None),
        ):
            with self.subTest(profile=off):
                self.assertFalse(hires.reu_transport(off))

    def test_an_ultimate_is_sent_through_its_reu(self):
        self.assertTrue(hires.reu_transport(ULTIMATE_PROFILE))

    def test_with_no_nmi_audio_the_reu_is_read_in_its_longest_chunks(self):
        mode = hires.Kawari160DisplayMode
        for nmi_audio, chunk_bytes in ((True, 40), (False, modes_irq.REU_CHUNK_BYTES_MAX)):
            with self.subTest(nmi_audio=nmi_audio):
                machine = _Ultimate()
                _set_up_ultimate(machine, nmi_audio=nmi_audio)
                code = modes_irq.kawari_delta_code(
                    mode.blocks,
                    mode.block_bytes,
                    reu_base=_SLOTS_16M,
                    chunk_bytes=chunk_bytes,
                    verify=False,
                )
                walker = modes_irq.KAWARI_DELTA_WALKER_ADDR
                self.assertEqual(
                    bytes(machine.ram[walker : walker + len(code.walker)]), code.walker
                )

    def test_a_teensyrom_reu_path_reads_back_its_short_chunks(self):
        self.addCleanup(setattr, hires, "REU_TRANSPORT_ON_TEENSYROM", False)
        hires.REU_TRANSPORT_ON_TEENSYROM = True
        machine = self._set_up_on(
            replace(TEENSYROM_PROFILE, supports_reu=True, reu_size_bytes=512 << 10)
        )
        mode = hires.Kawari160DisplayMode
        code = modes_irq.kawari_delta_code(
            mode.blocks, mode.block_bytes, reu_base=0x010000, chunk_bytes=20, verify=True
        )
        walker = modes_irq.KAWARI_DELTA_WALKER_ADDR
        self.assertEqual(bytes(machine.ram[walker : walker + len(code.walker)]), code.walker)
        handler = bytes(machine.ram[BANK_SWAP_IRQ_HANDLER_ADDR:][: len(code.handler)])
        self.assertEqual(handler, code.handler)

    def test_the_slots_sit_inside_the_reu_the_c64_has(self):
        for size in (512 << 10, 1 << 20, 16 << 20):
            with self.subTest(size=size):
                base = kawari_reu_base(size)
                assert base is not None
                slots = {kawari_reu_slot(base, n) for n in range(KAWARI_REU_SLOTS)}
                self.assertEqual(len(slots), KAWARI_REU_SLOTS)
                self.assertLessEqual(max(slots) + KAWARI_REU_SLOT_STRIDE, size)
        self.assertIsNone(kawari_reu_base(128 << 10))


class PlacementTest(unittest.TestCase):
    """Every frame lands in, and is walked from, the REU the C64 has, on
    either family and at either end of the sizes that hold the slots."""

    def test_frames_show_through_every_slot(self):
        self.addCleanup(setattr, hires, "REU_TRANSPORT_ON_TEENSYROM", False)
        hires.REU_TRANSPORT_ON_TEENSYROM = True
        for size, bytes_ in (("512 KB", 512 << 10), ("16 MB", 16 << 20)):
            teensyrom = replace(TEENSYROM_PROFILE, supports_reu=True, reu_size_bytes=bytes_)
            for profile in (ULTIMATE_PROFILE, teensyrom):
                with self.subTest(size=size, family=profile.family):
                    machine = _Ultimate(reu_size=size, profile=profile)
                    mode = _set_up_ultimate(machine)
                    api = _api(machine)
                    _with_clock(self, _Clock())
                    for n in range(KAWARI_REU_SLOTS + 2):
                        picture = _picture(mode, 50 + n)
                        mode.push(api, picture)
                        for _ in range(12):
                            machine.field()
                            start = machine.hires_block * mode.block_bytes
                            shown = bytes(machine.vram[start : start + mode.frame_bytes])
                            if shown == picture["pixels"].tobytes():
                                break
                        else:
                            self.fail(f"frame {n} never showed")


class UltimateHoldTest(unittest.TestCase):
    """A palette write keeps the C64's copies off the Kawari's registers."""

    def setUp(self):
        self.machine = _Ultimate()
        self.mode = _set_up_ultimate(self.machine)
        found = self.machine.kawari
        assert found is not None
        self.found = found
        sleep = mock.patch.object(hires.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _write_palette(self) -> None:
        self.found.write_palette([0] * kawari.PALETTE_CHANNELS)

    def test_the_hold_lands_before_any_register_is_touched(self):
        order = []
        write = self.machine._write

        def spy(addr, value):
            if addr == _HOLD:
                order.append(("hold", value, self.machine.flushes))
            elif 0xD02F <= addr <= 0xD03F:
                order.append(("register", addr, self.machine.flushes))
            write(addr, value)

        self.machine._write = spy
        self._write_palette()
        (kind, value, held_at), released = order[0], order[-1]
        self.assertEqual((kind, value), ("hold", 1))
        self.assertEqual(released[:2], ("hold", 0))
        registers = order[1:-1]
        self.assertIn((kawari.VIDEO_MEM_1_VAL,), {(entry[1],) for entry in registers})
        self.assertGreater(registers[0][2], held_at)

    def test_the_settling_wait_starts_once_the_hold_has_landed(self):
        events = []
        write, flush = self.machine._write, self.machine.flush

        def spy_write(addr, value):
            if addr == _HOLD:
                events.append(f"hold {value}")
            write(addr, value)

        def spy_flush():
            events.append("flush")
            flush()

        self.machine._write = spy_write
        self.machine.flush = spy_flush
        with mock.patch.object(hires.time, "sleep", lambda _s: events.append("settle")):
            self._write_palette()
        self.assertEqual(events[:3], ["hold 1", "flush", "settle"])

    def test_a_release_the_link_lost_is_sent_again(self):
        with _first_release_lost(self.machine, _HOLD):
            self._write_palette()
        self.assertEqual(self.machine.losses, 1)
        self.assertEqual(self.machine.ram[_HOLD], 0)

    def test_nothing_moves_while_held(self):
        self.mode.push(_api(self.machine), _picture(self.mode, 11))
        self.machine.ram[_HOLD] = 1
        for _ in range(3):
            self.machine.field()
        self.assertEqual((self.machine.hires_block, self.machine.dram_copies), (BLOCKS[0], 0))
        self.machine.ram[_HOLD] = 0
        for _ in range(6):
            self.machine.field()
        self.assertEqual(self.machine.hires_block, BLOCKS[1])

    def test_a_frame_held_mid_walk_is_finished_after(self):
        picture = _picture(self.mode, 14)
        self.mode.push(_api(self.machine), picture)
        self.machine.field()
        self._write_palette()
        for _ in range(6):
            self.machine.field()
        start = BLOCKS[1] * self.mode.block_bytes
        self.assertEqual(
            bytes(self.machine.vram[start : start + FRAME_BYTES]), picture["pixels"].tobytes()
        )

    def test_a_pushed_palette_lands_without_a_read(self):
        writer = hp.KawariPaletteWriter(
            self.found, Path(tempfile.mkdtemp()) / "kawari-palette.json", playback_reads=None
        )
        table = np.arange(48, dtype=np.uint8).reshape(16, 3) * 5
        with mock.patch.object(self.machine, "read_memory", wraps=self.machine.read_memory) as read:
            self.assertTrue(writer.push(table))
        self.assertEqual(read.call_args_list, [])
        self.assertEqual(self.machine.palette_6bit(), hp._kawari_channels(table))

    def test_teardown_drops_the_hold(self):
        with mock.patch.object(modes_irq, "wait_out_reu_copy"):
            self.mode.teardown(_api(self.machine))
        self.machine.holds.clear()
        self._write_palette()
        self.assertEqual(self.machine.holds, [])


class SetupBarTest(unittest.TestCase):
    """The bar a video's setup draws into the picture on screen."""

    def _on_each_link_and_mode(self, check) -> None:
        for machine_class in (_Machine, _Ultimate):
            for mode_class, _parts in _MODES:
                with self.subTest(machine=machine_class.__name__, mode=mode_class.name):
                    machine = machine_class()
                    if isinstance(machine, _Ultimate):
                        mode = _set_up_ultimate(machine, mode_class)
                    else:
                        mode = _set_up(machine, mode_class)
                    bar = make_setup_bar(_api(machine), mode)
                    assert bar is not None
                    check(machine, mode, bar)

    def _shown(self, machine: _Machine, mode: hires.KawariHiresDisplayMode) -> np.ndarray:
        width, height = mode.frame_target_size
        start = machine.hires_block * mode.block_bytes
        packed_rows = np.frombuffer(
            bytes(machine.vram[start : start + mode.frame_bytes]), dtype=np.uint8
        )
        return np.stack([packed_rows >> 4, packed_rows & 0x0F], axis=1).reshape(height, width)

    def _expected(self, mode: hires.KawariHiresDisplayMode, cells: int) -> np.ndarray:
        width, height = mode.frame_target_size
        hires_dots = np.zeros((height, 320), dtype=np.uint8)
        for y in range(BAR_ROW * 8, BAR_ROW * 8 + 8):
            for x in range(cells * 8):
                hires_dots[y, x] = (x + y) % 4 == 0
        return hires_dots.reshape(height, width, -1).max(axis=2)

    def test_white_stripes_grow_across_the_row_on_a_black_picture(self):
        def check(machine, mode, bar):
            for fraction, cells in ((0.5, 20), (0.525, 21), (1.0, 40)):
                bar.show(fraction)
                np.testing.assert_array_equal(
                    self._shown(machine, mode), self._expected(mode, cells)
                )

        self._on_each_link_and_mode(check)

    def test_frames_after_the_bar_carry_none_of_it(self):
        def check(machine, mode, bar):
            bar.show(1.0)
            show_armed = machine.field if isinstance(machine, _Ultimate) else machine.flip
            with mock.patch.object(hires.time, "monotonic", _Clock()):
                for value in (2, 5, 6):
                    frame = np.full(mode.frame_bytes, value * 0x11, dtype=np.uint8)
                    mode.push(_api(machine), {"pixels": frame})
                    for _ in range(12):
                        show_armed()
                    self.assertEqual(set(self._shown(machine, mode).flat), {value})

        self._on_each_link_and_mode(check)

    def test_over_an_ultimate_the_bar_reads_nothing(self):
        machine = _Ultimate()
        bar = make_setup_bar(_api(machine), _set_up_ultimate(machine))
        assert bar is not None
        with mock.patch.object(machine, "read_memory") as read:
            bar.show(1.0)
        read.assert_not_called()

    def test_the_bar_keeps_the_registers_until_its_copy_can_be_done(self):
        def check(machine, mode, bar):
            events = []
            write = machine._write

            def spy_write(addr, value):
                if addr == kawari.VIDEO_MEM_1_VAL:
                    events.append(("copy", mode._kawari._lock.locked()))
                write(addr, value)

            def spy_sleep(seconds):
                self.assertAlmostEqual(seconds, hires.PART_COPY_S, places=2)
                events.append(("wait", mode._kawari._lock.locked()))

            with (
                mock.patch.object(machine, "_write", spy_write),
                mock.patch.object(machine, "flush", lambda: events.append(("flush", True))),
                mock.patch.object(hires.time, "monotonic", return_value=1.0),
                mock.patch.object(hires.time, "sleep", spy_sleep),
            ):
                bar.show(1.0)
            self.assertEqual(events, [("copy", True), ("flush", True), ("wait", True)])

        self._on_each_link_and_mode(check)

    def test_over_a_teensyrom_the_bar_waits_for_its_copy(self):
        machine = _Machine()
        bar = make_setup_bar(_api(machine), _set_up(machine))
        assert bar is not None
        machine.stall_dma = True
        with (
            mock.patch.object(hires, "DMA_WAIT_S", 0.01),
            self.assertLogs("c64cast.video.modes.kawari_hires", "WARNING"),
        ):
            bar.show(1.0)


class NmiAudioTest(unittest.TestCase):
    """A scene tells its mode whether an NMI plays its audio before the
    mode sets up."""

    def _nmi_audio_at_setup(self, audio: object) -> bool:
        mode = hires.Kawari160DisplayMode()
        seen = []
        mode.setup = lambda _api: seen.append(mode.nmi_audio)  # type: ignore[method-assign]
        api = mock.Mock()
        scene = scenes.Scene(api, cast(scenes.SceneAudio, audio), mode, "scene")
        scene.setup()
        return seen[0]

    def test_only_the_dac_streamer_plays_by_nmi(self):
        for audio, expected in (
            (mock.Mock(spec=AudioStreamer), True),
            (mock.Mock(spec=UltimateAudioSampler), False),
            (None, False),
        ):
            with self.subTest(audio=type(audio).__name__), quiet_logging():
                self.assertEqual(self._nmi_audio_at_setup(audio), expected)


class WantsReuTest(unittest.TestCase):
    def test_a_kawari_scene_wants_the_reu_except_where_asked_not_to(self):
        for display in ("kawari160", "kawari320"):
            cfg = Config(scenes=[SceneCfg(type="slideshow", display=display)])
            with self.subTest(display=display):
                _, reasons = hw_provision.wants_reu(cfg)
                self.assertTrue(any("kawari" in r for r in reasons))
                _, reasons = hw_provision.wants_reu(cfg, kawari_staging=False)
                self.assertFalse(any("kawari" in r for r in reasons))
