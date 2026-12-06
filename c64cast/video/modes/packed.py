"""Modes whose picture is packed pixels: every pixel any of the 16 colors.

Everything here is about the picture, at whatever size the subclass's
`frame_target_size` says. How a frame reaches the display is the subclass's.
"""

from __future__ import annotations

from typing import NamedTuple, TypedDict

import cv2
import numpy as np

from c64cast.video.dither import DITHER_METHODS, error_diffuse
from c64cast.video.palette import (
    C64_PALETTE_BGR,
    COLOR_MATCH_MODES,
    DEFAULT_GRAY_PENALTY,
    PERCEPTUAL_DIST_SCALE,
    build_fade_lut,
    palette_generation,
    quantize_distances_for,
)

from .base import (
    ORDERED_DITHER_OFFSET_FNS,
    DisplayMode,
    fade_nibbles,
    palette_is_fitted,
    palette_mode_settings,
    penalty_for_shown_palette,
    resolve_color_shaping,
    saturation_for_palette,
    shape_for_quantize,
)

_PALETTE_MODE = "percell"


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


class PackedPixelDisplayMode(DisplayMode):
    frame_target_size: tuple[int, int]
    # The legacy screen at $0400/$D800 is hidden, so overlays that write it
    # are refused, and the frame rate is capped like the other bitmaps'.
    is_bitmapped = True
    supports_compose = True
    LIVE_PARAMS = {"dither_strength": (0.0, 2.0), "auto_fit_strength": (0.0, 1.0)}
    LIVE_CHOICES = {"dither_method": DITHER_METHODS, "color_match": COLOR_MATCH_MODES}

    def __init__(
        self,
        hue_corrections: list[dict] | None = None,
        hue_corrections_replace: bool = False,
        channel_boost: list[float] | None = None,
        dark_tone_taper: bool = True,
        dither_method: str = "none",
        dither_strength: float = 0.5,
        perceptual: bool = False,
        auto_fit_strength: float = 1.0,
        auto_fit_white_level: float | None = None,
        gray_penalty: float = DEFAULT_GRAY_PENALTY,
    ):
        self._auto_fit_strength = float(min(1.0, max(0.0, auto_fit_strength)))
        if auto_fit_white_level is not None:
            self._auto_fit_white_level = float(auto_fit_white_level)
        self._sat_factor, self._gray_penalty = palette_mode_settings(
            _PALETTE_MODE, float(gray_penalty)
        )
        self._shaping = resolve_color_shaping(
            channel_boost, hue_corrections, hue_corrections_replace
        )
        self._dark_tone_taper = bool(dark_tone_taper)
        self._perceptual = bool(perceptual)
        self._dither_method = dither_method
        self._dither_strength = dither_strength
        self._diffused: _Diffused | None = None

    @property
    def dither_strength(self) -> float:
        return self._dither_strength

    @dither_strength.setter
    def dither_strength(self, value: float) -> None:
        self._dither_strength = float(value)

    def set_dither_method(self, value: str) -> str:
        self._dither_method = value
        return f"dither_method={value}"

    def set_color_match(self, value: str) -> str:
        self._perceptual = value == "perceptual"
        return f"color_match={value}"

    def quantizer_input(self, img: np.ndarray, *, fitted: bool | None = None) -> np.ndarray:
        fitted = palette_is_fitted(fitted)
        boost, hue = self._shaping.for_palette(fitted)
        return shape_for_quantize(
            img,
            self._fit_for_apply(),
            saturation_for_palette(self._sat_factor, fitted),
            hue,
            boost,
            self._dark_tone_taper,
        )

    def compose(self, frame) -> PackedComposeBuffers:
        width, height = self.frame_target_size
        img = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        shaped = self.quantizer_input(img)
        if self._dither_method in ("floyd-steinberg", "atkinson"):
            return {"pixels": self._error_diffused(shaped)}
        flat = shaped.reshape(-1, 3)
        offset_fn = ORDERED_DITHER_OFFSET_FNS.get(self._dither_method)
        if offset_fn is not None:
            offset = offset_fn(height, width, self._dither_strength)
            flat = np.clip(flat + offset.reshape(-1, 1), 0, 255)
        distances = quantize_distances_for(flat, perceptual=self._perceptual)
        scale = PERCEPTUAL_DIST_SCALE if self._perceptual else 1.0
        distances += penalty_for_shown_palette(_PALETTE_MODE, self._gray_penalty) * scale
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
