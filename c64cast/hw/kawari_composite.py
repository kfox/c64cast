"""From the 16 colors a Kawari's RGB table shows to the luma, phase and
amplitude its composite output draws them with.

The Kawari synthesizes its composite and S-Video output from three registers
per color, apart from the RGB table its digital output shows, and nothing in
the chip relates the two. What does is the pair it boots with: its RGB table
and its composite values describe the same 16 colors. `CompositeModel` fits a
model of the composite output to that pair (a luma curve through the 16
levels, one phase offset and one chroma gain) and inverts it one register at
a time, since composite video carries brightness, hue and saturation apart.

See docs/architecture/hardware-io.md#kawari_compositepy--the-same-colors-on-the-composite-output.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from .kawari import AMPLITUDE_MAX, LUMA_MAX, PALETTE_COLORS, PHASE_STEPS

# BT.601 luma weights and the U and V scales; any consistent YUV would do,
# since the model is fitted and inverted in the same one.
_KR, _KG, _KB = 0.299, 0.587, 0.114
_U_SCALE, _V_SCALE = 0.492, 0.877


def _yuv(rgb: np.ndarray) -> np.ndarray:
    r, g, b = (rgb[..., i] for i in range(3))
    y = _KR * r + _KG * g + _KB * b
    return np.stack([y, _U_SCALE * (b - y), _V_SCALE * (r - y)], axis=-1)


def _monotone(y: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Pool adjacent violators: the nondecreasing fit nearest `y`."""
    blocks: list[tuple[float, float, int]] = []
    for value, weight in zip(y, weights, strict=True):
        blocks.append((float(value), float(weight), 1))
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2, n2 = blocks.pop()
            v1, w1, n1 = blocks.pop()
            blocks.append(((v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2, n1 + n2))
    return np.concatenate([np.full(n, v) for v, _weight, n in blocks])


class CompositeModel:
    """The composite values that show a table of colors, fitted to the pair a
    Kawari booted with: `stock_rgb` (16 RGB triples, 8 bits a channel) and
    `stock_composite` (16 lumas, 16 phases, 16 amplitudes)."""

    def __init__(
        self, stock_rgb: Sequence[tuple[int, int, int]], stock_composite: Sequence[int]
    ) -> None:
        self._stock_rgb = np.asarray(stock_rgb, dtype=np.int64).reshape(PALETTE_COLORS, 3)
        values = np.asarray(stock_composite, dtype=np.int64).reshape(3, PALETTE_COLORS)
        self._stock = [
            (int(values[0, i]), int(values[1, i]), int(values[2, i])) for i in range(PALETTE_COLORS)
        ]
        luma, phase, amplitude = values
        yuv = _yuv(self._stock_rgb / 255)

        levels, inverse = np.unique(luma, return_inverse=True)
        counts = np.bincount(inverse)
        mean_y = np.bincount(inverse, weights=yuv[:, 0]) / counts
        # A level below the lowest the Kawari booted with risks the sync.
        self._lumas = np.arange(int(levels[0]), LUMA_MAX + 1)
        self._luma_y = np.interp(self._lumas, levels, _monotone(mean_y, counts.astype(float)))

        colored = amplitude > 0
        if colored.any():
            hue = np.arctan2(yuv[colored, 2], yuv[colored, 1])
            drawn = phase[colored] * 2 * np.pi / PHASE_STEPS
            self._phase_offset = float(np.angle(np.exp(1j * (drawn - hue)).mean()))
            amps = amplitude[colored].astype(float)
            chroma = np.hypot(yuv[colored, 1], yuv[colored, 2])
            self._gain = float((chroma * amps).sum() / (amps * amps).sum())
        else:
            self._phase_offset, self._gain = 0.0, 0.0

    def composite_for(self, table_rgb: np.ndarray) -> tuple[int, ...]:
        """The 16 lumas, 16 phases and 16 amplitudes that show `table_rgb`
        (16 RGB triples, 8 bits a channel). A color of the booted table keeps
        that color's own values, so pushing the booted table back restores
        them exactly."""
        table = np.asarray(table_rgb, dtype=np.int64).reshape(PALETTE_COLORS, 3)
        chosen: list[tuple[int, int, int]] = []
        for i, color in enumerate(table):
            same = np.flatnonzero((self._stock_rgb == color).all(axis=1))
            if same.size:
                chosen.append(self._stock[i if i in same else int(same[0])])
            else:
                chosen.append(self._solve(color / 255))
        return tuple(c[k] for k in range(3) for c in chosen)

    def _solve(self, rgb: np.ndarray) -> tuple[int, int, int]:
        y, u, v = (float(c) for c in _yuv(rgb))
        luma = int(self._lumas[np.argmin(np.abs(self._luma_y - y))])
        chroma = math.hypot(u, v)
        amplitude = min(AMPLITUDE_MAX, round(chroma / self._gain)) if self._gain > 0 else 0
        turn = (math.atan2(v, u) + self._phase_offset) / (2 * math.pi)
        return luma, round(turn * PHASE_STEPS) % PHASE_STEPS, amplitude
