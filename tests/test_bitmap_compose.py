"""Regression guard for the bitmap-mode compose/push split.

HiresDisplayMode + MultiHiresDisplayMode were refactored from a single
render() into compose() (build bitmap/screen/color buffers + a text surface)
+ push() (host-DMA or REU bank-swap upload), so overlays can fold text into
the buffers before they go to the U64. With no overlay attached, the
production render path (_render_with_overlays, which takes the compose+push
branch for these modes) must still produce the expected writes.

This asserts STRUCTURE (which regions get written, with what lengths) +
DETERMINISM (same frame → identical bytes) + a hand-computable absolute case,
rather than pinning machine-specific pixel hashes: the percell quantization's
per-pixel argmin over near-tied palette distances diverges by a few cells
across numpy/BLAS builds, so exact pixel bytes aren't portable across CI
runners — only their structure and per-machine determinism are.
"""

# FakeAPI is a structural stand-in (not a nominal C64Backend) — fake at the
# boundary, same pattern as test_overlays.py / test_bitmap_overlays.py.
# pyright: reportArgumentType=false
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from _fakes import FakeAPI  # noqa: E402

from c64cast.hw.c64 import VIC_BANK_0, VIC_BANK_2  # noqa: E402
from c64cast.scenes.scenes import Scene, _render_with_overlays  # noqa: E402
from c64cast.video.modes import (  # noqa: E402
    BlankDisplayMode,
    DMCMDisplayMode,
    HiresDisplayMode,
    MCMDisplayMode,
    MultiHiresDisplayMode,
    PETSCIIDisplayMode,
    base,
)
from c64cast.video.modes_irq import (  # noqa: E402
    BANK_SWAP_IRQ_HANDLER_ADDR,
    FRAME_TRACKER_ADDR,
    FRAME_TRACKER_LEN,
    HOSTDMA_SWAP_IRQ_HANDLER,
    HOSTDMA_TRACKER_LEN,
    HOSTDMA_TRACKER_OFF_READY,
    MHIRES_FRAME_TRACKER_LEN,
    REU_VIDEO_BITMAP_BASE,
    REU_VIDEO_BITMAP_COLOR_BASE,
    REU_VIDEO_BITMAP_SCREEN_BASE,
)

BITMAP_ADDR = 0x2000
SCREEN_ADDR = 0x0400
COLOR_ADDR = 0xD800


def _frame() -> np.ndarray:
    """Deterministic synthetic BGR gradient (240x320)."""
    h, w = 240, 320
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    b = xx / w * 255
    g = yy / h * 255
    r = (xx + yy) / (h + w) * 255
    return np.clip(np.stack([b, g, r], axis=-1), 0, 255).astype(np.uint8)


def _render(mode, api, frame=None) -> None:
    scene = cast(Scene, SimpleNamespace(effects=[], clock_modulation=None))
    _render_with_overlays(mode, api, _frame() if frame is None else frame, [], 0.0, scene)


_HIRES = [("normal",), ("edges",), ("edges_inverted",)]
_MHIRES = [("percell",), ("cheap",), ("grayscale",)]


class FrameTargetSizeTest(unittest.TestCase):
    """`frame_target_size` is the single source of truth for both the compose
    resize AND the video decoder's downscale plan, so it must equal the size
    compose actually downscales to. This guards against the two drifting (a
    decode plan keyed off a stale target would under/over-decode)."""

    def test_hires_target_matches_compose(self):
        mode = HiresDisplayMode("normal")
        self.assertEqual(mode.frame_target_size, (320, 200))
        buffers = mode.compose(_frame())
        # 320×200 hires → 8000-byte bitmap (25 rows × 40 cells × 8 bytes).
        self.assertEqual(len(buffers["bitmap"]), 8000)

    def test_mhires_target_is_anamorphic(self):
        # Width 160 < height 200: the planner must honor the taller axis.
        self.assertEqual(MultiHiresDisplayMode("percell").frame_target_size, (160, 200))

    def test_blank_has_no_target(self):
        from c64cast.video.modes import BlankDisplayMode

        self.assertIsNone(BlankDisplayMode().frame_target_size)


