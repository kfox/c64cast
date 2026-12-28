"""video/kawari_unpack.py: packing a frame against the one on screen, and the
co-processor program that unpacks it, run on a 6502."""

from __future__ import annotations

import unittest
from unittest import mock

import numpy as np
from py65.devices.mpu6502 import MPU

from c64cast.video import kawari_unpack as ku
from c64cast.video.modes.kawari_hires import (
    Kawari160DisplayMode,
    Kawari320DisplayMode,
    KawariHiresDisplayMode,
)

_MODES: tuple[type[KawariHiresDisplayMode], ...] = (Kawari160DisplayMode, Kawari320DisplayMode)
_CYCLE_LIMIT = 3_000_000


class _Coprocessor:
    """The 6502 in a Kawari, unpacking frames laid out as a mode lays them."""

    def __init__(self, mode_class: type[KawariHiresDisplayMode], *, first_number: int = 0):
        width, height = mode_class.frame_target_size
        self.frame_bytes = width * height // 2
        self.layout = mode_class.unpack_layout
        self.targets = [block * mode_class.block_bytes for block in self.layout.blocks]
        self.unpacker = ku.Unpacker(self.frame_bytes, self.layout.jobs, self.layout.done)
        self.vram = bytearray(np.random.default_rng(6502).integers(0, 256, 0x10000, np.uint8))
        for job in self.layout.jobs:
            self.vram[job : job + ku.JOB_BYTES] = bytes(ku.JOB_BYTES)
        image = self.unpacker.image(first_number)
        self.vram[self.layout.done : self.layout.done + len(image)] = image
        self.number = first_number
        self.mpu = MPU(memory=self.vram, pc=self.unpacker.start)
        # py65 charges a DEC of an absolute address 3 cycles.
        self.mpu.cycletime = [*self.mpu.cycletime]
        self.mpu.cycletime[0xCE] = 6

    def give(self, payload: bytes, target: int) -> None:
        self.number = (self.number + 1) & 0xFF
        job = self.layout.jobs[target]
        start = job - len(payload)
        self.vram[start:job] = payload
        self.vram[job : job + 4] = start.to_bytes(2, "little") + bytes(
            [self.targets[target] >> 8, self.number]
        )

    def run(self, payload: bytes, target: int) -> bytes:
        """Unpack `payload` into block `target` and return what it holds."""
        self.give(payload, target)
        limit = self.mpu.processorCycles + _CYCLE_LIMIT
        while self.vram[self.layout.done] != self.number:
            self.mpu.step()
            if self.mpu.processorCycles > limit:
                raise AssertionError("the program never finished the frame")
        return self.picture(target)

    def picture(self, target: int) -> bytes:
        return bytes(self.vram[self.targets[target] :][: self.frame_bytes])


def _noise(size: int, seed: int) -> bytes:
    return np.random.default_rng(seed).integers(0, 256, size, np.uint8).tobytes()


def _scrolled(frame: bytes, by: int) -> bytes:
    return frame[by:] + frame[:by]


def _dotted(frame: bytes, step: int) -> bytes:
    out = bytearray(frame)
    out[::step] = bytes(b ^ 0xFF for b in out[::step])
    return bytes(out)


