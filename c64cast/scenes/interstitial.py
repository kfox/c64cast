"""Interstitial scene: a centered "UP NEXT" splash between scenes.

Renders two centered text lines ("UP NEXT:" then the upcoming scene
name, separated by a blank row) on top of an animated parallax
background (see backgrounds.py).
"""

from __future__ import annotations

import logging
import random
import time

import numpy as np

from c64cast.app.config import InterstitialCfg
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import CIA2, VIC, RegionID
from c64cast.hw.irq_unhook import release_leaked_raster_irq
from c64cast.video.modes import clear_char_screen
from c64cast.video.modes_irq import wait_out_reu_copy
from c64cast.video.palette import C64_COLORS, resolve_color

from .backgrounds import build as build_background
from .overlays import ascii_to_screen
from .scenes import Scene

log = logging.getLogger(__name__)

RAINBOW_COLORS = [
    C64_COLORS["yellow"],
    C64_COLORS["light red"],
    C64_COLORS["light green"],
    C64_COLORS["light blue"],
    C64_COLORS["cyan"],
    C64_COLORS["purple"],
    C64_COLORS["white"],
    C64_COLORS["orange"],
]

# The palette entries that read on a black background: no dark gray, brown or
# dark blue. Used when text_color is "random".
LEGIBLE_COLORS = [
    C64_COLORS["white"],
    C64_COLORS["yellow"],
    C64_COLORS["cyan"],
    C64_COLORS["light green"],
    C64_COLORS["light blue"],
    C64_COLORS["orange"],
    C64_COLORS["light red"],
    C64_COLORS["purple"],
    C64_COLORS["light gray"],
]

MAX_WIDTH = 40
MAX_HEIGHT = 25

LABEL = "UP NEXT:"


def _resolve_line_colors(text_color: str, n_lines: int) -> list[int]:
    """Pick a C64 color index for each text line."""
    if text_color == "rainbow":
        return [RAINBOW_COLORS[i % len(RAINBOW_COLORS)] for i in range(n_lines)]
    if text_color == "random":
        c = random.choice(LEGIBLE_COLORS)
        return [c] * n_lines
    try:
        idx = resolve_color(text_color)
    except ValueError:
        log.warning("unknown text_color %r — using white", text_color)
        return [C64_COLORS["white"]] * n_lines
    return [idx] * n_lines


class InterstitialScene(Scene):
    """Centered two-line "UP NEXT: <scene>" splash."""

    def __init__(self, api: C64Backend, next_scene_name: str, cfg: InterstitialCfg | None = None):
        super().__init__(api, None, None, "Interstitial")  # type: ignore[arg-type]
        self.cfg = cfg or InterstitialCfg()
        self.next_scene_name = next_scene_name
        self.duration_s = self.cfg.duration_s
        self.start_time = 0.0
        # Set in setup().
        self.lines: list[str] = []
        self.line_rows: list[int] = []
        self.line_cols: list[int] = []
        self.line_colors: list[int] = []
        self.bg = None

    def setup(self):
        self.is_done = False
        log.info(
            "interstitial: UP NEXT %r (bg=%s color=%s, %.1fs)",
            self.next_scene_name,
            self.cfg.background,
            self.cfg.text_color,
            self.duration_s,
        )
        # A mode switch, so the dirty cache would otherwise suppress a needed
        # frame-0 write that happens to match the last scene.
        self.api.invalidate_cache()
        # Defeat a leaked bitmap-scene raster IRQ and re-arm the keyboard
        # (release_leaked_raster_irq). The drain waits out a REU copy the leaked
        # handler may have in flight: it writes bank 0's $0400 and, on mhires,
        # $D800 — the card's own screen and colors, which the dirty cache would
        # then never repaint. See
        # docs/architecture/scenes.md#interstitialpy--backgroundspy.
        # A backend with no REU can only have leaked a host-DMA page flip,
        # which copies nothing.
        release_leaked_raster_irq(
            self.api,
            log,
            "interstitial",
            drain=wait_out_reu_copy if self.api.profile.supports_reu else None,
        )
        self.api.write_regs("d020", 0x00, 0x00)
        # Not a space: a bitmap scene is still on screen, and there $20 is red
        # on black. Zero is black in a bitmap, and black on black as text.
        clear_char_screen(self.api, screen_code=0x00)
        self.api.write_memory("d018", f"{VIC.D018_CHAR_DEFAULT:02X}")
        self.api.write_memory("d016", "08")
        self.api.write_memory("d011", "1b")

        name = self.next_scene_name.upper()[:MAX_WIDTH]
        self.lines = [LABEL, name]
        # The block is 3 rows: label, blank, name.
        top = max(0, (MAX_HEIGHT - 3) // 2)
        self.line_rows = [top, top + 2]
        self.line_cols = [max(0, (MAX_WIDTH - len(text)) // 2) for text in self.lines]
        self.line_colors = _resolve_line_colors(self.cfg.text_color, len(self.lines))

        self.bg = build_background(self.cfg.background)
        # Timed from here, not from the top: the unhook's drain would otherwise
        # come out of the card's time on screen.
        self.start_time = time.time()

    def process_frame(self, current_time: float) -> bool:
        elapsed = current_time - self.start_time
        if elapsed >= self.duration_s:
            return False

        # A bank-swap handler already dispatched when setup() unhooked the
        # vector still does its `STA $DD00` after setup's one-shot bank-0 write,
        # so bank 0 is re-asserted every frame; that one late flip is corrected
        # on the next frame and, the vector being unhooked, cannot recur.
        self.api.write_memory(f"{CIA2.PORT_A:04X}", f"{CIA2.PORT_A_BANK_0:02X}")

        # The background fills the strips above and below the text block, and
        # is told which rows the text holds so it paints around them.
        text_top = self.line_rows[0]
        text_bot = self.line_rows[-1] + 1
        top_rows = range(0, text_top)
        bot_rows = range(text_bot, MAX_HEIGHT)

        assert self.bg is not None
        chars, colors = self.bg.render(elapsed, top_rows, bot_rows, bg_color=0)

        for text, row, col, color in zip(
            self.lines, self.line_rows, self.line_cols, self.line_colors, strict=True
        ):
            encoded = ascii_to_screen(text)
            base = row * MAX_WIDTH + col
            chars[base : base + len(encoded)] = np.frombuffer(encoded, dtype=np.uint8)
            colors[base : base + len(encoded)] = color

        # The dirty cache is keyed by region_id, not address, so these reuse the
        # display modes' SCREEN/COLOR ids; setup()'s invalidate_cache() is what
        # gives them a clean baseline across the mode switch.
        self.api.write_region(0x0400, chars.tobytes(), region_id=RegionID.SCREEN)
        self.api.write_region(0xD800, colors.tobytes(), region_id=RegionID.COLOR)
        return True

    def freeze(self) -> bool:
        return True

    def unfreeze(self, held_s: float) -> None:
        self.start_time += held_s

    def teardown(self):
        """Nothing to release: no audio, no source."""


def default_factory(api: C64Backend, cfg: InterstitialCfg | None = None):
    """Returns a callable that the Playlist uses to mint a fresh
    InterstitialScene with the next scene's name baked in."""
    cfg = cfg or InterstitialCfg()

    def make(next_scene_name: str) -> InterstitialScene:
        return InterstitialScene(api, next_scene_name, cfg)

    return make