class BitmapStructureTest(unittest.TestCase):
    """compose+push writes exactly the regions each mode owns, full-length."""

    def test_hires_writes_bitmap_and_screen_only(self):
        for args in _HIRES:
            with self.subTest(style=args[0]):
                mode = HiresDisplayMode(*args)
                api = FakeAPI()
                mode.setup(api)
                _render(mode, api)
                self.assertEqual(len(api.regions[BITMAP_ADDR]), 8000)
                self.assertEqual(len(api.regions[SCREEN_ADDR]), 1000)
                # hires carries color in the screen nibble — no $D800 write.
                self.assertNotIn(COLOR_ADDR, api.regions)

    def test_mhires_writes_bitmap_screen_color(self):
        for args in _MHIRES:
            with self.subTest(palette_mode=args[0]):
                mode = MultiHiresDisplayMode(*args)
                api = FakeAPI()
                mode.setup(api)
                _render(mode, api)
                self.assertEqual(len(api.regions[BITMAP_ADDR]), 8000)
                self.assertEqual(len(api.regions[SCREEN_ADDR]), 1000)
                self.assertEqual(len(api.regions[COLOR_ADDR]), 1000)


class BitmapEngageFlashTest(unittest.TestCase):
    """Single-buffer (non-REU) bring-up must clear BOTH the $2000 bitmap and
    screen RAM ($0400) BEFORE flipping $D011 into bitmap mode, so a bitmap scene
    doesn't flash a color ghost of the prior scene on engage. In hires a zeroed
    bitmap selects each cell's BG nibble from $0400 — stale $0400 would render a
    40×25 ghost; zeroing it forces solid black until the first frame repaints.

    The Hires/MultiHires display modes AND the waveform/midi voice scope all
    bring up the bitmap through the SAME shared primitive (modes.engage_bitmap_mode),
    so the invariant is asserted on both: the modes clear via write_memory_file
    (one-time bulk), the scope via write_region (delta-cached, relocatable bank).
    """

    def _ops_through_d011(self, mode) -> list[tuple]:
        api = FakeAPI()
        mode.setup(api)
        return api.ops

    def _assert_clears_before_bitmap_flip(self, ops, *, via_region: bool = False):
        def idx(pred):
            return next(i for i, op in enumerate(ops) if pred(op))

        if via_region:
            bitmap_zero = idx(
                lambda op: op[0] == "write_region" and op[1] == 0x2000 and set(op[2]) == {0}
            )
            screen_zero = idx(
                lambda op: op[0] == "write_region" and op[1] == 0x0400 and set(op[2]) == {0}
            )
        else:
            bitmap_zero = idx(
                lambda op: op[0] == "write_memory_file" and op[1] == "2000" and set(op[2]) == {0}
            )
            screen_zero = idx(
                lambda op: op[0] == "write_memory_file" and op[1] == "0400" and set(op[2]) == {0}
            )
        d011_flip = idx(lambda op: op[0] == "write_memory" and op[1] == "D011" and op[2] == "3b")
        self.assertLess(bitmap_zero, d011_flip, "bitmap zeroed after $D011 flip")
        self.assertLess(screen_zero, d011_flip, "screen RAM zeroed after $D011 flip")

    def test_hires_clears_bitmap_and_screen_before_flip(self):
        for args in _HIRES:
            with self.subTest(style=args[0]):
                self._assert_clears_before_bitmap_flip(
                    self._ops_through_d011(HiresDisplayMode(*args))
                )

    def test_mhires_clears_bitmap_and_screen_before_flip(self):
        for args in _MHIRES:
            with self.subTest(palette_mode=args[0]):
                self._assert_clears_before_bitmap_flip(
                    self._ops_through_d011(MultiHiresDisplayMode(*args))
                )

    def test_voice_scope_clears_bitmap_and_screen_before_flip(self):
        # The waveform/midi oscilloscope's _apply_vic_hires_bank shares the same
        # engage_bitmap_mode primitive but clears via the delta-cached
        # write_region path (it relocates the VIC bank), and used to clear AFTER
        # the $D011 flip. MidiScene is the simplest host (bank 0, no threads).
        from c64cast.sid.midi_scene import MidiScene

        api = FakeAPI()
        scene = MidiScene(api, None)
        scene._apply_vic_hires_bank()
        self._assert_clears_before_bitmap_flip(api.ops, via_region=True)

    def test_engage_primitive_configures_pointers_before_flip(self):
        # The unified primitive must write the sub-bank pointers ($D018/$D016)
        # BEFORE the $D011 flip, so bitmap mode reveals an already-configured
        # field; flip-first fetches the bitmap from a stale $D018 for one frame.
        from c64cast.video.modes import engage_bitmap_mode

        api = FakeAPI()
        engage_bitmap_mode(api, d011="3b", d018="18", d016="08")

        def idx(addr):
            return next(
                i for i, op in enumerate(api.ops) if op[0] == "write_memory" and op[1] == addr
            )

        self.assertLess(idx("D018"), idx("D011"), "$D018 set after the bitmap flip")
        self.assertLess(idx("D016"), idx("D011"), "$D016 set after the bitmap flip")

    def test_double_buffered_modes_clear_what_the_flip_shows(self):
        for name, cls, options in (
            ("hires", HiresDisplayMode, {"use_reu_staged": True}),
            ("hires", HiresDisplayMode, {"double_buffer": True}),
            ("mhires", MultiHiresDisplayMode, {"use_reu_staged": True}),
            ("mhires", MultiHiresDisplayMode, {"double_buffer": True}),
            ("dmcm", DMCMDisplayMode, {"use_reu_staged": True}),
            ("dmcm", DMCMDisplayMode, {"double_buffer": True}),
        ):
            with self.subTest(mode=name, **options):
                order = [op[1] for op in self._ops_through_d011(cls(**options))]
                flip = order.index("D011")
                for before in ("2000", "0400", "DD00"):
                    self.assertLess(order.index(before), flip, f"${before} after the flip")

    def test_the_screen_is_black_before_its_cells_are_zeroed(self):
        # A scene still in text mode draws a zeroed $0400 as a field of "@".
        api = FakeAPI()
        MultiHiresDisplayMode("percell").setup(api)
        order = [op[1] for op in api.ops]
        self.assertEqual(api.regs["D020"], (0, 0))
        self.assertEqual(api.mem_files["D800"], bytes(1000))
        self.assertLess(order.index("D020"), order.index("D800"))
        self.assertLess(order.index("D800"), order.index("0400"))

    def test_char_modes_go_black_over_a_bitmap_still_on_screen(self):
        # A cut runs no title card, so the bitmap is up until $D011: a space's
        # $20 draws it red there, and mcm's charset is a picture at $3000.
        for mode in (
            PETSCIIDisplayMode(),
            BlankDisplayMode(border=2, background=6),
            MCMDisplayMode(),
        ):
            with self.subTest(mode=mode.name):
                ops = self._ops_through_d011(mode)
                self.assertEqual(
                    ops[:3],
                    [
                        ("write_regs", "D020", (0, 0)),
                        ("write_memory_file", "D800", bytes(1000)),
                        ("write_memory_file", "0400", bytes(1000)),
                    ],
                )

    def test_a_relocated_bank_is_cleared_before_the_vic_looks_at_it(self):
        from c64cast.sid.midi_scene import MidiScene

        api = FakeAPI()
        scene = MidiScene(api, None)
        scene._screen_base, scene._bitmap_base, scene._dd00 = 0x8400, 0xA000, 0x95
        scene._apply_vic_hires_bank()
        bank = api.ops.index(("write_memory", "DD00", "95"))
        cleared = {op[1] for op in api.ops[:bank] if op[0] == "write_region"}
        self.assertLessEqual({0x8400, 0xA000}, cleared)


