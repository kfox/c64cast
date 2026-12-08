"""160x200 multicolor text mode whose 256 characters are redrawn every frame."""

from __future__ import annotations

import logging

import cv2
import numpy as np

from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import (
    CIA2,
    D018_HIRES_PAGE_A,
    SCREEN,
    VIC,
    VIC_BANK_0,
    VIC_BANK_2,
    RegionID,
)
from c64cast.video.modes_irq import (
    DD00_BANK_0,
    DMCM_CHARSET_FAMILY_LEN,
    DMCM_HOSTDMA_SWAP_IRQ_HANDLER,
    DMCM_HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    DMCM_HOSTDMA_TRACKER_LEN,
    MHIRES_FRAME_TRACKER_LEN,
    arm_frame,
    dmcm_bank_swap_irq_handler,
    push_mhires_via_reu,
)
from c64cast.video.palette import PERCEPTUAL_DIST_SCALE, build_fade_lut, palette_generation

from .base import DMCMComposeBuffers, sharpen_edges, smooth_still_pixels
from .bitmap import BitmapDisplayMode, engage_bitmap_mode
from .shaped import ShapedPixelDisplayMode

log = logging.getLogger(__name__)

N_CHARS = 256
CELL_W, CELL_H = 4, 8
CELL_PIXELS = CELL_W * CELL_H
# A multicolor cell's own color has three bits of color RAM; the fourth is what
# marks the cell multicolor.
N_CELL_COLORS = 8

# Black, dark gray and light gray: only where the first search starts.
_FIRST_SHARED = (0, 11, 15)
# How far the picture moves at a cut or a new slide, as the mean change of a
# 0..255 channel. Motion inside a shot measured 9 at most, and cuts 33 and up.
_CUT_LEVELS = 20.0
# The share of the error a different shared color has to save to be taken
# between cuts, since the change recolors the whole screen.
_SHARED_SWITCH_MARGIN = 0.05
_NEIGHBOR_CELLS = (3, 3)
_FIT_PASSES = 3
_FIT_PASSES_AFTER_CUT = 8
# How much cheaper, in squared distance summed over a cell, another character
# must be for the cell to leave its last one between cuts. Scaled by
# PERCEPTUAL_DIST_SCALE under the Lab metric.
_CHAR_SWITCH_MARGIN = 1500.0

_ONE_HOT = np.eye(4, dtype=np.float32)
_CELLS = np.arange(SCREEN.N_CELLS)


def split_cells(distances: np.ndarray) -> np.ndarray:
    """(pixels, 16) of the whole picture, row by row, as (cells, 32, 16)."""
    return (
        distances.reshape(SCREEN.H_CHARS, CELL_H, SCREEN.W_CHARS, CELL_W, 16)
        .transpose(0, 2, 1, 3, 4)
        .reshape(SCREEN.N_CELLS, CELL_PIXELS, 16)
    )


