"""video/frame_delta.py: a frame as the runs of bytes that changed."""

from __future__ import annotations

import unittest
from collections.abc import Buffer
from typing import Any

import numpy as np

from c64cast.video import frame_delta as fd

FRAME = 16000
MAX_RUNS = 32
MAX_RUN_BYTES = 2000


def _frames(seed: int, changes: int) -> tuple[bytes, bytes]:
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, FRAME, dtype=np.uint8)
    new = base.copy()
    at = rng.choice(FRAME, size=changes, replace=False)
    new[at] ^= rng.integers(1, 256, changes, dtype=np.uint8)
    return base.tobytes(), new.tobytes()


def _encode(base: Buffer | None, new: Buffer, **kwargs) -> bytes:
    options: dict[str, Any] = {
        "number": 7,
        "base_number": 5,
        "max_runs": MAX_RUNS,
        "max_run_bytes": MAX_RUN_BYTES,
    }
    options.update(kwargs)
    return fd.encode(base, new, **options)


def _merged(runs: list[tuple[int, bytes]], max_run_bytes: int) -> int:
    """How many runs there were before the long ones were split."""
    merged = 0
    end = None
    for offset, data in runs:
        if end != offset:
            merged += 1
        end = offset + len(data) if len(data) == max_run_bytes else None
    return merged


class RoundTripTest(unittest.TestCase):
    def test_a_delta_applied_to_its_base_is_the_new_frame(self):
        for seed in range(40):
            changes = int(np.random.default_rng(1000 + seed).integers(1, FRAME))
            base, new = _frames(seed, changes)
            with self.subTest(seed=seed, changes=changes):
                self.assertEqual(fd.apply(base, _encode(base, new)), new)

    def test_a_keyframe_needs_no_base(self):
        for seed in range(5):
            base, new = _frames(seed, 100)
            payload = _encode(None, new)
            with self.subTest(seed=seed):
                self.assertTrue(fd.header(payload).keyframe)
                self.assertEqual(fd.apply(bytes(FRAME), payload), new)
                self.assertEqual(fd.apply(base, payload), new)

    def test_the_empty_diff_has_no_runs(self):
        base, _ = _frames(3, 1)
        payload = _encode(base, base)
        self.assertEqual(len(payload), fd.HEADER_BYTES + fd.END_BYTES)
        self.assertEqual(fd.header(payload).runs, 0)
        self.assertEqual(fd.apply(base, payload), base)


class HeaderTest(unittest.TestCase):
    def test_the_header_carries_number_base_and_run_count(self):
        base, new = _frames(4, 50)
        payload = _encode(base, new, number=200, base_number=198)
        head = fd.header(payload)
        self.assertEqual((head.number, head.base, head.keyframe), (200, 198, False))
        self.assertEqual(head.runs, len(list(fd.runs(payload))))
        self.assertEqual(payload[fd.NUMBER], 200)
        self.assertEqual(payload[fd.BASE], 198)
        self.assertEqual(
            int.from_bytes(payload[fd.RUN_COUNT : fd.RUN_COUNT + 2], "little"), head.runs
        )

    def test_the_number_is_again_where_the_header_says_the_payload_ends(self):
        base, new = _frames(4, 50)
        for payload in (
            _encode(base, new, number=200),
            _encode(None, new, number=200),
            fd.place(new, 7, number=200, base_number=None, max_run_bytes=MAX_RUN_BYTES),
        ):
            end = int.from_bytes(payload[fd.END : fd.END + 2], "little")
            self.assertEqual((payload[end], end), (200, len(payload) - fd.END_BYTES))

    def test_each_run_is_its_offset_and_length_then_its_bytes(self):
        base = bytes(100)
        new = bytearray(base)
        new[10:13] = b"abc"
        payload = _encode(base, bytes(new))
        run = payload[fd.HEADER_BYTES : -fd.END_BYTES]
        self.assertEqual(int.from_bytes(run[fd.RUN_OFFSET : fd.RUN_OFFSET + 2], "little"), 10)
        self.assertEqual(int.from_bytes(run[fd.RUN_LENGTH : fd.RUN_LENGTH + 2], "little"), 3)
        self.assertEqual(run[fd.RUN_HEADER_BYTES :], b"abc")

    def test_a_keyframe_is_flagged_and_names_no_base(self):
        payload = _encode(None, bytes(range(256)) * 4, number=9)
        self.assertEqual(payload[fd.FLAGS] & fd.KEYFRAME, fd.KEYFRAME)
        self.assertEqual(payload[fd.BASE], 0)