class BitmapDeterminismTest(unittest.TestCase):
    """Same frame through two fresh instances → identical bytes (catches state
    leakage / non-determinism in the compose path). Portable: compares two
    runs on the same machine, not against a pinned hash."""

    def _regions(self, cls, args) -> dict[int, bytes]:
        api = FakeAPI()
        mode = cls(*args)
        mode.setup(api)
        _render(mode, api)
        return dict(api.regions)

    def test_hires_deterministic(self):
        for args in _HIRES:
            with self.subTest(style=args[0]):
                self.assertEqual(
                    self._regions(HiresDisplayMode, args),
                    self._regions(HiresDisplayMode, args),
                )

    def test_mhires_deterministic(self):
        for args in _MHIRES:
            with self.subTest(palette_mode=args[0]):
                self.assertEqual(
                    self._regions(MultiHiresDisplayMode, args),
                    self._regions(MultiHiresDisplayMode, args),
                )

    def test_repeated_frame_stable(self):
        # A second identical frame on the same instance must not drift (the
        # EMA/hysteresis state converges to the same output for a static frame).
        for cls, args in [(HiresDisplayMode, a) for a in _HIRES] + [
            (MultiHiresDisplayMode, a) for a in _MHIRES
        ]:
            with self.subTest(mode=cls.__name__, args=args):
                api = FakeAPI()
                mode = cls(*args)
                mode.setup(api)
                _render(mode, api)
                first = dict(api.regions)
                _render(mode, api)
                self.assertEqual(dict(api.regions), first)