class RoundTripTest(unittest.TestCase):
    def _show(self, machine: _Coprocessor, frames: list[bytes]) -> list[int]:
        """Unpack `frames` one after another into alternating blocks, and
        return the payload sizes."""
        shown = target = None
        sizes = []
        for n, frame in enumerate(frames):
            payload = ku.pack(shown, frame, target, in_place=machine.layout.in_place)
            sizes.append(len(payload))
            self.assertEqual(machine.run(payload, n & 1), frame, f"frame {n}")
            if shown is not None:
                self.assertEqual(machine.picture(1 - (n & 1)), shown, "the frame on screen")
            shown, target = frame, shown
        return sizes

    def test_frames_of_every_kind_come_out_whole(self):
        for mode_class in _MODES:
            size = _Coprocessor(mode_class).frame_bytes
            noise = _noise(size, 1)
            half = noise[: size // 2] + bytes(size - size // 2)
            for name, frames in {
                "solid": [bytes(size), b"\x11" * size, bytes(size)],
                "noise": [noise, _noise(size, 2)],
                "scroll": [noise, _scrolled(noise, 80), _scrolled(noise, 160)],
                "sparse changes": [noise, _dotted(noise, 300), _dotted(noise, 299)],
                "dense changes": [half, _dotted(half, 9), _dotted(half, 7)],
                "back and forth": [noise, half, noise, half],
            }.items():
                with self.subTest(mode=mode_class.name, frames=name):
                    self._show(_Coprocessor(mode_class), frames)

    def test_a_frame_like_the_one_on_screen_is_small(self):
        for mode_class in _MODES:
            with self.subTest(mode=mode_class.name):
                machine = _Coprocessor(mode_class)
                noise = _noise(machine.frame_bytes, 1)
                sizes = self._show(machine, [noise, _dotted(noise, 1000), _dotted(noise, 999)])
                self.assertGreater(sizes[0], machine.frame_bytes)
                self.assertLess(max(sizes[1:]), machine.frame_bytes // 20)

    def test_a_payload_that_grows_to_the_end_is_not_overwritten_before_it_is_read(self):
        for mode_class in _MODES:
            with self.subTest(mode=mode_class.name):
                machine = _Coprocessor(mode_class)
                size = machine.frame_bytes
                old = _noise(size, 3)
                new = bytearray(_noise(size, 4))
                for at in range(270, size - 16, 274):
                    new[at : at + 4] = old[at : at + 4]
                sizes = self._show(machine, [old, bytes(new)])
                self.assertGreater(sizes[1], size + size // 300)

    def test_runs_of_every_length_near_a_length_byte(self):
        machine = _Coprocessor(Kawari160DisplayMode)
        old = _noise(machine.frame_bytes, 3)
        literals = _noise(machine.frame_bytes, 4)
        new = bytearray()
        for length in (*range(4, 24), 273, 274, 275, 528, 529, 530):
            for frame in (literals, old):
                start = 7 * length
                new += frame[start : start + length]
        new += old[len(new) :]
        self._show(machine, [old, bytes(new)])


class MemoryTest(unittest.TestCase):
    def test_only_the_target_and_its_own_code_are_written(self):
        for mode_class in _MODES:
            with self.subTest(mode=mode_class.name):
                machine = _Coprocessor(mode_class)
                payload = ku.pack(None, _noise(machine.frame_bytes, 1), None, in_place=True)
                machine.give(payload, 1)
                expected = bytearray(machine.vram)
                machine.number -= 1
                machine.run(payload, 1)
                program = slice(
                    machine.layout.done, machine.layout.done + len(machine.unpacker.image(0))
                )
                picture = slice(machine.targets[1], machine.targets[1] + machine.frame_bytes)
                for own in (program, picture):
                    expected[own] = machine.vram[own]
                self.assertEqual(machine.vram, expected)

    def test_the_320_program_ends_below_the_second_picture(self):
        layout = Kawari320DisplayMode.unpack_layout
        image = ku.Unpacker(32000, layout.jobs, layout.done).image(0)
        self.assertLessEqual(layout.done + len(image), 0x8000)

    def test_the_largest_payload_clears_the_160_pictures(self):
        layout = Kawari160DisplayMode.unpack_layout
        largest = len(ku.pack(None, _noise(16000, 1), None, in_place=False))
        self.assertGreaterEqual(layout.jobs[0] - largest, 0x8000)

    def test_a_program_stopped_by_garbage_stays_inside_its_frame(self):
        for mode_class in _MODES:
            for seed in range(4):
                with self.subTest(mode=mode_class.name, seed=seed):
                    machine = _Coprocessor(mode_class)
                    end = machine.targets[1] + -(-machine.frame_bytes // 0x100) * 0x100
                    beyond = bytes(machine.vram[end : machine.targets[1] + 0x3F80])
                    machine.run(_noise(200, seed), 1)
                    self.assertEqual(bytes(machine.vram[end : machine.targets[1] + 0x3F80]), beyond)


class JobTest(unittest.TestCase):
    def test_a_job_with_any_other_number_is_not_taken(self):
        machine = _Coprocessor(Kawari320DisplayMode, first_number=7)
        frame = bytes([5]) * machine.frame_bytes
        payload = ku.pack(None, frame, None, in_place=True)
        before = machine.picture(1)[:1000]
        for number in (6, 7, 9):
            machine.number = number - 1
            machine.give(payload, 1)
            for _ in range(5000):
                machine.mpu.step()
            with self.subTest(number=number):
                self.assertEqual(machine.vram[machine.layout.done], 7)
                self.assertEqual(machine.picture(1)[:1000], before)
        machine.number = 7
        self.assertEqual(machine.run(payload, 1), frame)

    def test_the_numbers_wrap(self):
        machine = _Coprocessor(Kawari160DisplayMode, first_number=254)
        for n in range(3):
            frame = bytes([n]) * machine.frame_bytes
            self.assertEqual(machine.run(ku.pack(None, frame, None, in_place=False), n & 1), frame)
        self.assertEqual(machine.vram[machine.layout.done], 1)

    def test_a_number_moved_on_while_it_waits_is_followed(self):
        machine = _Coprocessor(Kawari160DisplayMode)
        for _ in range(200):
            machine.mpu.step()
        machine.vram[machine.layout.done] = machine.number = 8
        frame = bytes([9]) * machine.frame_bytes
        self.assertEqual(machine.run(ku.pack(None, frame, None, in_place=False), 1), frame)


class CyclesTest(unittest.TestCase):
    def test_a_payloads_time_is_never_told_short_nor_long_by_a_tenth(self):
        for mode_class in _MODES:
            size = _Coprocessor(mode_class).frame_bytes
            noise = _noise(size, 1)
            for name, frames in {
                "solid": [bytes(size), b"\x11" * size, bytes(size)],
                "noise": [noise, _noise(size, 2), noise],
                "scroll": [noise, _scrolled(noise, 80), _scrolled(noise, 160)],
                "sparse changes": [noise, _dotted(noise, 300), _dotted(noise, 299)],
                "dense changes": [noise, _dotted(noise, 9), _dotted(noise, 7)],
            }.items():
                with self.subTest(mode=mode_class.name, frames=name):
                    machine = _Coprocessor(mode_class)
                    shown = target = None
                    for n, frame in enumerate(frames):
                        payload = ku.pack(shown, frame, target, in_place=machine.layout.in_place)
                        before = machine.mpu.processorCycles
                        machine.run(payload, n & 1)
                        took = machine.mpu.processorCycles - before
                        told = ku.unpack_cycles(payload, size)
                        self.assertGreaterEqual(told, took)
                        self.assertLess(told, took * 1.1 + 500)
                        shown, target = frame, shown


class PackTest(unittest.TestCase):
    def test_a_copy_from_between_the_frames_is_not_used(self):
        """A dictionary whose padding matches the frame makes LZ4 copy from
        memory whose contents nobody knows."""
        new = _noise(16000, 1)
        shown = _noise(16000, 2)
        pads = [
            np.frombuffer(new + bytes(768), np.uint8),
            np.frombuffer(_noise(16768, 3), np.uint8),
        ]
        rng = mock.Mock(integers=mock.Mock(side_effect=pads))
        with mock.patch.object(ku.np.random, "default_rng", return_value=rng):
            payload = ku.pack(shown, new, None, in_place=False)
        self.assertEqual(rng.integers.call_count, 2)
        machine = _Coprocessor(Kawari160DisplayMode)
        self.assertEqual(machine.run(payload, 0), new)

    def test_every_padding_failing_packs_without_the_frame_on_screen(self):
        new = _noise(16000, 1)
        pad = np.frombuffer(new + bytes(768), np.uint8)
        rng = mock.Mock(integers=mock.Mock(return_value=pad))
        with mock.patch.object(ku.np.random, "default_rng", return_value=rng):
            payload = ku.pack(_noise(16000, 2), new, None, in_place=False)
        self.assertEqual(payload, ku.pack(None, new, None, in_place=False))

    def test_what_the_target_holds_is_left_out_of_the_copies(self):
        shown = _noise(16000, 1)
        target = _dotted(shown, 2000)
        copied = ku.pack(shown, shown, None, in_place=False)
        kept = ku.pack(shown, shown, target, in_place=False)
        machine = _Coprocessor(Kawari160DisplayMode)
        self._put(machine, 0, shown)
        self._put(machine, 1, target)
        started = machine.mpu.processorCycles
        self.assertEqual(machine.run(kept, 1), shown)
        with_kept = machine.mpu.processorCycles - started
        self._put(machine, 1, target)
        started = machine.mpu.processorCycles
        self.assertEqual(machine.run(copied, 1), shown)
        self.assertLess(with_kept, (machine.mpu.processorCycles - started) / 10)

    @staticmethod
    def _put(machine: _Coprocessor, target: int, frame: bytes) -> None:
        start = machine.targets[target]
        machine.vram[start : start + len(frame)] = frame


if __name__ == "__main__":
    unittest.main()