def _shared_color_sample(cells: np.ndarray) -> np.ndarray:
    """(pixels, 16) of every other cell at half height, grouped for
    `_shared_error`; every pixel would cost four times as much."""
    return cells[::2].reshape(-1, CELL_H // 2, 2, CELL_W, 16).mean(axis=2).reshape(-1, 16, 16)


def _shared_error(sample: np.ndarray, shared: np.ndarray) -> float:
    best_shared = sample[:, :, shared].min(axis=2)
    per_color = np.minimum(best_shared[:, :, None], sample[:, :, :N_CELL_COLORS]).sum(axis=1)
    return float(per_color.min(axis=1).sum())


def _best_swap(
    sample: np.ndarray, shared: np.ndarray, below: float
) -> tuple[np.ndarray, float] | None:
    """`shared` with the one color replaced that leaves the least error, if
    that is under `below`. Replaced in place, so characters already drawn keep
    their meaning in the other two."""
    best = None
    for slot in range(len(shared)):
        for color in set(range(16)) - set(shared.tolist()):
            trial = shared.copy()
            trial[slot] = color
            error = _shared_error(sample, trial)
            if error < below:
                best, below = (trial, error), error
    return best


class SharedColors:
    """The three colors every cell may use, carried from frame to frame."""

    def __init__(self) -> None:
        self.colors = np.array(_FIRST_SHARED)

    def update(self, cells: np.ndarray, *, cut: bool) -> None:
        """Take one clearly better swap or, on a cut, swap until none helps."""
        sample = _shared_color_sample(cells)
        error = _shared_error(sample, self.colors)
        if cut:
            while (swap := _best_swap(sample, self.colors, error)) is not None:
                self.colors, error = swap
        elif swap := _best_swap(sample, self.colors, (1.0 - _SHARED_SWITCH_MARGIN) * error):
            self.colors, _ = swap


def pick_cell_colors(cells: np.ndarray, shared: np.ndarray) -> np.ndarray:
    """Each cell's own color, one of the first eight. What a color costs the
    cells around counts too: left to itself, a cell of bright skin that is
    barely nearer white turns into a white block among skin-colored ones."""
    best_shared = cells[:, :, shared].min(axis=2)
    per_color = np.minimum(best_shared[:, :, None], cells[:, :, :N_CELL_COLORS]).sum(axis=1)
    grid = per_color.reshape(SCREEN.H_CHARS, SCREEN.W_CHARS, N_CELL_COLORS)
    return (grid + cv2.blur(grid, _NEIGHBOR_CELLS)).reshape(per_color.shape).argmin(axis=1)


def _assign_chars(
    costs: np.ndarray, codes: np.ndarray, held: np.ndarray | None, margin: float
) -> tuple[np.ndarray, np.ndarray]:
    """Each cell's character and what it costs: its `held` one unless the
    cheapest is cheaper by more than `margin`."""
    cost = costs @ _ONE_HOT[codes].reshape(N_CHARS, -1).T
    chars = cost.argmin(axis=1)
    if held is not None:
        keep = cost[_CELLS, held] <= cost[_CELLS, chars] + margin
        chars = np.where(keep, held, chars)
    return chars, cost[_CELLS, chars]


class CharsetFitter:
    """256 characters that stand in for the 1000 cells of each frame: k-means
    over 2-bit pixel codes, starting from the previous frame's characters."""

    def __init__(self) -> None:
        self.codes: np.ndarray | None = None
        self._chars: np.ndarray | None = None

    def fit(self, code_costs: np.ndarray, *, cut: bool, margin: float) -> np.ndarray:
        """Redraw the characters for `code_costs`, what each of the four codes
        costs at each pixel as (cells, 32, 4), and return each cell's."""
        ideal = code_costs.argmin(axis=2)
        costs = (code_costs - code_costs.min(axis=2, keepdims=True)).reshape(SCREEN.N_CELLS, -1)
        held = None if cut else self._chars
        codes = self.codes
        if codes is None:
            codes = ideal[np.linspace(0, SCREEN.N_CELLS - 1, N_CHARS).astype(int)]
        for _ in range(_FIT_PASSES_AFTER_CUT if cut else _FIT_PASSES):
            chars, errors = _assign_chars(costs, codes, held, margin)
            members = np.zeros((N_CHARS, SCREEN.N_CELLS), dtype=np.float32)
            members[chars, _CELLS] = 1.0
            used = members.any(axis=1)
            redrawn = (members @ costs).reshape(N_CHARS, CELL_PIXELS, 4).argmin(axis=2)
            codes = np.where(used[:, None], redrawn, codes)
            # A character no cell uses takes the shape of a badly drawn cell.
            idle = np.flatnonzero(~used)
            worst = np.argsort(-errors, kind="stable")[: len(idle)]
            worst = worst[errors[worst] > 0.0]
            codes[idle[: len(worst)]] = ideal[worst]
        self.codes = codes
        self._chars, _ = _assign_chars(costs, codes, held, margin)
        return self._chars


def pack_charset(codes: np.ndarray) -> np.ndarray:
    """The characters' 2-bit codes as the VIC-II's 8 bytes each."""
    rows = codes.reshape(N_CHARS * CELL_H, CELL_W).astype(np.uint8)
    return (rows[:, 0] << 6) | (rows[:, 1] << 4) | (rows[:, 2] << 2) | rows[:, 3]


# What the setup progress bar fills its cells with, drawn as multicolor
# stripes in the otherwise blank characters setup() leaves.
BAR_CHAR = 0xFF
_BAR_GLYPH = bytes((0xC0, 0x30, 0x0C, 0x03) * 2)

# The ordered dither's matrix spans two cells, so a flat area needs only two
# characters. Every other method gives each cell a pattern of its own, more of
# them than 256 characters can hold.
DMCM_DITHER = "ordered"


class DMCMDisplayMode(ShapedPixelDisplayMode, BitmapDisplayMode):
    """`mcm`'s multicolor text mode at 160x200: three colors shared by the
    screen plus one of the first eight per cell, drawn with a character set
    fitted to each frame.

    The characters sit where a bitmap would, so the bitmap modes' bank flips
    show them too, moving 4 KB a frame instead of 10."""

    name = "dmcm"
    frame_target_size = (SCREEN.W_CHARS * CELL_W, SCREEN.H_CHARS * CELL_H)
    is_bitmap_text_compatible = False
    _blend_table = None

    def __init__(
        self,
        use_reu_staged: bool = False,
        double_buffer: bool = False,
        audio_reu_pump_active: bool = False,
        input_smoothing: float = 0.0,
        sharpen: float = 0.0,
        **shaping,
    ):
        super().__init__(**shaping)
        self.use_reu_staged = use_reu_staged
        self.double_buffer = double_buffer
        self.audio_reu_pump_active = audio_reu_pump_active
        self._input_smoothing = float(input_smoothing)
        self._sharpen = float(sharpen)
        self._restart_fit()

    def _restart_fit(self) -> None:
        self._last_input: np.ndarray | None = None
        self._shared = SharedColors()
        self._charset = CharsetFitter()
        self._pal_generation = palette_generation()

    def setup(self, api: C64Backend) -> None:
        super().setup(api)
        self._restart_fit()
        flips = self.use_reu_staged or self.double_buffer
        if flips:
            self._quiesce_irqs_for_double_buffer(api)
        engage_bitmap_mode(
            api,
            d011="1b",
            d018=f"{D018_HIRES_PAGE_A:02X}",
            d016="18",
            border=0x00,
            bg0=0x00,
            clear=not flips,
        )
        if self.double_buffer:
            self._setup_hostdma_doublebuffer(
                api,
                DMCM_HOSTDMA_SWAP_IRQ_HANDLER,
                DMCM_HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
                DMCM_HOSTDMA_TRACKER_LEN,
            )
        if self.use_reu_staged:
            self._setup_reu_staging(api)
        bar_glyph_at = VIC_BANK_0.BITMAP + BAR_CHAR * CELL_H
        api.write_memory_file(f"{bar_glyph_at:04X}", _BAR_GLYPH)
        log.info(
            "dmcm: armed (%s)",
            "REU bank swap"
            if self.use_reu_staged
            else "host-DMA double buffer"
            if self.double_buffer
            else "single buffer",
        )

    def _setup_reu_staging(self, api: C64Backend) -> None:
        for bank in (VIC_BANK_0, VIC_BANK_2):
            api.write_memory_file(f"{bank.BITMAP:04X}", bytes(DMCM_CHARSET_FAMILY_LEN))
            api.write_memory_file(f"{bank.SCREEN:04X}", bytes(SCREEN.N_CELLS))
        api.write_memory(f"{CIA2.PORT_A:04X}", f"{DD00_BANK_0:02X}")
        self._install_bank_swap_irq(
            api,
            dmcm_bank_swap_irq_handler(api.profile, pump=self.audio_reu_pump_active),
            MHIRES_FRAME_TRACKER_LEN,
            audio_pump_active=self.audio_reu_pump_active,
        )

    def compose(self, frame) -> DMCMComposeBuffers:
        img = cv2.resize(frame, self.frame_target_size, interpolation=cv2.INTER_AREA)
        flat = self.quantizer_input(img).reshape(-1, 3)
        last = self._last_input
        generation = palette_generation()
        # A palette fitted to a dissolve, or pushed late, arrives with no cut.
        cut = (
            last is None
            or generation != self._pal_generation
            or float(np.abs(flat - last).mean()) > _CUT_LEVELS
        )
        self._pal_generation = generation
        if self._input_smoothing > 0.0:
            flat = smooth_still_pixels(flat, last, self._input_smoothing, self.frame_target_size)
        self._last_input = flat
        if self._sharpen > 0.0:
            flat = sharpen_edges(flat, self._sharpen, self.frame_target_size)
        dither = "none" if self._dither_method == "none" else DMCM_DITHER
        cells = split_cells(self._dithered_distances(flat, dither))
        self._shared.update(cells, cut=cut)
        shared = self._shared.colors
        own = pick_cell_colors(cells, shared)
        cell_palettes = np.column_stack([np.broadcast_to(shared, (SCREEN.N_CELLS, 3)), own])
        chars = self._charset.fit(
            np.take_along_axis(cells, cell_palettes[:, None, :], axis=2),
            cut=cut,
            margin=_CHAR_SWITCH_MARGIN * (PERCEPTUAL_DIST_SCALE if self._perceptual else 1.0),
        )
        assert self._charset.codes is not None
        return {
            "charset": pack_charset(self._charset.codes),
            "screen": chars.astype(np.uint8),
            "color": (own | N_CELL_COLORS).astype(np.uint8),
            "bg": shared.copy(),
        }

    def push(self, api: C64Backend, buffers: DMCMComposeBuffers) -> None:
        charset = buffers["charset"].tobytes()
        screen = buffers["screen"].tobytes()
        color = buffers["color"].tobytes()
        bg0, bg1, bg2 = (int(c) & 0x0F for c in buffers["bg"])
        if self.use_reu_staged:
            push_mhires_via_reu(
                api,
                charset.ljust(DMCM_CHARSET_FAMILY_LEN, b"\0"),
                screen,
                color,
                bg0,
                self._reu_slot,
                bg1_bg2=bg1 | bg2 << 4,
                cue=self._take_palette_cue(),
            )
            self._reu_slot += 1
            return
        if self.double_buffer:
            self._await_page_flip(api)
            target, charset_at, screen_at, charset_id, screen_id, dd00 = self._hostdma_swap_target()
            api.write_region(charset_at, charset, region_id=charset_id)
            api.write_region(screen_at, screen, region_id=screen_id)
            # Unbanked, so it shows under the old picture until the flip.
            api.write_region(SCREEN.COLOR_RAM, color, region_id=RegionID.COLOR)
            arm_frame(api, bytes([bg0, dd00, 0x01, bg1, bg2]), cue=self._take_palette_cue())
            self._note_armed(dd00)
            self._displayed_bank = target
            return
        api.write_region(VIC.D021_BG0, bytes([bg0, bg1, bg2]), region_id=RegionID.VIC_D021)
        api.write_region(VIC_BANK_0.SCREEN, screen, region_id=RegionID.SCREEN)
        api.write_region(SCREEN.COLOR_RAM, color, region_id=RegionID.COLOR)
        api.write_region(VIC_BANK_0.BITMAP, charset, region_id=RegionID.BITMAP)

    def apply_fade(self, buffers: DMCMComposeBuffers) -> DMCMComposeBuffers:
        alpha = self._fade_lut_alpha
        own_lut = build_fade_lut(alpha, allowed=tuple(range(N_CELL_COLORS)))
        return {
            "charset": buffers["charset"],
            "screen": buffers["screen"],
            "color": (own_lut[buffers["color"] & 0x07] | N_CELL_COLORS).astype(np.uint8),
            "bg": build_fade_lut(alpha)[buffers["bg"]],
        }