class BitmapAbsoluteCaseTest(unittest.TestCase):
    """Hand-computable, environment-independent: a solid-black frame in
    hires-edges has no Canny edges, so the bitmap is empty and every cell's
    screen nibble is FG=1 / BG=0."""

    def test_hires_edges_black_frame_is_blank(self):
        mode = HiresDisplayMode("edges")
        api = FakeAPI()
        mode.setup(api)
        black = np.zeros((240, 320, 3), dtype=np.uint8)
        _render(mode, api, black)
        self.assertEqual(api.regions[BITMAP_ADDR], bytes(8000))  # no edges set
        self.assertEqual(api.regions[SCREEN_ADDR], bytes([0x10] * 1000))  # (1<<4)|0
        self.assertEqual(api.regions[0xD020], bytes([0, 0]))  # border, bg0


class PercellFillerSafetyTest(unittest.TestCase):
    """percell must never emit a screen/color-RAM color the cell doesn't
    actually contain. The per-cell top-3 picker grabs the 3 highest counts;
    when a cell has fewer than 3 distinct non-bg0 colors (the common case —
    mostly-bg0 cells, and the norm under a small forced palette) the surplus
    slots used to hold arbitrary ZERO-count palette indices. Those leaked an
    out-of-palette color (e.g. green into a black/purple/blue cast) that the
    VIC briefly rendered during the non-atomic screen/color/bitmap write tear
    on a slow transport (TeensyROM serial). The fix pads absent slots with
    bg0, so screen/color RAM only ever carries genuinely-present colors."""

    def _compose_from_targets(self, targets: np.ndarray):
        """Drive _compose_percell with a distance matrix whose per-pixel argmin
        is exactly `targets` (32000,), clean-margin one-hot — no quantization
        ambiguity, so the present set is exactly set(targets)."""
        mode = MultiHiresDisplayMode("percell")
        d = np.full((32000, 16), 1e6, dtype=np.float32)
        d[np.arange(32000), targets] = 0.0
        flat = np.zeros((32000, 3), dtype=np.float32)  # unused: dither_method="none"
        return mode._compose_percell(d, flat)

    def test_no_color_outside_present_set(self):
        # Mostly black (index 0) with a few accent pixels from a 4-color cast
        # {0,4,6,14}: every other cell is all-black, the case that produced garbage
        # fillers. The accents are spread across distinct cells.
        targets = np.zeros(32000, dtype=np.int64)
        targets[10] = 4  # purple
        targets[8000] = 6  # blue
        targets[16000] = 14  # light blue
        targets[24000] = 4
        present = {0, 4, 6, 14}

        _bitmap, screen, color, bg0, _b = self._compose_from_targets(targets)
        self.assertEqual(bg0, 0)  # black dominates
        seen = (
            set(np.asarray(screen) >> 4) | set(np.asarray(screen) & 0x0F) | set(np.asarray(color))
        )
        self.assertTrue(
            seen <= present,
            f"screen/color RAM carried colors outside the present set: {sorted(seen - present)}",
        )

    def test_all_bg0_cell_is_solid(self):
        # A wholly-black frame: every cell must collapse to solid bg0 in both
        # screen nibbles and color RAM (the letterboxed-edge case that flashed as
        # a "border"; pre-fix the fillers were random indices).
        _bitmap, screen, color, bg0, _b = self._compose_from_targets(
            np.zeros(32000, dtype=np.int64)
        )
        self.assertEqual(bg0, 0)
        self.assertEqual(set(np.asarray(screen)), {0})
        self.assertEqual(set(np.asarray(color)), {0})


