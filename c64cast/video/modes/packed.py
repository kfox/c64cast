"""Modes whose picture is packed pixels: every pixel any of the 16 colors.

Everything here is about the picture, at whatever size the subclass's
`frame_target_size` says. How a frame reaches the display is the subclass's.
"""

from __future__ import annotations

from typing import NamedTuple, TypedDict

import cv2
import numpy as np

from c64cast.video.dither import error_diffuse
from c64cast.video.palette import C64_PALETTE_BGR, build_fade_lut, palette_generation

from .base import fade_nibbles
from .shaped import ShapedPixelDisplayMode


class PackedComposeBuffers(TypedDict):
    """``pixels`` is the picture row by row, two pixels a byte, the left one in
    the high nibble."""

    pixels: np.ndarray


class _Diffused(NamedTuple):
    shaped: np.ndarray
    settings: tuple[int, str, float]
    pixels: np.ndarray


def pack_pixels(indices: np.ndarray) -> np.ndarray:
    """Palette indices, row by row, as 4-bit pixels."""
    flat = indices.reshape(-1).astype(np.uint8)
    return (flat[0::2] << 4) | flat[1::2]


class PackedPixelDisplayMode(ShapedPixelDisplayMode):
    # The legacy screen at $0400/$D800 is hidden, so overlays that write it
    # are refused, and the frame rate is capped like the other bitmaps'.
    is_bitmapped = True
    supports_compose = True
    _diffused: _Diffused | None = None

    def compose(self, frame) -> PackedComposeBuffers:
        width, height = self.frame_target_size
        img = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        shaped = self.quantizer_input(img)
        if self._dither_method in ("floyd-steinberg", "atkinson"):
            return {"pixels": self._error_diffused(shaped)}
        distances = self._dithered_distances(shaped.reshape(-1, 3), self._dither_method)
        return {"pixels": pack_pixels(np.argmin(distances, axis=1))}

    def _error_diffused(self, shaped: np.ndarray) -> np.ndarray:
        """Kept for as long as the picture stands still: a slideshow composes
        its slide again every frame, and the scan takes 0.15 s or more."""
        settings = (palette_generation(), self._dither_method, self._dither_strength)
        last = self._diffused
        if last is None or last.settings != settings or not np.array_equal(last.shaped, shaped):
            indices = error_diffuse(
                shaped, C64_PALETTE_BGR, self._dither_method, self._dither_strength
            )
            last = self._diffused = _Diffused(shaped.copy(), settings, pack_pixels(indices))
        return last.pixels

    def apply_fade(self, buffers: PackedComposeBuffers) -> PackedComposeBuffers:
        return {"pixels": fade_nibbles(buffers["pixels"], build_fade_lut(self._fade_lut_alpha))}
