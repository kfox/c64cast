"""hw/spans.py: covering a buffer's changed bytes with short writes."""

from __future__ import annotations

import unittest

import numpy as np

from c64cast.hw.spans import changed_spans

_WINDOW = 8


def _spans(changed: list[int], size: int = 100) -> list[tuple[int, int]]:
    old = np.zeros(size, dtype=np.uint8)
    new = old.copy()
    new[changed] = 1
    return [(a - 0x6000, len(d)) for a, d in changed_spans(old, new, 0x6000, _WINDOW)]


class ChangedSpansTest(unittest.TestCase):
    def test_nothing_changed_sends_nothing(self):
        self.assertEqual(_spans([]), [])

    def test_a_span_starts_and_ends_on_a_changed_byte(self):
        self.assertEqual(_spans([3, 6]), [(3, 4)])

    def test_a_gap_wider_than_the_window_splits(self):
        self.assertEqual(_spans([0, 7, 8, 30]), [(0, 9), (30, 1)])
        self.assertEqual(_spans([0, 9]), [(0, 1), (9, 1)])

    def test_a_short_window_is_not_joined_to_the_next(self):
        # 0-6 is seven bytes; joined to 7-20's neighbors, the pieces would
        # straddle the gap and cost one more.
        self.assertEqual(_spans([0, 6, 8, 15]), [(0, 7), (8, 8)])

    def test_the_spans_turn_old_into_new_in_the_fewest_pieces(self):
        rng = np.random.default_rng(7)
        for density in (0.01, 0.1, 0.5, 1.0):
            with self.subTest(density=density):
                old = rng.integers(0, 256, 2000, dtype=np.uint8)
                new = np.where(rng.random(2000) < density, old ^ 1, old).astype(np.uint8)
                spans = changed_spans(old, new, 0, _WINDOW)
                out = old.copy()
                for address, data in spans:
                    out[address : address + len(data)] = np.frombuffer(data, dtype=np.uint8)
                np.testing.assert_array_equal(out, new)
                fewest, covered = 0, -1
                for i in np.flatnonzero(old != new):
                    if i > covered:
                        fewest, covered = fewest + 1, i + _WINDOW - 1
                self.assertEqual(sum(-(-len(d) // _WINDOW) for _, d in spans), fewest)


if __name__ == "__main__":
    unittest.main()