class PercellBg0HysteresisTest(unittest.TestCase):
    """bg0 (the %00 color written to $D021) must not strobe when two colors
    are near-tied for most-populated — otherwise the background + the pillarbox
    bars flash a different color every frame, very visible on the TR's slow,
    non-atomic transport. bg0 stays sticky until a *sustained* dominant shift
    clears the relative margin; see modes.BG0_HYSTERESIS_MARGIN."""

    def _bg0(self, mode: MultiHiresDisplayMode, targets: np.ndarray) -> int:
        """Run one percell frame whose per-pixel argmin is exactly `targets`
        and return the chosen bg0. Reuses `mode` so EMA + sticky bg0 persist."""
        d = np.full((32000, 16), 1e6, dtype=np.float32)
        d[np.arange(32000), targets] = 0.0
        flat = np.zeros((32000, 3), dtype=np.float32)  # unused: dither_method="none"
        return mode._compose_percell(d, flat)[3]

    @staticmethod
    def _split(n_black: int, fill: int) -> np.ndarray:
        t = np.full(32000, fill, dtype=np.int64)
        t[:n_black] = 0
        return t

    def test_slight_majority_does_not_flip_bg0(self):
        mode = MultiHiresDisplayMode("percell")
        self.assertEqual(self._bg0(mode, np.zeros(32000, dtype=np.int64)), 0)
        # Blue (6) now holds a slight, sustained majority (17000 vs 15000):
        # 17000/15000 ~ 1.13 < 1 + BG0_HYSTERESIS_MARGIN (1.25), so bg0 must stay
        # black rather than strobe $D021 the instant blue edges past.
        slight = self._split(15000, 6)
        for _ in range(15):
            self.assertEqual(self._bg0(mode, slight), 0)

    def test_a_revisited_scene_starts_from_its_own_first_frame(self):
        """A looping playlist sets the same mode up again; the last lap's
        dominant color must not hold $D021 over the new lap's opening frames."""
        mode = MultiHiresDisplayMode("percell")
        mode.setup(FakeAPI())
        for _ in range(10):
            self._bg0(mode, np.zeros(32000, dtype=np.int64))
        mode.setup(FakeAPI())
        self.assertEqual(self._bg0(mode, np.full(32000, 6, dtype=np.int64)), 6)

    def test_sustained_dominant_change_flips_bg0(self):
        mode = MultiHiresDisplayMode("percell")
        self.assertEqual(self._bg0(mode, np.zeros(32000, dtype=np.int64)), 0)
        # An overwhelming, sustained color change must still move bg0: this damps
        # jitter, not real cuts.
        all_blue = np.full(32000, 6, dtype=np.int64)
        seen = [self._bg0(mode, all_blue) for _ in range(6)]
        self.assertEqual(seen[-1], 6, f"bg0 never tracked the sustained change: {seen}")


