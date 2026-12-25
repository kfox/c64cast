"""The video-setup progress bar: a diagonal-striped strip that grows along
screen row ``BAR_ROW`` while ``VideoScene.setup()`` does its blocking work.

It paints via ``write_memory_file``, outside the ``write_region`` delta cache,
and never erases itself. ``bar_style_for`` supplies the per-mode fill;
``KawariProgressBar`` draws in a Kawari's video memory instead.

See docs/architecture/scenes.md#setup_progresspy--the-video-setup-progress-bar.
"""

from __future__ import annotations

import math
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final, Literal

import numpy as np

from c64cast._pollthread import PollThread
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import SCREEN, VIC_BANK_0
from c64cast.video.modes.base import DisplayMode
from c64cast.video.modes.bitmap import BitmapDisplayMode
from c64cast.video.modes.char import CharDisplayMode
from c64cast.video.modes.dmcm import BAR_CHAR, DMCMDisplayMode
from c64cast.video.modes.kawari_hires import KawariHiresDisplayMode
from c64cast.video.modes.mcm import MCMDisplayMode
from c64cast.video.modes.mhires import MultiHiresDisplayMode
from c64cast.video.modes.packed import pack_pixels

BAR_ROW: Final = 22
_CREEP_PERIOD_S: Final = 0.1

_WHITE: Final = 1
# Char-mode fill: "/" from the uppercase glyph set (HatchStyle's diagonal).
_SC_DIAGONAL: Final = 0x4E
# MCM fill: in the synthesized charset, screen code i encodes a 2×2 crumb
# pattern — $C3 = top-left + bottom-right quadrants from color RAM.
_MCM_DIAGONAL: Final = 0xC3
# Color-RAM byte for the MCM fill: bit 3 flips the cell to multicolor,
# low bits pick the crumb-11 color (white).
_MCM_COLOR: Final = 0x08 | _WHITE
# One hires bitmap cell of 45° stripes: bit set where (x + y) % 4 == 0.
_STRIPE_CELL: Final = bytes((0x88, 0x11, 0x22, 0x44) * 2)
# Bitmap screen-RAM nibbles: hires draws set bits in the high nibble's
# color; mhires stripes alternate the 01/10 bit-pair sources, so both
# nibbles carry white to light every stripe pixel the same.
_HIRES_NIBBLES: Final = _WHITE << 4
_MHIRES_NIBBLES: Final = (_WHITE << 4) | _WHITE


@dataclass(frozen=True)
class BarStyle:
    """How to fill one bar cell in a given display-mode family."""

    kind: Literal["char", "bitmap"]
    fill_code: int  # char: the screen code; bitmap: unused (stripes)
    color_byte: int  # char: color-RAM byte; bitmap: screen-nibble byte


def bar_style_for(mode: DisplayMode | None) -> BarStyle | None:
    """The bar style for ``mode``, or None when C64 RAM holds no screen of its.

    Subclass checks go most-specific first: MCM is a CharDisplayMode with
    its own charset semantics, mhires a BitmapDisplayMode with its own
    screen-nibble semantics, and dmcm a BitmapDisplayMode that shows text."""
    if isinstance(mode, MCMDisplayMode):
        return BarStyle(kind="char", fill_code=_MCM_DIAGONAL, color_byte=_MCM_COLOR)
    if isinstance(mode, DMCMDisplayMode):
        return BarStyle(kind="char", fill_code=BAR_CHAR, color_byte=_MCM_COLOR)
    if isinstance(mode, MultiHiresDisplayMode):
        return BarStyle(kind="bitmap", fill_code=0, color_byte=_MHIRES_NIBBLES)
    if isinstance(mode, BitmapDisplayMode):
        return BarStyle(kind="bitmap", fill_code=0, color_byte=_HIRES_NIBBLES)
    if isinstance(mode, CharDisplayMode):
        return BarStyle(kind="char", fill_code=_SC_DIAGONAL, color_byte=_WHITE)
    return None


class SetupProgressBar(ABC):
    """Paints the bar. ``show(fraction)`` quantizes to whole cells and only
    writes when it has new ones — repeated or shrinking fractions are
    no-ops, so callers can report freely."""

    def __init__(self, api: C64Backend, row: int = BAR_ROW):
        self.api = api
        self.row = row
        self._cells = 0

    def show(self, fraction: float) -> None:
        cells = round(max(0.0, min(1.0, fraction)) * SCREEN.W_CHARS)
        if cells <= self._cells:
            return
        self._extend(self._cells, cells)
        self._cells = cells

    @abstractmethod
    def _extend(self, start: int, end: int) -> None:
        """Fill the cells from ``start`` up to ``end``."""