class PlaceTest(unittest.TestCase):
    def test_data_is_written_where_it_was_placed(self):
        base, new = _frames(1, 10)
        data = new[: 2 * MAX_RUN_BYTES + 5]
        payload = fd.place(data, 3000, number=7, base_number=5, max_run_bytes=MAX_RUN_BYTES)
        self.assertEqual(fd.header(payload), fd.Header(7, 5, False, 3))
        expected = base[:3000] + data + base[3000 + len(data) :]
        self.assertEqual(fd.apply(base, payload), expected)

    def test_without_a_base_it_counts_as_a_keyframe(self):
        payload = fd.place(b"\x01", 0, number=7, base_number=None, max_run_bytes=MAX_RUN_BYTES)
        self.assertTrue(fd.header(payload).keyframe)


class RunShapeTest(unittest.TestCase):
    def test_no_run_is_longer_than_the_cap(self):
        for seed in range(10):
            base, new = _frames(seed, 9000)
            for payload in (_encode(base, new), _encode(None, new)):
                with self.subTest(seed=seed, keyframe=fd.header(payload).keyframe):
                    lengths = [len(data) for _, data in fd.runs(payload)]
                    self.assertLessEqual(max(lengths), MAX_RUN_BYTES)
                    self.assertNotIn(0, lengths)

    def test_runs_are_merged_across_the_smallest_gaps_down_to_the_cap(self):
        for seed in range(20):
            base, new = _frames(seed, 400)
            for max_runs in (1, 2, 5, 64):
                payload = _encode(base, new, max_runs=max_runs)
                runs = list(fd.runs(payload))
                with self.subTest(seed=seed, max_runs=max_runs):
                    self.assertLessEqual(_merged(runs, MAX_RUN_BYTES), max_runs)
                    self.assertEqual(fd.apply(base, payload), new)

    def test_the_gaps_left_between_runs_are_the_largest(self):
        base = bytes(1000)
        new = bytearray(base)
        for at in (100, 110, 400, 420, 900):
            new[at] = 1
        runs = list(fd.runs(_encode(base, bytes(new), max_runs=3)))
        self.assertEqual([(o, len(d)) for o, d in runs], [(100, 11), (400, 21), (900, 1)])

    def test_a_gap_no_longer_than_a_run_header_is_always_merged(self):
        base = bytes(100)
        new = bytearray(base)
        new[10] = new[10 + fd.RUN_HEADER_BYTES + 1] = 1
        new[50] = new[50 + fd.RUN_HEADER_BYTES + 2] = 1
        runs = list(fd.runs(_encode(base, bytes(new))))
        self.assertEqual(
            [(o, len(d)) for o, d in runs],
            [(10, fd.RUN_HEADER_BYTES + 2), (50, 1), (50 + fd.RUN_HEADER_BYTES + 2, 1)],
        )

    def test_a_long_run_is_split_at_the_cap(self):
        base = bytes(5000)
        new = bytes([1]) * 5000
        runs = list(fd.runs(_encode(base, new, max_run_bytes=2000)))
        self.assertEqual([(o, len(d)) for o, d in runs], [(0, 2000), (2000, 2000), (4000, 1000)])

    def test_a_delta_is_never_larger_than_a_keyframe(self):
        rng = np.random.default_rng(5)
        base = rng.integers(0, 256, FRAME, dtype=np.uint8).tobytes()
        new = (np.frombuffer(base, dtype=np.uint8) ^ 1).tobytes()
        payload = _encode(base, new, max_runs=4000)
        self.assertLessEqual(len(payload), fd.keyframe_bytes(FRAME, MAX_RUN_BYTES))
        self.assertTrue(fd.header(payload).keyframe)
        self.assertEqual(fd.apply(base, payload), new)

    def test_a_keyframes_size_is_what_keyframe_bytes_says(self):
        for size in (1, 1999, 2000, 2001, FRAME):
            with self.subTest(size=size):
                payload = _encode(None, bytes(size))
                self.assertEqual(len(payload), fd.keyframe_bytes(size, MAX_RUN_BYTES))


