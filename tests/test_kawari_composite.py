"""hw/kawari_composite.py: the composite values that show a table of colors,
fitted to the pair a Kawari booted with."""

from __future__ import annotations

import unittest

import numpy as np

from c64cast.hw import kawari
from c64cast.hw.kawari_composite import CompositeModel

# A Kawari Large on firmware 1.19, chip model 6569R3: its RGB table (6 bits a
# channel) and its 16 lumas, 16 phases and 16 amplitudes.
_RGB_6BIT = [
    (0, 0, 0), (63, 63, 63), (43, 10, 10), (24, 54, 51),
    (44, 15, 45), (18, 49, 18), (13, 14, 49), (57, 59, 19),
    (45, 22, 7), (26, 14, 2), (58, 29, 27), (19, 19, 19),
    (33, 33, 33), (41, 62, 39), (28, 31, 57), (45, 45, 45),
]  # fmt: skip
_COMPOSITE = (
    [8, 63, 42, 55, 45, 51, 37, 59, 45, 37, 51, 42, 50, 59, 50, 55]
    + [0, 0, 80, 208, 32, 160, 241, 128, 96, 112, 80, 0, 0, 160, 241, 0]
    + [0, 0, 13, 10, 12, 11, 11, 15, 15, 11, 12, 0, 0, 13, 13, 0]
)
_RGB = np.asarray([[kawari.to_8bit(c) for c in color] for color in _RGB_6BIT])
_STOCK_RGB = [(int(r), int(g), int(b)) for r, g, b in _RGB]
_RED, _BLUE, _DARK_GRAY, _GRAY = 2, 6, 11, 12


def _split(values: tuple[int, ...], color: int) -> tuple[int, int, int]:
    return values[color], values[16 + color], values[32 + color]


class CompositeModelTest(unittest.TestCase):
    def setUp(self):
        self.model = CompositeModel(_STOCK_RGB, _COMPOSITE)

    def _with(self, color: int, rgb: tuple[int, ...]) -> tuple[int, int, int]:
        table = _RGB.copy()
        table[color] = rgb
        return _split(self.model.composite_for(table), color)

    def test_the_booted_table_gets_its_own_values_back_exactly(self):
        self.assertEqual(self.model.composite_for(_RGB), tuple(_COMPOSITE))

    def test_a_color_moved_to_another_slot_keeps_that_colors_values(self):
        table = _RGB.copy()
        table[0] = _RGB[_RED]
        self.assertEqual(
            _split(self.model.composite_for(table), 0), _split(tuple(_COMPOSITE), _RED)
        )

    def test_a_gray_gets_no_chroma_and_a_luma_between_its_neighbors(self):
        mid = (_RGB[_DARK_GRAY] + _RGB[_GRAY]) // 2
        luma, _phase, amplitude = self._with(9, tuple(int(c) for c in mid))
        self.assertEqual(amplitude, 0)
        self.assertGreaterEqual(luma, _COMPOSITE[_DARK_GRAY])
        self.assertLessEqual(luma, _COMPOSITE[_GRAY])

    def test_brighter_grays_never_get_a_lower_luma(self):
        lumas = [self._with(9, (v, v, v))[0] for v in range(0, 256, 8)]
        self.assertEqual(lumas, sorted(lumas))

    def test_brighter_grays_never_get_a_lower_luma_where_the_pair_disagrees(self):
        # A Kawari's saved settings can carry a table edited apart from its
        # lumas, so a brighter color can sit on a lower level.
        composite = list(_COMPOSITE)
        composite[_DARK_GRAY], composite[_GRAY] = composite[_GRAY], composite[_DARK_GRAY]
        model = CompositeModel(_STOCK_RGB, composite)
        lumas = []
        for v in range(0, 256, 4):
            table = _RGB.copy()
            table[9] = (v, v, v)
            lumas.append(model.composite_for(table)[9])
        self.assertEqual(lumas, sorted(lumas))

    def test_nothing_gets_a_luma_below_the_darkest_it_booted_with(self):
        table = np.zeros_like(_RGB)
        table[1:] = 1
        lumas = self.model.composite_for(table)[:16]
        self.assertGreaterEqual(min(lumas), min(_COMPOSITE[:16]))

    def test_a_kawari_set_to_grays_gives_every_color_no_chroma(self):
        composite = list(_COMPOSITE)
        composite[32:] = [0] * 16
        model = CompositeModel(_STOCK_RGB, composite)
        table = _RGB.copy()
        table[_RED] = (200, 40, 40)
        self.assertEqual(model.composite_for(table)[32:], (0,) * 16)

    def test_a_color_near_one_of_the_table_lands_near_its_values(self):
        for color in (_RED, _BLUE):
            with self.subTest(color=color):
                near = tuple(int(c) + 2 for c in _RGB[color])
                luma, phase, _amplitude = self._with(color, near)
                stock_luma, stock_phase, _ = _split(tuple(_COMPOSITE), color)
                self.assertLessEqual(abs(luma - stock_luma), 3)
                turn = (phase - stock_phase) % kawari.PHASE_STEPS
                self.assertLessEqual(min(turn, kawari.PHASE_STEPS - turn), 16)


if __name__ == "__main__":
    unittest.main()