class ScreenProgressBar(SetupProgressBar):
    """The bar in the C64 RAM the VIC-II draws its screen from."""

    def __init__(self, api: C64Backend, style: BarStyle, row: int = BAR_ROW):
        super().__init__(api, row)
        self.style = style

    def _extend(self, start: int, end: int) -> None:
        if self.style.kind == "char":
            self._extend_char(start, end)
        else:
            self._extend_bitmap(start, end)

    def _extend_char(self, start: int, end: int) -> None:
        base = self.row * SCREEN.W_CHARS + start
        n = end - start
        self.api.write_memory_file(f"{SCREEN.RAM + base:04X}", bytes([self.style.fill_code]) * n)
        self.api.write_memory_file(
            f"{SCREEN.COLOR_RAM + base:04X}", bytes([self.style.color_byte]) * n
        )

    def _extend_bitmap(self, start: int, end: int) -> None:
        bitmap = VIC_BANK_0.BITMAP + self.row * SCREEN.BITMAP_W + start * 8
        nibbles = VIC_BANK_0.SCREEN + self.row * SCREEN.W_CHARS + start
        n = end - start
        self.api.write_memory_file(f"{bitmap:04X}", _STRIPE_CELL * n)
        self.api.write_memory_file(f"{nibbles:04X}", bytes([self.style.color_byte]) * n)


class KawariProgressBar(SetupProgressBar):
    """The bar in the picture a Kawari's hires mode shows. White is palette
    entry 1 there too, whatever colors an earlier scene left: a fitted table
    keeps it (``palette.HARDWARE_PALETTE_PINNED``)."""

    def __init__(self, api: C64Backend, mode: KawariHiresDisplayMode, row: int = BAR_ROW):
        super().__init__(api, row)
        self.mode = mode

    def _extend(self, start: int, end: int) -> None:
        """The row's lines sit end to end in video memory, so the whole row
        goes in one copy, where the new cells alone would take eight."""
        width = self.mode.frame_target_size[0]
        stripes = _stripe_pixels(width // SCREEN.W_CHARS)
        row = np.zeros((8, width), dtype=np.uint8)
        row[:, : end * stripes.shape[1]] = np.tile(stripes, end) * _WHITE
        self.mode.paint_shown_rows(self.api, self.row * 8, pack_pixels(row))


def _stripe_pixels(cell_width: int) -> np.ndarray:
    """``_STRIPE_CELL`` at ``cell_width`` pixels a cell. A pixel wider than a
    hires one is lit if any it covers is, as in mhires."""
    bits = np.unpackbits(np.frombuffer(_STRIPE_CELL, dtype=np.uint8))
    return bits.reshape(8, cell_width, -1).any(axis=2)


class SegmentedProgress:
    """Folds per-step progress into one overall fraction for the bar.

    Setup steps differ wildly in cost and only some have real denominators
    (pre-scan samples, seconds of sound scanned, sampler prefill slices); the
    rest creep on an estimate (``creeping()``) or jump to done via
    ``complete()``. Each step gets a static weight; the overall fraction is
    the weight-averaged sum, per-segment monotonic so a noisy reporter can
    never walk the bar backward."""

    def __init__(self, segments: Sequence[tuple[str, float]], on_change: Callable[[float], None]):
        self._weights = dict(segments)
        self._fractions = dict.fromkeys(self._weights, 0.0)
        self._total = sum(self._weights.values()) or 1.0
        self._on_change = on_change
        # `creeping` reports from a thread of its own.
        self._lock = threading.Lock()

    @classmethod
    def off(cls) -> SegmentedProgress:
        """A null model: reporters are None, mutators no-op — call sites
        stay unconditional whether or not a bar is drawn."""
        return cls((), lambda _fraction: None)

    def reporter(self, name: str) -> Callable[[float], None] | None:
        """A per-step ``on_progress(fraction)`` callback, or None when the
        step isn't part of this run (leaf functions skip a None hook)."""
        if name not in self._weights:
            return None

        def report(fraction: float) -> None:
            self._advance(name, fraction)

        return report

    def complete(self, name: str) -> None:
        if name in self._weights:
            self._advance(name, 1.0)

    @contextmanager
    def creeping(self, name: str, expected_s: float) -> Iterator[None]:
        """Advance a step that blocks with nothing to count while the body
        runs it: quickly at first, then ever slower, two thirds of the way at
        ``expected_s`` and never to its end."""
        if name not in self._weights:
            yield
            return
        started = time.monotonic()

        def creep() -> None:
            self._advance(name, 1.0 - math.exp((started - time.monotonic()) / expected_s))

        poll = PollThread(creep, period=_CREEP_PERIOD_S, run_first=False, name="setup-bar")
        poll.start()
        try:
            yield
        finally:
            poll.stop()

    def finish(self) -> None:
        """Force the bar to the right edge — setup is done regardless of
        which segments reported."""
        with self._lock:
            for name in self._fractions:
                self._fractions[name] = 1.0
            self._on_change(1.0)

    def _advance(self, name: str, fraction: float) -> None:
        with self._lock:
            clamped = max(self._fractions[name], min(1.0, fraction))
            self._fractions[name] = clamped
            overall = sum(w * self._fractions[n] for n, w in self._weights.items()) / self._total
            self._on_change(overall)


def make_setup_bar(api: C64Backend, mode: DisplayMode | None) -> SetupProgressBar | None:
    """The bar for ``mode``'s screen, or None when the mode can't host one."""
    if isinstance(mode, KawariHiresDisplayMode):
        return KawariProgressBar(api, mode)
    style = bar_style_for(mode)
    return None if style is None else ScreenProgressBar(api, style)
