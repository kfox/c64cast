"""Shared machinery for the DisplayMode hierarchy: the compose-buffer
TypedDicts, the cell-color pickers and palette-mode shaping helpers, the
live-tunable pick/hysteresis knobs, and the DisplayMode base class."""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass
from typing import ClassVar, TypedDict

import cv2
import numpy as np

from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import SCREEN_REGION, RamRegion
from c64cast.scenes.text_surface import TextSurface
from c64cast.video.dither import bayer_offset, blue_noise_offset
from c64cast.video.palette import (
    AUTO_FIT_WHITE_LEVEL,
    CELL_STRATEGIES,
    DEFAULT_GRAY_PENALTY,
    DEFAULT_HUE_CORRECTIONS,
    GRAYSCALE_CHROMATIC_PENALTY,
    PALETTE_LUMA,
    ColorFit,
    ColorMap,
    HueCorrection,
    apply_channel_boost_tapered,
    apply_color_fit,
    apply_hue_corrections,
    boost_saturation,
    color_name,
    host_palette_is_fitted,
    make_gray_penalty,
    parse_channel_boost,
    parse_hue_corrections,
)

ORDERED_DITHER_OFFSET_FNS = {"ordered": bayer_offset, "blue_noise": blue_noise_offset}


def shape_for_quantize(
    img: np.ndarray,
    fit: ColorFit | None,
    sat_factor: float,
    hue_corrections: tuple[HueCorrection, ...],
    channel_boost: np.ndarray,
    dark_tone_taper: bool = False,
) -> np.ndarray:
    """The `[color]` shaping chain in front of the quantizer: auto-fit,
    saturation, hue corrections, then the per-channel boost (tapered on dark
    warm and navy tones when `dark_tone_taper`). Takes a BGR uint8 image and
    returns it as float32 BGR, clipped to 0..255."""
    if fit is not None:
        img = apply_color_fit(img, fit, sat_factor)
    else:
        img = boost_saturation(img, sat_factor)
    img = apply_hue_corrections(img, hue_corrections)
    f = img.astype(np.float32)
    boosted = (
        apply_channel_boost_tapered(f, channel_boost) if dark_tone_taper else f * channel_boost
    )
    return np.clip(boosted, 0, 255)


class ComposeBuffers(TypedDict):
    """The screen + color RAM buffers a char-mode display's ``compose()``
    produces and ``push()`` (plus overlay ``compose()``) consume. Each is a
    length-1000 uint8 numpy array, one byte per 40×25 cell.

    ``text`` is the backend-neutral surface buffer-painting overlays write text
    into (see text_surface.TextSurface). Char modes wrap their screen/color
    arrays in a CharTextSurface; bitmap modes provide a glyph-folding surface.
    Every mode that hosts text overlays populates it."""

    screen: np.ndarray
    color: np.ndarray
    text: TextSurface


class MCMComposeBuffers(ComposeBuffers):
    """MCM adds `bg`: a 3-element array of bg0/bg1/bg2 palette indices that
    MCMDisplayMode.compose() hands to its own push() for the $D020-$D023
    register write."""

    bg: np.ndarray


class DMCMComposeBuffers(TypedDict):
    """``charset`` is the 256 characters' 2048 bytes, ``screen`` each cell's
    character, ``color`` its own color as color RAM holds it, and ``bg`` the
    three shared colors for $D021-$D023."""

    charset: np.ndarray
    screen: np.ndarray
    color: np.ndarray
    bg: np.ndarray


class BitmapComposeBuffers(TypedDict):
    """The buffers a bitmap display's ``compose()`` produces and ``push()``
    consumes. ``bitmap`` is the 8000-byte VIC bitmap, ``screen`` the 1000-byte
    screen matrix (per-cell color nibbles), ``bg`` the global bg0
    palette index, ``text`` the glyph-folding surface overlays paint into.
    Overlay text is folded into ``bitmap``/``screen`` before push (so it rides
    the same host-DMA or REU bank-swap path as the frame)."""

    bitmap: np.ndarray
    screen: np.ndarray
    bg: int
    text: TextSurface


class MHiresComposeBuffers(BitmapComposeBuffers):
    """MultiHires adds ``color``: the 1000-byte color RAM (per-cell c3). The
    text surface reserves c1/c2 (screen nibbles) for an opaque text box, so it
    leaves color RAM to the frame."""

    color: np.ndarray


class FlickerComposeBuffers(BitmapComposeBuffers):
    """Flicker blending ([color].flicker_tolerance) adds ``screen_b``: the second
    1000-byte screen matrix, alternated with ``screen`` at the VIC field rate so
    each cell's color pair fuses in the eye.

    The two pages differ only in their color nibbles; ``bitmap`` is shared, so
    a differing mask cannot make the flicker geometric and a frame costs one
    extra 1000-byte write rather than a second full frame."""

    screen_b: np.ndarray