class PercellHysteresisReleaseTest(unittest.TestCase):
    """On the C64-Wiki table, cyan sits closer to white than the video hysteresis bonus, so
    an uncapped hold kept a brightening face cyan for the whole shot."""

    def setUp(self):
        from c64cast.video import palette

        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.mode = MultiHiresDisplayMode(
            "percell",
            dither_method="none",
            cell_strategy="frequency",
            motion_smoothing=0.3,
            perceptual=True,
        )
        self.distances = self.mode._shaped_distances(None)
        self.release = base.hysteresis_release_gaps(
            self.distances(palette.C64_PALETTE_BGR.astype(np.float32))
        )

    def _compose(self, cell_colors: list[int]) -> None:
        """One frame whose every cell holds `cell_colors` (32 palette indices,
        in cell pixel order), fed as those exact palette colors."""
        from c64cast.video import palette

        cells = np.tile(np.array(cell_colors), (1000, 1))
        order = cells.reshape(25, 40, 8, 4).transpose(0, 2, 1, 3).reshape(32000)
        flat = palette.C64_PALETTE_BGR[order].astype(np.float32)
        self.mode._compose_percell(self.distances(flat), flat, None, self.release)

    def test_a_pixel_held_on_cyan_takes_white_once_the_input_is_white(self):
        self._compose([3] * 32)
        self._compose([1] * 32)
        last = self.mode._last_quantized
        assert last is not None
        self.assertTrue(np.all(last == 1), f"still held: {np.unique(last)}")

    def test_a_code_held_on_cyan_takes_white_within_an_unchanged_cell(self):
        self._compose([0] * 12 + [3] * 10 + [1] * 10)
        cand = self.mode._last_cand
        self._compose([0] * 12 + [1] * 20)
        assert cand is not None and self.mode._last_cand is not None
        self.assertTrue(np.array_equal(cand, self.mode._last_cand), "the cell's colors changed")
        cells = self.mode._last_codes
        assert cells is not None
        white_slot = list(cand[0]).index(1)
        self.assertTrue(np.all(cells[:, 12:] == white_slot), f"codes: {np.unique(cells[:, 12:])}")

    def test_compose_releases_a_frame_held_on_cyan(self):
        from c64cast.video import palette

        for color in (3, 1):
            frame = np.zeros((200, 320, 3), dtype=np.uint8)
            frame[:] = palette.C64_PALETTE_BGR[color]
            self.mode.compose(frame)
        last = self.mode._last_quantized
        assert last is not None
        self.assertTrue(np.all(last == 1), f"still held: {np.unique(last)}")


class FlatStickinessTest(unittest.TestCase):
    """[color].flat_stickiness: a flat area holds a pixel's pick and code by
    four times the hysteresis bonus, an edge by the bonus alone, and the
    release cap bounds both."""

    # On the C64-Wiki table this sits 925 closer to light blue (14) than to
    # blue (6): past the 500 bonus, short of 4 × 500, and well inside the
    # 5609 release cap between the two.
    NEAR_LIGHT_BLUE = (221.0, 82.0, 0.0)
    FLAT = 1.0 + 3.0

    def setUp(self):
        from c64cast.video import palette

        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.mode = MultiHiresDisplayMode(
            "percell",
            dither_method="none",
            cell_strategy="frequency",
            motion_smoothing=0.3,
            perceptual=True,
        )
        self.distances = self.mode._shaped_distances(None)
        self.release = base.hysteresis_release_gaps(
            self.distances(palette.C64_PALETTE_BGR.astype(np.float32))
        )

    def _compose(self, cell_pixels: list, stickiness: np.ndarray | None) -> None:
        """One frame whose every cell holds `cell_pixels` (32 BGR triples or
        palette indices, in cell pixel order)."""
        from c64cast.video import palette

        bgr = np.array(
            [palette.C64_PALETTE_BGR[p] if isinstance(p, int) else p for p in cell_pixels],
            dtype=np.float32,
        )
        flat = (
            np.tile(bgr, (1000, 1, 1))
            .reshape(25, 40, 8, 4, 3)
            .transpose(0, 2, 1, 3, 4)
            .reshape(32000, 3)
        )
        self.mode._compose_percell(self.distances(flat), flat, None, self.release, stickiness)

    def _picks_after_drift(self, stickiness: np.ndarray | None) -> np.ndarray:
        self._compose([6] * 32, stickiness)
        self._compose([self.NEAR_LIGHT_BLUE] * 32, stickiness)
        assert self.mode._last_quantized is not None
        return self.mode._last_quantized

    def test_a_flat_area_holds_a_pick_the_plain_bonus_releases(self):
        held = self._picks_after_drift(np.full((200, 160), self.FLAT, dtype=np.float32))
        self.assertTrue(np.all(held == 6), f"released: {np.unique(held)}")

    def test_without_stickiness_the_same_drift_releases(self):
        released = self._picks_after_drift(None)
        self.assertTrue(np.all(released == 14), f"held: {np.unique(released)}")

    def test_an_edge_holds_only_by_the_plain_bonus(self):
        released = self._picks_after_drift(np.ones((200, 160), dtype=np.float32))
        self.assertTrue(np.all(released == 14), f"held: {np.unique(released)}")

    def test_the_release_cap_still_bounds_a_flat_hold(self):
        flat = np.full((200, 160), self.FLAT, dtype=np.float32)
        self._compose([3] * 32, flat)
        self._compose([1] * 32, flat)
        last = self.mode._last_quantized
        assert last is not None
        self.assertTrue(np.all(last == 1), f"still held on cyan: {np.unique(last)}")

    def test_a_cell_holds_its_codes_by_its_own_pixels_stickiness(self):
        stickiness = np.ones((200, 160), dtype=np.float32)
        stickiness[:, :80] = self.FLAT
        self._compose([0] * 12 + [6] * 10 + [14] * 10, stickiness)
        cand = self.mode._last_cand
        self._compose([0] * 12 + [self.NEAR_LIGHT_BLUE] * 10 + [14] * 10, stickiness)
        codes = self.mode._last_codes
        assert cand is not None and codes is not None
        left = (np.arange(1000) % 40) < 20
        blue_slot = list(cand[0]).index(6)
        self.assertTrue(
            np.all(codes[left, 12:22] == blue_slot), f"left codes: {np.unique(codes[left, 12:22])}"
        )
        self.assertFalse(np.any(codes[~left, 12:22] == blue_slot), "an edge cell held blue")

    def test_flatness_is_one_on_a_flat_frame_and_zero_on_a_hard_edge(self):
        from c64cast.video.modes.mhires import _flatness

        flat = np.full((200, 160, 3), 120.0, dtype=np.float32)
        np.testing.assert_allclose(_flatness(flat), 1.0)
        step = flat.copy()
        step[:, 80:] = 250.0
        g = _flatness(step)
        self.assertEqual(float(g[:, 78:82].max()), 0.0)
        np.testing.assert_allclose(g[:, :60], 1.0)