def _price(payload: bytes, cost) -> float:
    return cost(len(payload), fd.header(payload).runs)


class CostTest(unittest.TestCase):
    """A caller that prices a payload by its bytes and runs gets the merge
    that prices lowest."""

    def test_a_gap_is_merged_where_crossing_it_costs_less_than_a_run(self):
        run_cost = 20
        base = bytes(200)
        new = bytearray(base)
        cheaper = fd.RUN_HEADER_BYTES + run_cost - 1
        new[10] = new[10 + cheaper + 1] = 1
        new[100] = new[100 + cheaper + 2] = 1
        payload = _encode(base, bytes(new), cost=lambda size, runs: size + runs * run_cost)
        self.assertEqual(
            [(o, len(d)) for o, d in fd.runs(payload)],
            [(10, cheaper + 2), (100, 1), (100 + cheaper + 2, 1)],
        )

    def test_the_merge_is_the_cheapest_of_any_count_of_smallest_gaps(self):
        """Against a price that is the slower of two sides, one of them in
        whole steps, as a paced interval is."""

        def cost(size: int, runs: int) -> float:
            return max(size * 0.01, -(-(size + runs * 60) // 900) * 1.0)

        for seed in range(20):
            base, new = _frames(seed, 300)
            options = {"max_run_bytes": FRAME, "max_runs": 10_000}
            payload = _encode(base, new, cost=cost, **options)
            every_count = [
                _encode(base, new, **{**options, "max_runs": count}) for count in range(1, 301)
            ]
            with self.subTest(seed=seed):
                self.assertEqual(fd.apply(base, payload), new)
                self.assertEqual(_price(payload, cost), min(_price(p, cost) for p in every_count))

    def test_a_merge_is_priced_at_the_runs_it_splits_into(self):
        base = bytes(200)
        new = bytearray(base)
        new[0] = new[100] = 1
        payload = _encode(base, bytes(new), max_run_bytes=10, cost=lambda size, runs: runs)
        self.assertEqual([(o, len(d)) for o, d in fd.runs(payload)], [(0, 1), (100, 1)])

    def test_each_count_is_priced_as_the_payload_it_encodes(self):
        for seed in range(10):
            base, new = _frames(seed, 300)
            options = {"max_run_bytes": 100, "max_runs": 10_000}
            priced: list[tuple[int, int]] = []
            _encode(
                base, new, cost=lambda size, runs, p=priced: p.append((size, runs)) or 0, **options
            )
            encoded = [
                _encode(base, new, **{**options, "max_runs": count}) for count in range(1, 301)
            ]
            with self.subTest(seed=seed):
                self.assertEqual(set(priced), {(len(p), fd.header(p).runs) for p in encoded})

    def test_gaps_no_wider_than_a_header_leave_one_run_to_price(self):
        base = bytes(200)
        new = bytearray(base)
        new[10:60:2] = bytes([1]) * 25
        payload = _encode(base, bytes(new), cost=lambda size, runs: size)
        self.assertEqual([(o, len(d)) for o, d in fd.runs(payload)], [(10, 49)])

    def test_the_run_cap_holds_whatever_the_cost(self):
        for seed in range(10):
            base, new = _frames(seed, 400)
            payload = _encode(base, new, max_runs=5, cost=lambda size, runs: size)
            with self.subTest(seed=seed):
                self.assertLessEqual(_merged(list(fd.runs(payload)), MAX_RUN_BYTES), 5)
                self.assertEqual(fd.apply(base, payload), new)


class ContractTest(unittest.TestCase):
    def test_a_numpy_frame_encodes_as_its_bytes(self):
        base, new = _frames(6, 30)
        as_arrays = _encode(np.frombuffer(base, np.uint8), np.frombuffer(new, np.uint8))
        self.assertEqual(as_arrays, _encode(base, new))


if __name__ == "__main__":
    unittest.main()