class MHiresFlickerComposeBuffers(MHiresComposeBuffers, FlickerComposeBuffers):
    """MultiHires under flicker blending: ``color`` plus the second screen page
    (inherited from ``FlickerComposeBuffers`` rather than redeclared).

    Only the screen nibbles alternate, so only c1 and c2 can be blends. c3 lives
    in color RAM at $D800, which is neither VIC-banked nor selected by $D018 —
    one copy, both fields — and bg0 is the single $D021 register. Both stay real
    palette indices, which is why ``color`` has no B-page sibling here."""


# Fixed slot assignments in ascending luminance, so the bitmap stays a stable
# darkest-to-brightest LUT whatever the frame holds. MCM's FG is restricted to
# {0, 1} — color RAM bit 3 is the multicolor flag — so its bgs carry the
# mid-tones; mhires has no per-cell FG and drops pure white for a third
# mid-tone. See video-color.md#palette_mode--per-cell-slot-allocation.
GRAYSCALE_MHIRES_SLOTS = (0, 11, 12, 15)  # black, dark gray, gray, light gray
GRAYSCALE_MCM_BGS = (11, 12, 15)  # dark gray, gray, light gray

# EMA weight on the new frame's palette counts when picking the global color
# slots for cheap/vivid. Smooths over ≈4 frames.
PALETTE_PICK_EMA_ALPHA = 0.25

# Per-cell EMA weight for the percell mhires path. A 4×8 cell's 32-pixel
# histogram is an order of magnitude noisier than the global one, so this sits
# lower: ≈7-frame time constant, converging inside ≈120 ms.
PERCELL_PICK_EMA_ALPHA = 0.15

DEFAULT_MOTION_SMOOTHING = 0.1
# Higher for video, whose grain shimmers on flat areas at 0.1; webcam and
# generative content was never judged above 0.1.
VIDEO_MOTION_SMOOTHING = 0.3
# [color].input_smoothing's "auto" on video. Live and still content stays at 0
# because none of it was judged with input smoothing on.
VIDEO_INPUT_SMOOTHING = 0.8
# input_smoothing's motion gate, in 0..255 levels of a pixel's largest channel
# change from the smoothed previous frame, averaged over 5x5 pixels: full
# smoothing below the first, none above the second. Grain on a flat wall moves
# about 3 levels a frame; a gate reaching higher smeared slow motion.
_STILL_MOTION_LEVELS = (4.0, 12.0)
_STILL_MOTION_WINDOW = (5, 5)


def smooth_still_pixels(
    flat: np.ndarray, prev: np.ndarray | None, strength: float, size: tuple[int, int]
) -> np.ndarray:
    """Blend each still pixel of `flat`, a (width, height) `size` picture,
    toward `prev` by `strength`, fading to no blend as the pixel moves."""
    if prev is None:
        return flat
    w, h = size
    change = np.abs(flat - prev).max(axis=1).reshape(h, w)
    motion = cv2.blur(change, _STILL_MOTION_WINDOW).ravel()
    lo, hi = _STILL_MOTION_LEVELS
    keep = strength * (1.0 - np.clip((motion - lo) / (hi - lo), 0.0, 1.0))
    return flat + keep[:, None] * (prev - flat)


# [color].sharpen's "auto" on video, the strength judged best on a U64 against
# the stock palette; 0.6 made faces jagged. Live and still content was never
# judged sharpened. On a palette fitted to the source, "auto" is 0: the
# overshoot's dark fringe needs a fitted shade of its own, a cell runs out of
# colors, and one-pixel lines such as Tron's grid break into dashes.
VIDEO_SHARPEN = 0.3
# The same for dmcm, on both palettes: judged on a VIC-II Kawari with a palette
# fitted to each shot.
DMCM_VIDEO_SHARPEN = 0.6
# sharpen's edge gate, in Sobel magnitude of the blurred luma: no sharpening
# below the first, full above the second. Ungated, the unsharp mask amplified
# grain on flat walls into more shimmer.
_SHARPEN_EDGE_LEVELS = (30.0, 90.0)
_SHARPEN_SIGMA = 1.0
LUMA_BGR = np.array([0.114, 0.587, 0.299], dtype=np.float32)