class FlatStickinessWiringTest(unittest.TestCase):
    """compose() hands `_compose_percell` the stickiness only when the knob is
    on."""

    def _stickiness_seen(self, **kwargs) -> list:
        from unittest import mock

        mode = MultiHiresDisplayMode(dither_method="none", **kwargs)
        seen: list = []
        real = mode._compose_percell

        def spy(d, flat, table=None, release=None, stickiness=None):
            seen.append(stickiness)
            return real(d, flat, table, release, stickiness)

        with mock.patch.object(mode, "_compose_percell", side_effect=spy):
            mode.compose(np.full((200, 320, 3), 120, dtype=np.uint8))
        return seen

    def test_a_flat_frame_gets_the_full_gain_everywhere(self):
        (stickiness,) = self._stickiness_seen()
        assert stickiness is not None
        self.assertEqual(stickiness.shape, (200, 160))
        np.testing.assert_allclose(stickiness, 4.0)

    def test_the_knob_off_passes_none(self):
        seen = self._stickiness_seen(flat_stickiness=False)
        self.assertEqual(len(seen), 1)
        self.assertIsNone(seen[0])


class BitmapREUStructureTest(unittest.TestCase):
    """REU bank-swap push stages the right REU regions + a frame tracker."""

    def test_hires_reu_staging(self):
        mode = HiresDisplayMode("normal", use_reu_staged=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        staged = dict(api.socket_dma.reuwrites)
        self.assertEqual(len(staged[REU_VIDEO_BITMAP_BASE]), 8000)
        self.assertEqual(len(staged[REU_VIDEO_BITMAP_SCREEN_BASE]), 1000)
        self.assertNotIn(REU_VIDEO_BITMAP_COLOR_BASE, staged)  # hires has no color RAM
        self.assertEqual(len(api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]), FRAME_TRACKER_LEN)

    def test_mhires_reu_staging(self):
        mode = MultiHiresDisplayMode("percell", use_reu_staged=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        staged = dict(api.socket_dma.reuwrites)
        self.assertEqual(len(staged[REU_VIDEO_BITMAP_BASE]), 8000)
        self.assertEqual(len(staged[REU_VIDEO_BITMAP_SCREEN_BASE]), 1000)
        self.assertEqual(len(staged[REU_VIDEO_BITMAP_COLOR_BASE]), 1000)
        self.assertEqual(len(api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]), MHIRES_FRAME_TRACKER_LEN)


