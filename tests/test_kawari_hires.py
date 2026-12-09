"""video/modes/kawari_hires.py: sixteen-color pictures on a VIC-II Kawari,
staged in C64 RAM and copied into its video memory."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import numpy as np
from test_kawari import FakeKawari

from c64cast.app import scene_factory
from c64cast.app.config import Config, SceneCfg
from c64cast.hw import hardware_palette as hp
from c64cast.hw import hw_provision, kawari
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import KERNAL, REU
from c64cast.video import modes_irq
from c64cast.video.modes import kawari_hires as hires
from c64cast.video.modes import packed
from c64cast.video.modes.packed import PackedComposeBuffers, pack_pixels
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    FRAME_TRACKER_ADDR,
    KAWARI_HIRES_TRACKER_OFF_READY,
    KAWARI_PALETTE_CUE,
    KAWARI_REU_BASE,
    KAWARI_REU_SLOT_STRIDE,
    KAWARI_REU_SLOTS,
    KAWARI_SEQ_OFF_ARMED,
    KAWARI_SEQ_OFF_HOLD,
    PALETTE_CUE_ADDR,
)

_READY = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY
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

    def write_loss_mark(self) -> int:
        return self.losses

    def writes_lost_since(self, mark: int) -> bool:
        return self.losses != mark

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
) -> hires.KawariHiresDisplayMode:
    found = kawari.probe(machine)
    assert found is not None
    machine.kawari = found
    mode = mode_class()
    mode.setup(_api(machine))
    return mode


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


_HOLD = FRAME_TRACKER_ADDR + KAWARI_SEQ_OFF_HOLD
_ARMED = FRAME_TRACKER_ADDR + KAWARI_SEQ_OFF_ARMED
_VBLANK = 251


class _Ultimate(_Machine):
    """A C64 with a Kawari behind an Ultimate II+, whose REU the host writes
    and whose raster IRQ `field` runs on a 6502. `holds` lists each value
    stored to the hold byte with the count of flushes made before it."""

    def __init__(self, **kwargs):
        super().__init__(family="ultimate", **kwargs)
        self.profile = SimpleNamespace(family="ultimate", supports_reu=True)
        self.reu = bytearray(KAWARI_REU_SLOTS * KAWARI_REU_SLOT_STRIDE)
        self.reu_writes = 0
        self.flushes = 0
        self.holds: list[tuple[int, int]] = []
        self.dram_copies = 0

    def reu_write(self, reu_offset: int, data: bytes) -> None:
        start = reu_offset - KAWARI_REU_BASE
        assert start >= 0 and start + len(data) <= len(self.reu)
        self.reu[start : start + len(data)] = data
        self.reu_writes += 1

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
        from py65.devices.mpu6502 import MPU
        from py65.memory import ObservableMemory

        ram = self.ram
        ram[kawari.DMA_COUNT : kawari.DMA_COUNT + 2] = self.dma_count.to_bytes(2, "little")
        mem = ObservableMemory(subject=ram)
        mem.subscribe_to_read([0xD012], lambda _a: line)
        mem.subscribe_to_read([0xD019], lambda _a: 0x01)
        mem.subscribe_to_write(range(0xD02F, 0xD040), self._register)
        mem.subscribe_to_write([REU.COMMAND], self._reu_command)
        mpu = MPU(memory=mem)
        mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        for _ in range(100_000):
            if mpu.pc == KERNAL.IRQ_HANDLER:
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
        start = reu - KAWARI_REU_BASE
        ram[c64 : c64 + length] = self.reu[start : start + length]
        c64, reu = c64 + length, reu + length
        ram[REU.C64_ADDR_LO], ram[REU.C64_ADDR_HI] = c64 & 0xFF, c64 >> 8
        ram[REU.REU_ADDR_LO : REU.REU_ADDR_HI + 1] = reu.to_bytes(3, "little")


def _set_up_ultimate(
    machine: _Ultimate,
    mode_class: type[hires.KawariHiresDisplayMode] = hires.Kawari160DisplayMode,
) -> hires.KawariHiresDisplayMode:
    with (
        mock.patch.object(hw_provision, "reu_is_enabled", return_value=True),
        mock.patch.object(modes_irq, "wait_out_reu_copy"),
    ):
        return _set_up(machine, mode_class)


def _picture(mode: hires.KawariHiresDisplayMode, seed: int) -> PackedComposeBuffers:
    rng = np.random.default_rng(seed)
    return {"pixels": rng.integers(0, 256, mode.frame_bytes, dtype=np.uint8)}


_MODES: tuple[tuple[type[hires.KawariHiresDisplayMode], int], ...] = (
    (hires.Kawari160DisplayMode, 2),
    (hires.Kawari320DisplayMode, 4),
)


class UltimateSetupTest(unittest.TestCase):
    def test_needs_the_reu_enabled(self):
        for answer in (False, None):
            with (
                self.subTest(answer=answer),
                mock.patch.object(hw_provision, "reu_is_enabled", return_value=answer),
                self.assertRaisesRegex(RuntimeError, "REU"),
            ):
                _set_up(_Ultimate())

    def test_takes_no_palette_cues(self):
        self.assertFalse(_set_up_ultimate(_Ultimate()).cues_palette_changes)

    def test_a_field_with_nothing_armed_changes_nothing(self):
        machine = _Ultimate()
        _set_up_ultimate(machine)
        machine.field()
        self.assertEqual((machine.hires_block, machine.dram_copies), (BLOCKS[0], 0))


class UltimatePushTest(unittest.TestCase):
    """The frame crosses the link once, into the REU, and the C64 does the
    rest a field at a time."""

    def _set_up(
        self, mode_class: type[hires.KawariHiresDisplayMode] = hires.Kawari160DisplayMode
    ) -> None:
        self.machine = _Ultimate()
        self.mode = _set_up_ultimate(self.machine, mode_class)
        self.api = _api(self.machine)
        self.blocks = mode_class.blocks

    def _shown(self) -> bytes:
        start = self.machine.hires_block * self.mode.block_bytes
        return bytes(self.machine.vram[start : start + self.mode.frame_bytes])

    def _fields(self, count: int) -> None:
        for _ in range(count):
            self.machine.field()

    def test_a_frame_flips_once_its_last_part_is_copied(self):
        for mode_class, parts in _MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                picture = _picture(self.mode, 1)
                self.mode.push(self.api, picture)
                self._fields(parts)
                self.assertEqual(self.machine.hires_block, self.blocks[0])
                self._fields(1)
                self.assertEqual(self.machine.hires_block, self.blocks[1])
                self.assertEqual(self._shown(), picture["pixels"].tobytes())

    def test_frames_alternate_blocks_through_every_slot(self):
        for mode_class, parts in _MODES:
            with self.subTest(mode=mode_class.name):
                self._set_up(mode_class)
                for n in range(KAWARI_REU_SLOTS + 2):
                    picture = _picture(self.mode, 10 + n)
                    self.mode.push(self.api, picture)
                    self._fields(parts + 1)
                    self.assertEqual(self.machine.hires_block, self.blocks[(n + 1) % 2])
                    self.assertEqual(self._shown(), picture["pixels"].tobytes())

    def test_a_frame_armed_mid_copy_is_shown_next(self):
        self._set_up()
        first, second = _picture(self.mode, 3), _picture(self.mode, 4)
        self.mode.push(self.api, first)
        self._fields(1)
        self.mode.push(self.api, second)
        self._fields(2)
        self.assertEqual(self._shown(), first["pixels"].tobytes())
        self._fields(2)
        self.assertEqual(self._shown(), second["pixels"].tobytes())

    def test_frames_the_host_outran_are_skipped(self):
        self._set_up()
        pictures = [_picture(self.mode, 20 + n) for n in range(3)]
        for picture in pictures:
            self.mode.push(self.api, picture)
        self._fields(3)
        self.assertEqual(self._shown(), pictures[-1]["pixels"].tobytes())
        self._fields(4)
        self.assertEqual(self.machine.hires_block, self.blocks[1])

    def test_the_c64_never_writes_the_armed_number(self):
        self._set_up()
        self.mode.push(self.api, _picture(self.mode, 5))
        armed = self.machine.ram[_ARMED]
        self._fields(3)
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
        self._fields(3)
        self.assertEqual(self._shown(), picture["pixels"].tobytes())

    def test_a_frame_after_one_that_may_have_landed_is_sent_again(self):
        self._set_up()
        first, second = _picture(self.mode, 12), _picture(self.mode, 13)
        self.mode.push(self.api, first)
        self._fields(3)
        with mock.patch.object(self.machine, "writes_lost_since", return_value=True):
            self.mode.push(self.api, second)
        self._fields(3)
        self.mode.push(self.api, first)
        self._fields(3)
        self.assertEqual(self._shown(), first["pixels"].tobytes())

    def test_teardown_waits_out_a_copy_the_irq_may_be_making(self):
        self._set_up()
        with mock.patch.object(modes_irq, "wait_out_reu_copy") as drain:
            self.mode.teardown(self.api)
        drain.assert_called_once_with()

    def test_nothing_moves_while_a_copy_runs(self):
        self._set_up()
        self.mode.push(self.api, _picture(self.mode, 8))
        self._fields(1)
        self.machine.dma_count = 100
        self._fields(4)
        self.assertEqual((self.machine.hires_block, self.machine.dram_copies), (self.blocks[0], 1))
        self.machine.dma_count = 0
        self._fields(2)
        self.assertEqual(self.machine.hires_block, self.blocks[1])

    def test_the_flip_waits_for_the_commit_window(self):
        self._set_up()
        self.mode.push(self.api, _picture(self.mode, 9))
        self._fields(2)
        self.machine.field(line=100)
        self.assertEqual(self.machine.hires_block, self.blocks[0])
        self._fields(1)
        self.assertEqual(self.machine.hires_block, self.blocks[1])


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

    def test_nothing_moves_while_held(self):
        self.mode.push(_api(self.machine), _picture(self.mode, 11))
        self.machine.ram[_HOLD] = 1
        for _ in range(3):
            self.machine.field()
        self.assertEqual((self.machine.hires_block, self.machine.dram_copies), (BLOCKS[0], 0))
        self.machine.ram[_HOLD] = 0
        for _ in range(3):
            self.machine.field()
        self.assertEqual(self.machine.hires_block, BLOCKS[1])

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


class WantsReuTest(unittest.TestCase):
    def test_a_kawari_scene_wants_the_reu_except_where_asked_not_to(self):
        for display in ("kawari160", "kawari320"):
            cfg = Config(scenes=[SceneCfg(type="slideshow", display=display)])
            with self.subTest(display=display):
                _, reasons = hw_provision.wants_reu(cfg)
                self.assertTrue(any("kawari" in r for r in reasons))
                _, reasons = hw_provision.wants_reu(cfg, kawari_staging=False)
                self.assertFalse(any("kawari" in r for r in reasons))