def sharpen_edges(flat: np.ndarray, strength: float, size: tuple[int, int]) -> np.ndarray:
    """Unsharp-mask `flat`, a (width, height) `size` picture, by `strength`,
    only where the luma has an edge."""
    w, h = size
    img = flat.reshape(h, w, 3)
    blur = cv2.GaussianBlur(img, (0, 0), _SHARPEN_SIGMA)
    luma = blur @ LUMA_BGR
    edge = np.hypot(
        cv2.Sobel(luma, cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(luma, cv2.CV_32F, 0, 1, ksize=3),
    )
    lo, hi = _SHARPEN_EDGE_LEVELS
    gate = np.clip((edge - lo) / (hi - lo), 0.0, 1.0)
    out = img + (strength * gate)[..., None] * (img - blur)
    return np.clip(out, 0.0, 255.0).reshape(-1, 3)


# Bitmap-code hysteresis for the percell path, in d² space (the units
# quantize_distances returns). A pixel keeps its previous code while it stays
# within this bonus of the frame's minimum-distance code.
PERCELL_CODE_HYSTERESIS_BONUS = 5000.0

# Per-pixel palette-index hysteresis for the percell path, same d² units.
# Calibrated against measured webcam sensor noise — see
# video-color.md#colormotion_smoothing--temporal-smoothing--after-images.
PERCELL_QUANT_HYSTERESIS_BONUS = 5000.0

# A held color is kept only while it trails the best one by less than this
# share of the gap the pair shows when the input sits exactly on the best
# color. Without it, a palette whose two entries lie closer than the bonus
# (the C64-Wiki table's white and cyan) never releases a pixel even at a pure-white input.
HYSTERESIS_RELEASE_FRACTION = 0.5


def hysteresis_release_gaps(entry_distances: np.ndarray) -> np.ndarray:
    """(entries, entries) cap on the keep margin, indexed [held, best].

    `entry_distances[j, i]` is the distance function applied to entry j's own
    color, measured to entry i, so `[held, best]` is how far the held entry
    trails when the input is the best entry itself."""
    on_best = entry_distances.T - np.diag(entry_distances)[None, :]
    return HYSTERESIS_RELEASE_FRACTION * np.maximum(on_best, 0.0)


# bg0 stickiness for the percell path: keep the current bg0 unless a
# challenger's smoothed count beats it by this relative margin. A vanished bg0
# has a smoothed count of ≈0, so it can never get stuck on an absent color.
BG0_HYSTERESIS_MARGIN = 0.25

# The strategies themselves are `pick_cell_colors`; the name list is
# CELL_STRATEGIES in palette.py, the source config.py validates against. See
# video-color.md#colorcell_strategy--which-3-colors-fill-a-cell.

# error-min bounds its trio search to each cell's top-K present colors by
# smoothed count: C(6,3) = 20 trios, evaluated across all 1000 cells at once.
ERROR_MIN_POOL_SIZE = 6

# Relative-margin hysteresis for the error-min trio pick: keep the previous
# frame's trio unless a challenger's summed error is at least this fraction
# lower. Unlike every other selection stage here, error-min scores against the
# frame's raw per-pixel distances rather than the EMA-smoothed cell_counts, so
# it gets no temporal stability for free. See
# video-color.md#colorflicker_tolerance--temporal-color-blending.
ERROR_MIN_HYSTERESIS_MARGIN = 0.25


def validate_cell_strategy(strategy: str) -> None:
    if strategy not in CELL_STRATEGIES:
        raise ValueError(f"cell_strategy must be one of {CELL_STRATEGIES}, got {strategy!r}")


def pick_cell_colors(
    cell_counts: np.ndarray,
    d_cell: np.ndarray,
    bg0: int,
    strategy: str,
    luma: np.ndarray = PALETTE_LUMA,
    prev_trio: np.ndarray | None = None,
    error_min_margin: float = ERROR_MIN_HYSTERESIS_MARGIN,
) -> np.ndarray:
    """Choose each cell's 3 non-bg0 color slots (c1/c2/c3) by `strategy`.

    `cell_counts` is the (1000, N) smoothed per-cell palette histogram with the
    bg0 entry already masked to -1 (so bg0 is never picked). `d_cell` is the
    (1000, 32, N) per-cell-pixel distance to all N entries (only the error-min
    strategy uses it). Returns a (1000, 3) int64 array of palette indices; any
    slot the cell can't fill from a genuinely-present color is set to `bg0`,
    the poison-filler guard — a duplicate bg0 is harmless, since the %00 code
    already reaches it. The caller sorts the result by palette index for
    delta-cache stability.

    N is 16 for the plain palette and larger under flicker blending, where the
    trailing entries are color pairs rather than colors ([color].flicker_tolerance,
    video/flicker.py). `luma` orders that same entry space dark→light for the
    luminance/contrast strategies, so it has to be the blend table's own vector
    when one is in play — the default is the 16-entry palette.

    `prev_trio` (only the error-min strategy uses it) is the previous frame's
    (1000, 3) winning trio, for the ERROR_MIN_HYSTERESIS_MARGIN hysteresis;
    None disables it (first frame, or a caller that doesn't track it).
    """
    if strategy == "frequency":
        top3 = np.argpartition(cell_counts, -3, axis=1)[:, -3:]
        absent = np.take_along_axis(cell_counts, top3, axis=1) <= 0.0
        return np.where(absent, bg0, top3)

    if strategy == "error-min":
        return _pick_cell_colors_error_min(cell_counts, d_cell, bg0, prev_trio, error_min_margin)

    # luminance and contrast both order the cell's present colors dark→light
    # and pick the extremes; they differ only in the 3rd slot.
    rows = np.arange(cell_counts.shape[0])
    last = cell_counts.shape[1] - 1  # highest valid entry index
    present = cell_counts > 0.0  # (1000, N) bool; bg0 masked out via -1
    n = present.sum(axis=1)  # (1000,) present color count per cell
    # Absent entries → +inf so they sort last and are never gathered.
    luma_masked = np.where(present, luma[None, :], np.inf)
    order = np.argsort(luma_masked, axis=1)  # (1000, N) ascending by luma
    darkest = order[:, 0]
    brightest = order[rows, np.clip(n - 1, 0, last)]
    pick0 = np.where(n >= 1, darkest, bg0)
    pick1 = np.where(n >= 2, brightest, bg0)

    if strategy == "luminance":
        median = order[rows, np.clip(n // 2, 0, last)]  # middle of the sorted span
        pick2 = np.where(n >= 3, median, bg0)
    else:  # contrast: farthest present color (in luma) from both extremes
        d_dark = np.abs(luma[None, :] - luma[darkest][:, None])
        d_bright = np.abs(luma[None, :] - luma[brightest][:, None])
        spread = np.minimum(d_dark, d_bright)  # (1000, N)
        eligible = present.copy()
        eligible[rows, darkest] = False
        eligible[rows, brightest] = False
        spread = np.where(eligible, spread, -1.0)
        pick2 = np.where(n >= 3, spread.argmax(axis=1), bg0)

    return np.column_stack([pick0, pick1, pick2]).astype(np.int64)


def _pick_cell_colors_error_min(
    cell_counts: np.ndarray,
    d_cell: np.ndarray,
    bg0: int,
    prev_trio: np.ndarray | None = None,
    margin: float = ERROR_MIN_HYSTERESIS_MARGIN,
) -> np.ndarray:
    """error-min strategy: for each cell pick the trio of present colors that
    minimizes the summed per-pixel quantization error against {bg0, c1, c2, c3}.

    Bounds the search to each cell's top-`ERROR_MIN_POOL_SIZE` present colors and
    evaluates every C(K, 3) trio across all cells at once (vectorized), so it
    stays realtime-capable while being near-optimal (optimal when a cell holds ≤K
    meaningfully-populated colors). Pool slots a cell can't fill are set to bg0,
    so a trio drawing on them simply re-uses bg0 (a no-op against the fixed bg0
    candidate) — which naturally handles cells with fewer than 3 present colors.

    `prev_trio` + `margin` apply ERROR_MIN_HYSTERESIS_MARGIN's keep-unless-beaten
    rule: the pool search's winner only replaces the previous frame's trio when
    its summed error is at least `margin` lower, since scoring against this
    frame's raw d_cell (see that constant's comment) has no smoothing of its own.
    """
    n_cells = cell_counts.shape[0]
    k = ERROR_MIN_POOL_SIZE
    # Top-K present colors per cell, poison-guarded to bg0.
    poolk = np.argpartition(cell_counts, -k, axis=1)[:, -k:]  # (n, K)
    absent = np.take_along_axis(cell_counts, poolk, axis=1) <= 0.0
    poolk = np.where(absent, bg0, poolk)  # (n, K)
    d_pool = np.take_along_axis(d_cell, poolk[:, None, :], axis=2)  # (n, 32, K)
    d_bg0 = d_cell[:, :, bg0]  # (n, 32)
    # Every C(K,3) position-trio, each evaluated across all cells at once.
    trios = list(itertools.combinations(range(k), 3))  # T trios of pool positions
    best_err = np.full(n_cells, np.inf, dtype=np.float32)
    best_trio = np.zeros((n_cells, 3), dtype=np.intp)
    for i, j, m in trios:
        cand_min = np.minimum(
            d_bg0, np.minimum(d_pool[:, :, i], np.minimum(d_pool[:, :, j], d_pool[:, :, m]))
        )
        err = cand_min.sum(axis=1)  # (n,)
        better = err < best_err
        best_err = np.where(better, err, best_err)
        best_trio[better] = (i, j, m)
    challenger = np.take_along_axis(poolk, best_trio, axis=1).astype(np.int64)  # (n, 3)
    if prev_trio is None:
        return challenger

    # prev_trio scored against *this* frame's d_cell: the pool, and the trio's
    # own poolk positions, may have shifted since. Its entry indices still index
    # d_cell directly.
    d_prev = np.take_along_axis(d_cell, prev_trio[:, None, :], axis=2)  # (n, 32, 3)
    prev_min = np.minimum(
        d_bg0, np.minimum(d_prev[:, :, 0], np.minimum(d_prev[:, :, 1], d_prev[:, :, 2]))
    )
    prev_err = prev_min.sum(axis=1)  # (n,)
    keep = best_err >= prev_err * (1.0 - margin)
    return np.where(keep[:, None], prev_trio, challenger)


def ema_counts(mode, per_pixel: np.ndarray, n_entries: int = 16) -> np.ndarray:
    """EMA-smoothed (n_entries,) palette counts. Mode must have `_smoothed_counts`."""
    counts = np.bincount(per_pixel, minlength=n_entries).astype(np.float32)
    if mode._smoothed_counts is None:
        mode._smoothed_counts = counts
    else:
        a = PALETTE_PICK_EMA_ALPHA
        mode._smoothed_counts = mode._smoothed_counts * (1.0 - a) + counts * a
    return mode._smoothed_counts.astype(np.int64)


# HSV saturation multiplier applied before quantization in the palette-mapping
# modes, so the gray-penalty bias can flip a desaturated pixel's argmin to a
# chromatic neighbor. 1.0 = identity.
DEFAULT_SAT_FACTOR = 1.8

# percell leads the tuple: it is the default and the SHIFT-cycle start.
PALETTE_MODES = ("percell", "cheap", "vivid", "grayscale")


def validate_palette_mode(mode: str) -> None:
    if mode not in PALETTE_MODES:
        raise ValueError(f"palette_mode must be one of {PALETTE_MODES}, got {mode!r}")


@dataclass(frozen=True)
class ColorShaping:
    """[color]'s channel boost and hue bands, for the machine's own palette
    (`stock`) and for one fitted to the source (`fitted`).

    The built-in boost and bands pull colors onto the stock palette's few
    chromatic entries. A fitted palette already holds the source's colors, and
    one fitted to boosted frames bakes the boost into them: a pale face fitted
    at the stock shaping got a saturated orange. So `fitted` keeps only what
    [color] sets."""

    stock: tuple[np.ndarray, tuple[HueCorrection, ...]]
    fitted: tuple[np.ndarray, tuple[HueCorrection, ...]]

    def for_palette(self, fitted: bool) -> tuple[np.ndarray, tuple[HueCorrection, ...]]:
        return self.fitted if fitted else self.stock


def resolve_color_shaping(
    channel_boost: list[float] | None,
    hue_corrections: list[dict] | None,
    replace: bool,
) -> ColorShaping:
    """Build the global pre-quant color-shaping state from [color] config.

    Applies to every chromatic display mode regardless of palette_mode —
    palette_mode picks slots, [color] shapes colors. Against the stock palette,
    `channel_boost` None/empty falls back to the built-in CHANNEL_BOOST, and
    the user's bands follow `DEFAULT_HUE_CORRECTIONS`, or stand alone when
    `replace` is set.
    """
    boost = parse_channel_boost(channel_boost)
    user = parse_hue_corrections(hue_corrections or [])
    stock_hue = user if replace else DEFAULT_HUE_CORRECTIONS + user
    fitted_boost = boost if channel_boost else np.ones(3, dtype=np.float32)
    return ColorShaping(stock=(boost, stock_hue), fitted=(fitted_boost, user))


def saturation_for_palette(sat_factor: float, fitted: bool) -> float:
    """`palette_mode_settings`' saturation, against a stock or a fitted
    palette. The boost exists so the gray penalty can flip a desaturated
    pixel to a stock chromatic entry; a fitted palette drops that penalty
    (`penalty_for_shown_palette`) and fits its colors to the source's own
    saturation."""
    return 1.0 if fitted else sat_factor


def palette_is_fitted(fitted: bool | None) -> bool:
    """`fitted` as given, or, when None, whether the host is aiming at a
    palette fitted to the source now."""
    return host_palette_is_fitted() if fitted is None else fitted


def advance_palette_cycle(
    palette_mode: str,
    force_palette: bool,
    has_color_map: bool,
) -> tuple[str, bool, str]:
    """Advance the SHIFT palette cycle by one stop.

    The cycle walks the four PALETTE_MODES, then — only when a forced-palette
    map is installed — a single `percell+forced` preset stop (forced palette
    pairs with percell; see palette.ColorMap). Returns (new_mode, new_force,
    label). The label is logged by the playlist."""
    states: list[tuple[str, bool]] = [(m, False) for m in PALETTE_MODES]
    if has_color_map:
        states.append(("percell", True))
    cur = (palette_mode, force_palette)
    idx = states.index(cur) if cur in states else -1
    new_mode, new_force = states[(idx + 1) % len(states)]
    label = f"palette_mode={new_mode}" + ("+forced" if new_force else "")
    return new_mode, new_force, label


def palette_mode_settings(
    mode: str, gray_penalty: float = DEFAULT_GRAY_PENALTY
) -> tuple[float, np.ndarray]:
    """Return (saturation_factor, gray_penalty_vector) for a palette mode;
    `gray_penalty` is [color].gray_penalty, which grayscale ignores."""
    if mode == "grayscale":
        return 1.0, make_gray_penalty(
            gray_strength=0.0,
            pale_strength=0.0,
            chromatic_strength=GRAYSCALE_CHROMATIC_PENALTY,
        )
    return DEFAULT_SAT_FACTOR, make_gray_penalty(gray_strength=gray_penalty)


def penalty_for_shown_palette(palette_mode: str, penalty: np.ndarray) -> np.ndarray:
    """`palette_mode`'s `penalty` (from `palette_mode_settings`) against the
    palette the host is aiming at now.

    The gray and pale biases are tuned for a stock palette, whose chromatic
    entries sit far from the grays. A palette fitted to the source puts its
    free entries wherever the source is, often beside a gray, and fits them
    with the grays held as centers that win their own pixels; biased, a
    letterbox's black lost to a near-black fitted color. Grayscale's penalty
    is what keeps it gray, on any palette."""
    if palette_mode == "grayscale" or not host_palette_is_fitted():
        return penalty
    return np.zeros_like(penalty)


log = logging.getLogger(__name__)


def fade_nibbles(arr: np.ndarray, lut: np.ndarray) -> np.ndarray:
    """Remap both nibbles of a uint8 array through a 16-entry palette LUT.

    Bitmap modes pack two per-cell colors into one screen-RAM byte (hi nibble =
    fg/c1, lo nibble = bg/c2); the scene fade dims each color independently."""
    hi = lut[arr >> 4]
    lo = lut[arr & 0x0F]
    return ((hi << 4) | lo).astype(np.uint8)


class DisplayMode:
    name = "base"
    # True when the scene paints into the bitmap area ($2000). Overlays that
    # write $0400/$D800 check this flag to refuse attachment.
    is_bitmapped = False
    # The VIC bank 0 RAM the mode writes and displays when the host pushes its
    # frames, which a SID tune sharing the machine must stay out of.
    bank0_ram: tuple[RamRegion, ...] = (SCREEN_REGION,)
    # True for standard char modes (PETSCII screen codes + color RAM low nibble
    # = FG). Overlays check this flag rather than matching `name == "petscii"`.
    is_petscii_compatible = False
    # On-screen messages go over the composed screen as characters, through
    # `text`, rather than into the picture.
    draws_text_as_characters = False
    # True for bitmap modes that render PETSCII text overlays by folding glyphs
    # into the bitmap. Text overlays accept either this or
    # is_petscii_compatible — see overlays.validate_for_scene + text_surface.py.
    is_bitmap_text_compatible = False
    # Frame-rate ceiling the Playlist falls back to when the scene does not
    # override target_fps. None = the playlist default (60 NTSC / 50 PAL);
    # bitmap modes cannot sustain that over HTTP and cap at 30.
    default_target_fps: float | None = None
    # True when push() itself holds frames back to what the machine keeps up
    # with, so a video needs no lower cap for the DAC audio's sake.
    paces_its_pushes: ClassVar[bool] = False
    # True if compose() + push() are implemented, which lets overlays mutate the
    # buffers between them so one set of writes carries scene and overlay
    # together. Two separate write passes stomp each other on alternate frames.
    supports_compose = False

    # The (width, height) compose()/render() downscales a source frame to before
    # quantizing — the only resolution this mode consumes. Also read by the
    # video decoder's downscale-during-decode plan (video._plan_decode_size),
    # which reformats to a small headroom multiple of this during the yuv→bgr
    # swscale pass. None = the mode renders no source frame (BlankDisplayMode),
    # so the decoder keeps the native size.
    frame_target_size: tuple[int, int] | None = None

    # Per-source adaptive color fit ([color].auto_fit), installed by a video
    # or slideshow scene. None = disabled.
    _color_fit: ColorFit | None = None

    # Per-source forced-palette remap ([color].force_palette). Only mcm and
    # mhires apply it; the base stores it so other modes accept set_color_map as
    # a no-op. The remap runs only when `_force_palette` is on AND a map is set.
    _color_map: ColorMap | None = None
    _force_palette: bool = False

    # Scene fade, driven by the Playlist. 1.0 = no fade. `last_buffers` caches
    # the most recent full-brightness composed frame, which is what lets the
    # freeze+dim fade-out re-push at decreasing alpha without re-composing.
    fade_alpha: float = 1.0
    last_buffers: ComposeBuffers | None = None

    # Set once the picture has gone to black, for the teardown that follows.
    ends_black: bool = False

    # Persistent user brightness (WLED bridge Mode 1 `bri` slider). Folds
    # multiplicatively with the transient `fade_alpha` — see `_fade_lut_alpha`.
    user_dim: float = 1.0

    _palette_cue: int = 0

    # Set by a push() that may not have put its picture on screen, for a scene
    # holding that picture to push it again.
    push_again: bool = False

    # Whether an NMI plays the scene's audio while this mode draws, which the
    # scene sets before `setup`. A REU transfer halts the CPU, and a halt
    # spanning two of those NMIs loses one.
    nmi_audio: bool = True

    @property
    def hooks_irq(self) -> bool:
        """Whether a dispatcher this mode's setup installed is on $0314, for
        `teardown` to take off."""
        return False

    @property
    def cues_palette_changes(self) -> bool:
        """Whether a palette change can ride a frame: only a flip IRQ commits
        frames, and starts the change as it does."""
        return False

    def cue_palette_change(self, cue: int) -> None:
        """Have the commit that shows the next frame pushed start the palette
        change `cue` names (modes_irq.KAWARI_PALETTE_CUE,
        ULTIMATE_PALETTE_CUE)."""
        self._palette_cue = cue

    def _take_palette_cue(self) -> int:
        cue, self._palette_cue = self._palette_cue, 0
        return cue

    @property
    def drives_rec_from_host(self) -> bool:
        """True when push() programs the REU controller's registers
        ($DF01-$DF08) from the host — a sequence of separate DMA writes the
        C64 can interrupt between any two. See modes_irq.reu_pump_skips_irq_hook."""
        return False

    @property
    def _fade_lut_alpha(self) -> float:
        """Effective dimming alpha folded into the fade LUT: the transient scene
        fade (`fade_alpha`) times the persistent user brightness (`user_dim`).
        1.0 × 1.0 = identity (no dimming); either below 1.0 dims the frame."""
        return self.fade_alpha * self.user_dim

    def apply_fade(self, buffers: ComposeBuffers) -> ComposeBuffers:
        """Return `buffers` with color-bearing fields dimmed toward black at
        ``self._fade_lut_alpha`` (fade × user brightness). Never mutates the
        input (so the cached pristine buffers survive a multi-frame fade-out).
        Base: identity."""
        return buffers

    def repush_faded(self, api: C64Backend, alpha: float) -> None:
        """Re-push the last composed frame dimmed to ``alpha`` — the freeze+dim
        fade-out. A frame already dimmed (`fade_alpha`) fades on from there.
        No-op when nothing has been composed yet (e.g. a scene torn down before
        its first frame)."""
        if self.last_buffers is None:
            return
        saved = self.fade_alpha
        self.fade_alpha = alpha * saved
        try:
            self.push(api, self.apply_fade(self.last_buffers))
        finally:
            self.fade_alpha = saved

    def set_color_fit(self, fit: ColorFit | None) -> None:
        """Install (or clear) the per-source adaptive color fit. Called by
        scenes that pre-scan their source; passing None clears a stale fit
        from a previous file."""
        self._color_fit = fit

    def quantizer_input(self, img: np.ndarray, *, fitted: bool | None = None) -> np.ndarray:
        """`img` (BGR uint8) as this mode's quantizer will see it, before any
        dither — what `[color].hardware_palette` fits the machine's 16 colors
        to. `fitted` says whether a palette fitted to the source will be
        showing (`palette_is_fitted`): a fit passes True, since it shapes
        frames for a table not yet shown. Base: unchanged, for a mode with no
        color shaping of its own."""
        return img

    def set_color_map(self, cmap: ColorMap | None) -> None:
        """Install (or clear) the per-source forced-palette remap. Called by
        scenes that pre-scan their source; passing None clears a stale map
        from a previous file. No-op effect on modes that don't apply it."""
        self._color_map = cmap

    # Continuous scalars a MIDI knob / WLED slider can sweep, name -> (lo, hi),
    # and discrete choices, name -> allowed values. The choice tuples are pinned
    # to [color]'s metadata choices by tests/test_live_tune.py.
    LIVE_PARAMS: dict[str, tuple[float, float]] = {}
    LIVE_CHOICES: dict[str, tuple[str, ...]] = {}

    # [color].auto_fit_strength as a live knob. The pre-scanned ColorFit is
    # installed at full strength and lerped toward identity by this factor at
    # apply() time, so the strength stays runtime-tunable. 0.0 = auto_fit off.
    _auto_fit_strength: float = 1.0
    _auto_fit_white_level: float = AUTO_FIT_WHITE_LEVEL

    @property
    def auto_fit_strength(self) -> float:
        return self._auto_fit_strength

    @auto_fit_strength.setter
    def auto_fit_strength(self, value: float) -> None:
        self._auto_fit_strength = float(min(1.0, max(0.0, value)))

    def _fit_for_apply(self) -> ColorFit | None:
        """The installed ColorFit with its white point at
        [color].auto_fit_white_level, lerped by the live auto_fit_strength, or
        None when no fit is installed — the single seam the color_fit-applying
        modes call in compose() in place of reading `_color_fit` directly."""
        if self._color_fit is None:
            return None
        fit = self._color_fit.with_white_level(self._auto_fit_white_level)
        return fit.lerped(self._auto_fit_strength)

    #: Choice fields whose setter needs the backend handle to repaint a VIC
    #: register live, the same reason palette_mode does — border/background
    #: only ever hit $D020/$D021 at setup() otherwise (see BlankDisplayMode).
    _CHOICES_NEEDING_API: frozenset[str] = frozenset({"palette_mode", "border", "background"})

    def set_live_choice(self, api: C64Backend, name: str, value: str) -> str:
        """Apply a discrete LIVE_CHOICES value to the running mode; return a short
        OSD label. A handful of choices need the backend handle so they're
        special-cased; every other choice dispatches to its ``set_<name>``
        setter. Empty label (a no-op) when the mode has no such setter."""
        setter = getattr(self, "set_" + name, None)
        if setter is None:
            return ""
        label = setter(api, value) if name in self._CHOICES_NEEDING_API else setter(value)
        return label if isinstance(label, str) else f"{name}={value}"

    def get_live_choice(self, name: str) -> str | None:
        """The current value of a LIVE_CHOICES field. None when this mode
        doesn't carry that field.

        Two fields are not stored as their own choice string and so are read
        specially; every other one is the private attribute of the same name.
        That fallback rather than a case per field on purpose: a mode declares
        a live choice by adding one entry to ``LIVE_CHOICES``, and a getter
        that had to be extended in step was extended late — ``cell_pick`` was
        declared and never read here, which no caller noticed until a UI tried
        to *show* the current value rather than cycle past it."""
        if name == "color_match":
            return "perceptual" if getattr(self, "_perceptual", False) else "rgb"
        if name == "palette_mode":
            return getattr(self, "palette_mode", None)
        if name in ("border", "background"):
            index = getattr(self, name, None)
            return color_name(index) if isinstance(index, int) else None
        value = getattr(self, f"_{name}", None)
        return value if isinstance(value, str) else None

    def setup(self, api: C64Backend):
        # A change in what the VIC memory map means has to drop the dirty
        # cache, which is keyed by region and not by content.
        api.invalidate_cache()

    def teardown(self, api: C64Backend) -> None:
        """Reverse any per-mode state installed by setup() that survives
        a scene boundary. Default: no-op (most modes only write VIC
        registers + memory, which the next scene's setup overwrites).

        Modes that install a C64-side IRQ handler MUST override this to unhook
        $0314 before the next scene runs, or the next scene's IRQ-using code
        vectors into the stale handler.

        Called by Scene.teardown before audio.stop() and any
        scene-specific teardown."""
        return None

    def compose(self, frame: np.ndarray) -> ComposeBuffers:
        """Build named numpy buffers from `frame`. Overlays mutate these
        before push() uploads them. Only implemented when supports_compose
        is True; default raises. Video-less modes (BlankDisplayMode) ignore
        the frame argument — scenes.py passes a placeholder when no frame
        is available."""
        raise NotImplementedError(f"{type(self).__name__} does not implement compose()")

    def push(self, api: C64Backend, buffers: ComposeBuffers) -> None:
        """Upload composed buffers via api.write_region. Only implemented
        when supports_compose is True; default raises."""
        raise NotImplementedError(f"{type(self).__name__} does not implement push()")

    def render(self, api: C64Backend, frame: np.ndarray):
        """Default render = compose + push for modes that support it.
        Modes without compose support override this directly."""
        if self.supports_compose:
            self.push(api, self.compose(frame))
            return
        raise NotImplementedError

    def cycle_style(self, api: C64Backend) -> str | None:
        """Rotate this display mode to its next visual style. Return the
        new style name, or None when the mode has no cyclable styles.

        Triggered by the SHIFT key (via the keyboard poller) and any
        future control-plane equivalent. Modes that implement this should
        invalidate the api delta cache so the next frame fully repaints
        with the new style — the cache is keyed by region, not by what's
        on screen, so a style change without invalidation can leave stale
        pixels for any region the new style happens to write the same
        bytes to. Default: no-op (return None)."""
        return None
