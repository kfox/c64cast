"""Shared helpers for overlays that render short text strings in a screen
corner — clock, weather, callsign, countdown, network.

Each subclass implements ``compute_strings(t)``; the base handles corner
positioning, refresh throttling of the value source, and per-frame
composition into the scene's screen/color buffers. compute_strings() is
called at most every ``refresh_s`` seconds; the last result is composited
into the buffers every frame so the overlay survives the scene's
per-frame full-screen repaint.
"""

from __future__ import annotations

import logging
import math

import numpy as np

from c64cast.hw.c64 import SCREEN
from c64cast.scenes.text_surface import TextSurface
from c64cast.scenes.text_surface import corner_origin as _surface_corner_origin
from c64cast.video.palette import C64_COLORS, resolve_color

from . import SC_SPACE, Overlay, ascii_to_screen

log = logging.getLogger(__name__)

SCREEN_W = SCREEN.W_CHARS
SCREEN_H = SCREEN.H_CHARS

VALID_CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")


def corner_origin(corner: str, width: int, height: int = 1) -> tuple[int, int]:
    """Top-left (col, row) of a `width`×`height` cell block in a 40×25 char
    grid (used by the char-only `logo` overlay). Mode-aware corner placement
    for the text overlays goes through text_surface.corner_origin."""
    if corner not in VALID_CORNERS:
        raise ValueError(f"corner must be one of {VALID_CORNERS}, got {corner!r}")
    row = 0 if "top" in corner else SCREEN_H - height
    col = SCREEN_W - width if "right" in corner else 0
    return col, row


def resolve_background(bg_color: str) -> int | None:
    """The color index of ``bg_color``, or None for ``"none"``: show the scene
    through the spaces."""
    if str(bg_color).lower() == "none":
        return None
    return resolve_color(bg_color, default=C64_COLORS["black"])


def paint_block(
    surface: TextSurface, col: int, row: int, rows: list[np.ndarray], fg: int, bg: int | None
) -> None:
    """Paint rows of screen codes with their top-left cell at (col, row).

    With ``bg`` None the spaces are skipped, so the scene stays in those cells.
    A glyph cell on a bitmap mode still sits on black: its two colors are the
    text's own."""
    for i, codes in enumerate(rows):
        if bg is not None:
            surface.paint_run(row + i, col, codes, fg, bg)
            continue
        for x in np.flatnonzero(codes != SC_SPACE):
            surface.paint_run(row + i, col + int(x), codes[x : x + 1], fg, C64_COLORS["black"])


def paint_corner_string(
    surface: TextSurface, corner: str, lines: list[str], fg_color: str, bg_color: str
) -> None:
    """Paint multi-line text into a TextSurface at a corner.

    Works on any display mode: the surface translates the cell-grid run into
    char screen codes or folded bitmap glyphs, and reports its own cols/rows
    (40×25 char/hires, 20×25 mhires) so corner placement adapts."""
    if not lines:
        return
    width = max(len(s) for s in lines)
    col, row = _surface_corner_origin(corner, width, len(lines), surface.cols, surface.rows)
    rows = [np.frombuffer(ascii_to_screen(s.ljust(width)), dtype=np.uint8) for s in lines]
    fg = resolve_color(fg_color, default=C64_COLORS["white"])
    paint_block(surface, col, row, rows, fg, resolve_background(bg_color))


class CornerTextOverlay(Overlay):
    """Base for overlays that render a few lines of text in a screen corner.

    Subclasses override:
      compute_strings(t) → Optional[list[str]]  — return None to skip update.
    """

    REQUIRES_PETSCII = True
    SUPPORTS_BITMAP_TEXT = True  # corner text folds into hires/mhires too
    REQUIRES_AUDIO = False
    PAINTS_INTO_BUFFERS = True
    # Shared by clock/weather/callsign/countdown/network — the introspection
    # layer merges this with each subclass's own PARAM_HELP.
    PARAM_HELP = {
        "corner": "Screen corner to anchor the text (top-left/top-right/bottom-left/bottom-right).",
        "fg_color": "Text color (C64 color name).",
        "bg_color": "Cell background color, or 'none' to leave the scene showing through the spaces.",
        "refresh_s": "Seconds between value recomputes (the text is repainted every frame).",
    }

    def __init__(
        self,
        corner: str = "top-right",
        fg_color: str = "white",
        bg_color: str = "black",
        refresh_s: float = 1.0,
    ):
        if corner not in VALID_CORNERS:
            raise ValueError(f"corner must be one of {VALID_CORNERS}, got {corner!r}")
        self.corner = corner
        self.fg_color = fg_color
        self.bg_color = bg_color
        self.refresh_s = float(refresh_s)
        self._last_strings: list[str] = []
        self._next_compute_t = -math.inf

    def compute_strings(self, t: float) -> list[str] | None:
        raise NotImplementedError

    def _next_boundary_after(self, t: float) -> float:
        # Pinned to wall-clock multiples of refresh_s rather than t + refresh_s:
        # frame jitter would otherwise drift the sample point across a second
        # boundary now and then, and a clock or countdown would skip a second.
        if self.refresh_s <= 0:
            return t
        return (math.floor(t / self.refresh_s) + 1) * self.refresh_s

    def compose(self, buffers: dict, scene, t: float) -> None:
        # compute_strings is throttled, but the cached strings are painted
        # every frame: the scene rewrote these cells when it composed.
        if t >= self._next_compute_t:
            new_strings = self.compute_strings(t)
            if new_strings is not None:
                self._last_strings = new_strings
            self._next_compute_t = self._next_boundary_after(t)
        if not self._last_strings:
            return
        paint_corner_string(
            buffers["text"], self.corner, self._last_strings, self.fg_color, self.bg_color
        )
