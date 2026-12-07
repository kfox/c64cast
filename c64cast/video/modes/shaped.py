"""The `[color]` settings shared by the modes that match whole pixels: shaping,
dither, and the nearest-color metric."""

from __future__ import annotations

import numpy as np

from c64cast.video.dither import DITHER_METHODS
from c64cast.video.palette import (
    COLOR_MATCH_MODES,
    DEFAULT_GRAY_PENALTY,
    PERCEPTUAL_DIST_SCALE,
    quantize_distances_for,
)

from .base import (
    ORDERED_DITHER_OFFSET_FNS,
    DisplayMode,
    palette_is_fitted,
    palette_mode_settings,
    penalty_for_shown_palette,
    resolve_color_shaping,
    saturation_for_palette,
    shape_for_quantize,
)

_PALETTE_MODE = "percell"


class ShapedPixelDisplayMode(DisplayMode):
    frame_target_size: tuple[int, int]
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

    def _dithered_distances(self, flat: np.ndarray, method: str) -> np.ndarray:
        """(pixels, 16) distances from the shaped pixels, offset by `method`
        where it is an ordered dither, with the gray penalty added."""
        offset_fn = ORDERED_DITHER_OFFSET_FNS.get(method)
        if offset_fn is not None:
            width, height = self.frame_target_size
            offset = offset_fn(height, width, self._dither_strength)
            flat = np.clip(flat + offset.reshape(-1, 1), 0, 255)
        distances = quantize_distances_for(flat, perceptual=self._perceptual)
        scale = PERCEPTUAL_DIST_SCALE if self._perceptual else 1.0
        distances += penalty_for_shown_palette(_PALETTE_MODE, self._gray_penalty) * scale
        return distances