class BitmapHostDmaDoubleBufferTest(unittest.TestCase):
    """Host-DMA double-buffer (no-REU backends, e.g. TeensyROM): setup installs
    the minimal vblank swap IRQ + zeroes both VIC banks; push writes the
    OFF-screen bank (per-bank delta) + arms a 3-byte ready tracker with NO REU;
    teardown restores the kernal IRQ vector + bank 0."""

    def test_setup_installs_handler_and_zeroes_both_banks(self):
        mode = MultiHiresDisplayMode("percell", double_buffer=True)
        api = FakeAPI()
        mode.setup(api)
        # Minimal handler uploaded at $C500 and $0314 hooked to it.
        self.assertEqual(
            api.mem_files[f"{BANK_SWAP_IRQ_HANDLER_ADDR:04X}"], HOSTDMA_SWAP_IRQ_HANDLER
        )
        self.assertEqual(
            api.regs["0314"],
            (BANK_SWAP_IRQ_HANDLER_ADDR & 0xFF, (BANK_SWAP_IRQ_HANDLER_ADDR >> 8) & 0xFF),
        )
        # Both banks' bitmap+screen pre-zeroed; VIC pinned to bank 0 ($DD00=$97).
        self.assertEqual(api.mem_files[f"{VIC_BANK_0.BITMAP:04X}"], bytes(8000))
        self.assertEqual(api.mem_files[f"{VIC_BANK_2.BITMAP:04X}"], bytes(8000))
        self.assertEqual(api.memories["DD00"], "97")

    def test_mhires_push_writes_offscreen_bank_and_arms_tracker(self):
        mode = MultiHiresDisplayMode("percell", double_buffer=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        # First frame stages the OFF-screen bank (bank 2), leaving the visible
        # bank 0 untouched by the per-frame push.
        self.assertEqual(len(api.regions[VIC_BANK_2.BITMAP]), 8000)
        self.assertEqual(len(api.regions[VIC_BANK_2.SCREEN]), 1000)
        self.assertEqual(len(api.regions[COLOR_ADDR]), 1000)  # shared $D800
        self.assertNotIn(VIC_BANK_0.BITMAP, api.regions)
        self.assertEqual(dict(api.socket_dma.reuwrites), {})
        # 3-byte tracker armed (ready = 1); displayed bank toggled to bank 2.
        tracker = api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]
        self.assertEqual(len(tracker), HOSTDMA_TRACKER_LEN)
        self.assertEqual(tracker[HOSTDMA_TRACKER_OFF_READY], 1)
        self.assertEqual(mode._displayed_bank, 1)

    def test_hires_push_offscreen_bank_no_color_ram(self):
        mode = HiresDisplayMode("normal", double_buffer=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        self.assertEqual(len(api.regions[VIC_BANK_2.BITMAP]), 8000)
        self.assertEqual(len(api.regions[VIC_BANK_2.SCREEN]), 1000)
        self.assertNotIn(COLOR_ADDR, api.regions)  # hires carries color in screen nibbles
        tracker = api.mem_files[f"{FRAME_TRACKER_ADDR:04X}"]
        self.assertEqual(len(tracker), HOSTDMA_TRACKER_LEN)
        self.assertEqual(tracker[HOSTDMA_TRACKER_OFF_READY], 1)

    def test_second_frame_targets_other_bank(self):
        # Alternation: frame 1 → bank 2, frame 2 → bank 0 (each bank diffs
        # against its own prior content via its own region id).
        mode = MultiHiresDisplayMode("percell", double_buffer=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        self.assertEqual(mode._displayed_bank, 1)
        _render(mode, api)
        self.assertEqual(mode._displayed_bank, 0)
        self.assertIn(VIC_BANK_0.BITMAP, api.regions)  # bank 0 written on frame 2

    def test_teardown_restores_kernal_vector(self):
        mode = MultiHiresDisplayMode("percell", double_buffer=True)
        api = FakeAPI()
        mode.setup(api)
        _render(mode, api)
        mode.teardown(api)
        # $0314 → kernal $EA31 (lo=$31, hi=$EA); $DD00 → bank 0.
        self.assertEqual(api.regs["0314"], (0x31, 0xEA))
        self.assertEqual(api.memories["DD00"], "97")


if __name__ == "__main__":
    unittest.main()
