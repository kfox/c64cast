"""Temporal color blending ([color].flicker_tolerance).

Three layers: the blend-pair vocabulary in video/flicker.py, the dispatcher
that alternates the pages (verified by executing it, not just comparing bytes),
and the compose/push wiring that produces and uploads a second screen page.
"""

# FakeAPI is a structural stand-in (not a nominal C64Backend) — fake at the
# boundary, same pattern as test_bitmap_compose.py.
# pyright: reportArgumentType=false
from __future__ import annotations

import collections
import itertools
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from _fakes import FakeAPI, quiet_logging  # noqa: E402

from c64cast.app.scene_factory import resolve_flicker_tolerance  # noqa: E402
from c64cast.hw.backend import C64Backend, HardwareProfile  # noqa: E402
from c64cast.hw.c64 import (  # noqa: E402
    CIA2,
    D018_HIRES_PAGE_A,
    D018_HIRES_PAGE_B,
    KERNAL,
    RASTER_VBLANK_LINE,
    REU,
    VIC,
    VIC_BANK_0,
    VIC_BANK_2,
)
from c64cast.video import flicker, modes_irq, palette  # noqa: E402
from c64cast.video.flicker import FLICKER_TOLERANCES  # noqa: E402
from c64cast.video.framebuffer import Framebuffer  # noqa: E402
from c64cast.video.modes.base import (  # noqa: E402
    ERROR_MIN_HYSTERESIS_MARGIN,
    FlickerComposeBuffers,
    MHiresFlickerComposeBuffers,
    pick_cell_colors,
)
from c64cast.video.modes.hires import HiresDisplayMode  # noqa: E402
from c64cast.video.modes.mhires import MultiHiresDisplayMode, _solid_last  # noqa: E402
from c64cast.video.modes_irq import (  # noqa: E402
    BANK_SWAP_IRQ_HANDLER_ADDR,
    DD00_BANK_0,
    REU_VIDEO_BITMAP_SCREEN_BASE,
    bank_swap_irq_handler,
)
from scripts.diags.render_offline import RenderBackend  # noqa: E402


def gradient(c0=(136, 0, 0), c1=(238, 238, 119)) -> np.ndarray:
    """A chromatic ramp — the content blending is actually for. Textured frames
    barely engage it, because spatial dither already covers them."""
    t = np.linspace(0, 1, 320, dtype=np.float32)[None, :, None]
    img = np.array(c0, np.float32) * (1 - t) + np.array(c1, np.float32) * t
    return np.clip(np.broadcast_to(img, (200, 320, 3)), 0, 255).astype(np.uint8)


DEFAULT_LUMA_DELTA = 0.075

# From the raster IRQ's line to the first badline of a PAL field.
_LINES_IN_VBLANK = 312 - RASTER_VBLANK_LINE + 51

# Structural cases just need a populated table; the tier is the point only
# where a test says so.
ALL_TIERS = "visible"


class BlendTableTest(unittest.TestCase):
    def setUp(self):
        # Several cases below swap the palette to check the rule follows it.
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))

    def test_pair_yield_at_each_tier(self):
        # The numbers each tolerance rests on, against the VIC-II rendering that
        # is the process palette here. A change to the middle columns is a change
        # to how much scored flicker the setting admits.
        for cap, clean, subtle, visible in (
            (0.05, 3, 6, 9),
            (DEFAULT_LUMA_DELTA, 3, 8, 12),
            (0.10, 3, 9, 14),
        ):
            with self.subTest(cap=cap):
                counts = {t: len(flicker.blend_pairs(cap, tolerance=t)) for t in FLICKER_TOLERANCES}
                self.assertEqual(
                    counts, {"off": 0, "clean": clean, "subtle": subtle, "visible": visible}
                )

    def test_the_table_is_the_scoring_run_as_recorded(self):
        """The tiers are data, so the assertion is that they still say what the
        sitting said — 33 pairs in the distribution it produced."""
        counts = collections.Counter(flicker.SCORED_FLICKER.values())
        self.assertEqual(
            {t: counts[t] for t in flicker.FLICKER_TIERS},
            {"none": 1, "verymild": 7, "mild": 6, "moderate": 9, "intense": 10},
        )
        self.assertTrue(all(a < b for a, b in flicker.SCORED_FLICKER), "keys must be ordered")

    def test_an_unscored_pair_is_never_admitted(self):
        """The VIC-II rendering brings pairs under the clamp that the Ultimate
        64 sitting never had to judge, Cyan+Yellow among them — which ΔY
        refused there and which the docstring calls as violent as anything on
        the chart. Nothing unscored may ride in on a palette swap."""
        for tolerance in (t for t in FLICKER_TOLERANCES if t != "off"):
            for pair in flicker.blend_pairs(
                flicker.FLASH_CRITERION_LUMA_DELTA, tolerance=tolerance
            ):
                self.assertIsNotNone(flicker.pair_flicker_tier(*pair), f"{pair} unscored")
        self.assertLessEqual(flicker.pair_luma_delta(3, 7), flicker.FLASH_CRITERION_LUMA_DELTA)
        self.assertIsNone(flicker.pair_flicker_tier(3, 7))
        self.assertNotIn(
            (3, 7), flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance=ALL_TIERS)
        )

    def test_an_unknown_tolerance_raises_rather_than_disabling_blending(self):
        """It returned [] for anything unrecognized, which is indistinguishable
        from "off" — a typo turned the feature off instead of failing."""
        with self.assertRaises(ValueError):
            flicker.blend_pairs(DEFAULT_LUMA_DELTA, tolerance="strobe")

    def test_off_admits_nothing(self):
        self.assertEqual(
            flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance="off"), []
        )
        self.assertEqual(flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="off").size, 16)

    def test_each_tier_contains_the_quieter_ones(self):
        """A tolerance is a cut down an ordered scale, so loosening it may only
        add — otherwise raising it could silently drop a pair already in use."""
        previous: set[tuple[int, int]] = set()
        for tolerance in FLICKER_TOLERANCES:
            current = set(
                flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance=tolerance)
            )
            with self.subTest(tolerance=tolerance):
                self.assertLessEqual(previous, current)
            previous = current

    def test_the_luma_cap_only_ever_removes_pairs(self):
        for cap in (0.05, DEFAULT_LUMA_DELTA, 0.10):
            self.assertLessEqual(
                set(flicker.blend_pairs(cap, tolerance=ALL_TIERS)),
                set(flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance=ALL_TIERS)),
            )

    def test_the_two_settings_get_separate_cache_entries(self):
        strict = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="clean")
        loose = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        self.assertEqual(strict.tolerance, "clean")
        self.assertEqual(loose.tolerance, ALL_TIERS)
        self.assertLess(strict.size, loose.size)
        self.assertIs(strict, flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="clean"))

    def test_the_luma_cap_advises_rather_than_refuses(self):
        """It used to clamp to the flash criterion, which put a computed number
        above a pair a human had looked at and accepted. On the VIC-II rendering
        that withheld five of the eight pairs scored as fusing cleanly."""
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        capped = flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance="clean")
        wide = flicker.blend_pairs(1.0, tolerance="clean")
        self.assertLess(len(capped), len(wide))
        self.assertLessEqual(set(capped), set(wide))

    def test_a_wide_cap_still_cannot_reach_an_unscored_pair(self):
        """Removing the clamp must not turn the cap into a way in for pairs
        nobody has judged — the tier table is what bounds admission."""
        for pair in flicker.blend_pairs(1.0, tolerance=ALL_TIERS):
            self.assertIsNotNone(flicker.pair_flicker_tier(*pair))

    def test_no_tolerance_admits_the_intense_tier(self):
        """Scored and kept as a record, but offered by no setting: measured
        against the plain palette they reconstruct no better than the tier
        below, so a setting for them would trade flicker for nothing."""
        intense = {p for p, t in flicker.SCORED_FLICKER.items() if t == "intense"}
        self.assertTrue(intense)
        for tolerance in FLICKER_TOLERANCES:
            admitted = set(flicker.blend_pairs(1.0, tolerance=tolerance))
            self.assertFalse(admitted & intense, f"{tolerance} admitted an intense pair")

    def test_every_eligible_pair_respects_the_cap(self):
        for cap in (0.05, DEFAULT_LUMA_DELTA, 0.10):
            for a, b in flicker.blend_pairs(cap, tolerance=ALL_TIERS):
                self.assertLessEqual(flicker.pair_luma_delta(a, b), cap)

    def test_the_dark_end_is_eligible(self):
        """The regression that retired Michelson contrast: a ratio divides by
        the pair's own brightness, so black against anything scored 1.0 and the
        darkest pairs — which fuse best of all — could never qualify."""
        pairs = set(flicker.blend_pairs(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS))
        black = sorted(b for a, b in pairs if a == 0)
        self.assertTrue(black, "no pair with black is eligible")
        for other in black:
            self.assertLess(flicker.pair_luma_delta(0, other), DEFAULT_LUMA_DELTA)

    def test_a_solid_is_the_pair_c_c(self):
        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        for i in range(16):
            self.assertEqual(tuple(table.pairs[i]), (i, i))

    def test_solids_round_trip_exactly(self):
        """Fusing a color with itself must return that color, or the linear
        round-trip is lossy and every solid drifts."""
        from c64cast.video.palette import C64_PALETTE_BGR

        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        np.testing.assert_allclose(table.bgr[:16], C64_PALETTE_BGR, atol=1e-3)

    def test_fusion_is_linear_light_not_srgb(self):
        """Black + white fuses to sRGB ~188, not the ~128 an encoded-space
        average would give — the eye integrates emitted light."""
        mid = flicker.fuse(0, 1)
        self.assertTrue(np.all(mid > 180), f"too dark, looks like an sRGB average: {mid}")

    def test_blends_are_distinct_from_every_solid(self):
        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        for entry in range(16, table.size):
            gain = np.min(
                np.linalg.norm(
                    palette._bgr_to_lab(table.bgr[:16])
                    - palette._bgr_to_lab(table.bgr[entry : entry + 1]),
                    axis=1,
                )
            )
            self.assertGreaterEqual(float(gain), flicker.MIN_BLEND_LAB_GAIN)

    def test_quantizing_the_pure_palette_returns_the_solids(self):
        from c64cast.video.palette import C64_PALETTE_BGR

        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        idx = flicker.quantize_flat_blend(C64_PALETTE_BGR, table, perceptual=True)
        np.testing.assert_array_equal(idx, np.arange(16))


class ScoringPairsTest(unittest.TestCase):
    """[color].flicker_score_pairs — the escape hatch the scoring grid needs.

    Filtering by tier is right for playback and wrong for the tool that produces
    the tiers: a pair scored `intense` is in no blend table, so without this it
    could never be rendered to be re-judged and a wrong tier would be permanent.
    """

    def setUp(self):
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")

    def test_it_reaches_a_pair_no_tolerance_admits(self):
        loud = (6, 8)  # Blue + Orange, scored intense
        self.assertEqual(flicker.pair_flicker_tier(*loud), "intense")
        for tolerance in FLICKER_TOLERANCES:
            self.assertNotIn(loud, flicker.blend_pairs(1.0, tolerance=tolerance))
        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="clean", score_pairs=[loud])
        self.assertEqual([tuple(p) for p in table.pairs[16:]], [loud])
        self.assertTrue(table.scoring)

    def test_it_ignores_the_luma_cap_too(self):
        """Black+White is the widest ΔY there is. The cap only warns now, but
        the scoring path must not be subject to it at all."""
        table = flicker.build_blend_table(0.001, tolerance="clean", score_pairs=[(0, 1)])
        self.assertEqual([tuple(p) for p in table.pairs[16:]], [(0, 1)])
        self.assertGreater(flicker.pair_luma_delta(0, 1), flicker.FLASH_CRITERION_LUMA_DELTA)

    def test_it_cannot_switch_blending_on_by_itself(self):
        """Otherwise a stray diagnostic key in a config would start alternating
        the screen with no tolerance ever having been set."""
        mode = HiresDisplayMode("normal", flicker_score_pairs=["Blue+Orange"])
        self.assertIsNone(mode._blend_table)
        mode = HiresDisplayMode(
            "normal", flicker_tolerance="clean", flicker_score_pairs=["Blue+Orange"]
        )
        self.assertIsNotNone(mode._blend_table)

    def test_specs_take_names_or_indices_and_normalize(self):
        self.assertEqual(flicker.parse_scoring_pairs(["Blue+Brown"]), [(6, 9)])
        self.assertEqual(flicker.parse_scoring_pairs(["9+6"]), [(6, 9)])
        self.assertEqual(flicker.parse_scoring_pairs([" orange + blue "]), [(6, 8)])
        self.assertEqual(flicker.parse_scoring_pairs(["6+9", "Blue+Brown"]), [(6, 9)])

    def test_a_malformed_spec_raises(self):
        for bad in ("bogus", "6", "6+9+11", "6+6", "6+nosuchcolor"):
            with self.subTest(spec=bad), self.assertRaises(ValueError):
                flicker.parse_scoring_pairs([bad])

    def test_a_scoring_table_does_not_collide_with_a_normal_one(self):
        plain = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="clean")
        scored = flicker.build_blend_table(
            DEFAULT_LUMA_DELTA, tolerance="clean", score_pairs=[(6, 8)]
        )
        self.assertIsNot(plain, scored)
        self.assertFalse(plain.scoring)
        self.assertIs(plain, flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance="clean"))


class ObservedFlickerTest(unittest.TestCase):
    """What the display actually did, and which rule accounts for it.

    Two rules were fitted here and both were refuted by a run they had not seen:
    a ΔY threshold (six flat bands, then r=+0.26 over the full set) and a warmth
    axis (four colors, then r=+0.32). The cases kept here are the ones that
    discriminate, not the ones any rule would get right."""

    # (pair, flickered) as scored by eye on a 1702 driven by an Ultimate 64.
    OBSERVED = (
        ((12, 14), True),  # Medium Gray + Light Blue — ΔY 0.0002, the smallest possible
        ((0, 11), False),  # Black + Dark Gray — ΔY 0.0685, near the top of the range
        ((6, 9), False),  # Blue + Brown
        ((6, 8), True),  # Blue + Orange — Δchroma within 0.2 of Blue + Brown
    )

    def setUp(self):
        # set_host_palette is process-wide, so put it back or every other color
        # test in the suite inherits this one's table.
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")

    def test_no_luma_threshold_can_classify_these(self):
        """The refutation, held in code so the ΔY rule cannot quietly come back:
        a flickering pair sits below a solid one, so no cut on ΔY separates
        them and no default is the 'right' one."""
        flickered = flicker.pair_luma_delta(12, 14)
        solid = flicker.pair_luma_delta(0, 11)
        self.assertLess(flickered, solid)

    def test_no_chroma_distance_can_classify_these_either(self):
        """Blue+Brown and Blue+Orange differ by 0.2 counts in Δchroma and by the
        whole scale, none against intense — so a chroma distance cannot split
        them any more than ΔY can."""
        lab = flicker._PALETTE_LAB
        import numpy as _np

        quiet = float(_np.linalg.norm(lab[6][1:] - lab[9][1:]))
        loud = float(_np.linalg.norm(lab[6][1:] - lab[8][1:]))
        self.assertLess(abs(quiet - loud), 1.0)
        self.assertEqual(flicker.pair_flicker_tier(6, 9), "none")
        self.assertEqual(flicker.pair_flicker_tier(6, 8), "intense")

    def test_warm_against_warm_is_what_retired_the_warmth_rule(self):
        """The warmth cap excluded Red, Purple and Orange wherever they appeared.
        Paired with each other they are among the steadiest pairs scored, so the
        rule was dropping the quiet end of its own evidence."""
        clean = set(flicker.blend_pairs(flicker.FLASH_CRITERION_LUMA_DELTA, tolerance="clean"))
        for pair in ((2, 4), (2, 8), (4, 8)):
            self.assertIn(pair, clean)

    def test_a_mildly_flickering_pair_needs_the_tier_above_clean(self):
        """Medium Gray + Light Blue has the smallest ΔY the palette offers and
        was still scored mild, so no luma cut reaches it — only the tier does."""
        cap = flicker.FLASH_CRITERION_LUMA_DELTA
        self.assertEqual(flicker.pair_flicker_tier(12, 14), "mild")
        self.assertNotIn((12, 14), flicker.blend_pairs(cap, tolerance="clean"))
        self.assertIn((12, 14), flicker.blend_pairs(cap, tolerance="subtle"))

    def test_the_advisory_thresholds_sit_under_the_flash_criterion(self):
        """Both thresholds come from photosensitivity guidance, which is the one
        justification for a luma limit here that survived."""
        self.assertLess(flicker.FLASH_CRITERION_LUMA_DELTA, 0.20)
        self.assertLess(flicker.WARN_LUMA_DELTA, flicker.FLASH_CRITERION_LUMA_DELTA)


class FlickerFollowsPaletteTest(unittest.TestCase):
    """The flicker module keeps its own linear-light and Lab tables, and its
    eligible-pair set is a statement about emitted luminance — so it has to
    follow a host-palette swap or it will admit pairs that flicker on this
    machine."""

    def setUp(self):
        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))

    def test_luminance_table_follows(self):
        before = flicker._PALETTE_Y.copy()
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        self.assertFalse(np.array_equal(before, flicker._PALETTE_Y))

    def test_the_blend_table_cache_is_dropped(self):
        before = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        after = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        self.assertIsNot(before, after)

    def test_the_eligible_pair_set_changes(self):
        """Not a rescaling — a different machine has a different answer about
        which two colors fuse, which is why this cannot be computed once."""
        # Over the full capped set, not the warm-excluded one: the exclusion
        # removes the same four colors on every machine, so filtering first
        # would measure only how much of the disagreement it deleted.
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        wiki = set(flicker.blend_pairs(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS))
        palette.set_host_palette(palette.U64_PALETTE_BGR, name="u64")
        u64 = set(flicker.blend_pairs(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS))
        self.assertNotEqual(wiki, u64)
        self.assertLess(len(wiki & u64), min(len(wiki), len(u64)))


_LONG = HardwareProfile(name="Long", family="fake")
_SHORT = replace(_LONG, name="Short", reu_short_chunks=True)
_LOSSY = replace(_SHORT, name="Lossy", reu_register_writes_unreliable=True)

_CYCLES_PER_LINE = 63
_LINES = 312
_FIELD = _CYCLES_PER_LINE * _LINES
_IDLE_PC = 0


class FlickerC64:
    """A flicker dispatcher under py65, with an REU that halts the CPU for a
    byte per cycle and a raster that raises an IRQ at the top of each vblank.

    `cpu_load` stretches the CPU's own cycles, for the badlines, NMIs and host
    DMA that share the bus with it."""

    def __init__(self, profile, *, mhires: bool, pump: bool, cpu_load: float = 1.0):
        from py65.devices.mpu6502 import MPU
        from py65.memory import ObservableMemory

        self.mhires = mhires
        self.mem: Any = ObservableMemory()
        mem = self.mem
        self.reu = bytearray(1 << 24)
        handler = bank_swap_irq_handler(profile, mhires=mhires, pump=pump, flicker=True)
        self._poke(BANK_SWAP_IRQ_HANDLER_ADDR, handler)
        self._poke(modes_irq.BANK_SWAP_STATE_ADDR, modes_irq.BANK_SWAP_STATE_INIT)
        mem[modes_irq.REU_PUMP_BODY_SUBROUTINE_ADDR] = 0x60  # RTS
        mem[CIA2.PORT_A] = DD00_BANK_0
        mem[VIC.D018_MEMORY] = D018_HIRES_PAGE_A
        self.mpu = MPU(memory=mem)
        self.mpu.pc = _IDLE_PC
        self.field = 0
        self.cpu_load = cpu_load
        self.halted = 0
        self.raster_irq = 0
        self.turns: list[tuple[int, int]] = []
        self.commits = 0
        mem.subscribe_to_read([0xD012], lambda _a: self._line() & 0xFF)
        mem.subscribe_to_read([0xD019], lambda _a: self.raster_irq)
        mem.subscribe_to_write([0xD019], lambda _a, v: self._ack(v))
        mem.subscribe_to_write([VIC.D018_MEMORY], lambda _a, v: self.turns.append((self.now(), v)))
        mem.subscribe_to_write([CIA2.PORT_A], lambda _a, _v: self._count_commit())
        mem.subscribe_to_write([REU.COMMAND], lambda _a, _v: self._transfer())

    def _poke(self, address, data):
        for i, byte in enumerate(data):
            self.mem[address + i] = byte

    def now(self) -> int:
        return int(self.mpu.processorCycles * self.cpu_load) + self.halted

    def _line(self) -> int:
        return (RASTER_VBLANK_LINE + self.now() // _CYCLES_PER_LINE) % _LINES

    def _ack(self, value):
        self.raster_irq &= ~value

    def _count_commit(self):
        self.commits += 1

    def _transfer(self):
        mem = self.mem
        dest = mem[0xDF02] | mem[0xDF03] << 8
        source = mem[0xDF04] | mem[0xDF05] << 8 | mem[0xDF06] << 16
        length = mem[0xDF07] | mem[0xDF08] << 8
        self._poke(dest, self.reu[source : source + length])
        after = (dest + length).to_bytes(3, "little")[:2] + (source + length).to_bytes(3, "little")
        self._poke(REU.C64_ADDR_LO, after)
        self.halted += length

    def stage(self, number: int):
        """Frame `number`, every byte of each of its parts telling which."""

        class Link:
            def reu_write(_self, offset, data):
                self.reu[offset : offset + len(data)] = data

            def write_memory_file(_self, address, data):
                self._poke(int(address, 16), data)

        parts = (bytes([number]) * 8000, bytes([0x10 + number]) * 1000)
        page_b = bytes([0x20 + number]) * 1000
        link = cast(C64Backend, Link())
        if self.mhires:
            color = bytes([number]) * 1000
            modes_irq.push_mhires_via_reu(link, *parts, color, 0, number, screen_b=page_b)
        else:
            modes_irq.push_bitmap_via_reu(link, *parts, 0, number, screen_b=page_b)

    def run_fields(self, count: int):
        """`count` more fields, serving each raster IRQ as it comes."""
        until = self.field + count
        while self.now() // _FIELD <= until:
            if self.now() // _FIELD > self.field:
                self.field = self.now() // _FIELD
                self.raster_irq = 1
            if self.mpu.pc == _IDLE_PC:
                if not self.raster_irq:
                    self.halted += _CYCLES_PER_LINE
                    continue
                self.mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
            self.mpu.step()
            if self.mpu.pc == KERNAL.IRQ_HANDLER:
                self.mpu.pc = _IDLE_PC

    def shown(self) -> tuple[set[int], set[int], set[int]]:
        """The distinct bytes in the shown bank's bitmap and two pages."""
        bank = VIC_BANK_0 if self.mem[CIA2.PORT_A] == DD00_BANK_0 else VIC_BANK_2
        return (
            {self.mem[bank.BITMAP + i] for i in range(8000)},
            {self.mem[bank.SCREEN + i] for i in range(1000)},
            {self.mem[bank.SCREEN_ALT + i] for i in range(1000)},
        )


class FlickerDispatcherTest(unittest.TestCase):
    """A copy takes more than two fields, all of them inside one IRQ, so the
    page has to keep turning from within the copy."""

    def _each(self):
        for profile, mhires, pump, load in itertools.product(
            (_LONG, _SHORT, _LOSSY), (False, True), (False, True), (1.0, 2.0)
        ):
            name = f"{profile.name} {mhires=} {pump=} {load=}"
            yield name, FlickerC64(profile, mhires=mhires, pump=pump, cpu_load=load)

    def test_the_page_turns_once_in_every_field_through_the_copies(self):
        for name, c64 in self._each():
            with self.subTest(name):
                c64.run_fields(2)
                for number in (1, 2):
                    c64.stage(number)
                    c64.run_fields(8)
                fields = [at // _FIELD for at, _ in c64.turns]
                self.assertEqual(fields, list(range(1, 19)))
                self.assertEqual({page for _, page in c64.turns[::2]}, {D018_HIRES_PAGE_B})
                self.assertEqual({page for _, page in c64.turns[1::2]}, {D018_HIRES_PAGE_A})
                late = max(at % _FIELD for at, _ in c64.turns)
                self.assertLess(late, _LINES_IN_VBLANK * _CYCLES_PER_LINE, "a turn hit the picture")

    def test_a_committed_frame_has_both_of_its_pages(self):
        for name, c64 in self._each():
            with self.subTest(name):
                for number in (1, 2):
                    c64.stage(number)
                    c64.run_fields(8)
                    self.assertEqual(c64.commits, number)
                    self.assertEqual(c64.shown(), ({number}, {0x10 + number}, {0x20 + number}))

    def test_an_irq_from_another_source_turns_nothing(self):
        c64 = FlickerC64(_LONG, mhires=False, pump=False)
        c64.mpu.pc = BANK_SWAP_IRQ_HANDLER_ADDR
        while c64.mpu.pc != KERNAL.IRQ_HANDLER:
            c64.mpu.step()
        self.assertEqual(c64.turns, [])


class FlickerComposeTest(unittest.TestCase):
    def test_off_by_default(self):
        self.assertIsNone(HiresDisplayMode("normal")._blend_table)
        self.assertNotIn("screen_b", HiresDisplayMode("normal").compose(gradient()))

    def test_emits_a_second_page_that_shares_the_bitmap(self):
        mode = HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS)
        b = cast(FlickerComposeBuffers, mode.compose(gradient()))
        self.assertEqual(b["screen"].shape, (1000,))
        self.assertEqual(b["screen_b"].shape, (1000,))
        self.assertEqual(b["bitmap"].shape, (8000,))
        self.assertTrue(
            (b["screen"] != b["screen_b"]).any(), "no cell blends on a chromatic gradient"
        )

    def test_the_two_pages_differ_only_in_color(self):
        """A differing mask would flicker geometry rather than color."""
        mode = HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS)
        b = cast(FlickerComposeBuffers, mode.compose(gradient()))
        # Every differing cell must still be a legal screen byte pair; the
        # bitmap is a single array, so shape equality IS mask equality.
        self.assertEqual(b["bitmap"].dtype, np.uint8)
        self.assertLessEqual(int(b["screen"].max()), 0xFF)
        self.assertLessEqual(int(b["screen_b"].max()), 0xFF)

    def test_a_flat_frame_blends_nothing(self):
        """Nothing to gain, so it must not pay the flicker cost."""
        flat = np.zeros((200, 320, 3), np.uint8)
        b = cast(
            FlickerComposeBuffers,
            HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS).compose(flat),
        )
        np.testing.assert_array_equal(b["screen"], b["screen_b"])

    def test_blending_beats_the_plain_path_on_a_gradient(self):
        import cv2

        from c64cast.video.palette import C64_PALETTE_BGR

        src = gradient()

        def lab(a):
            u8 = np.clip(a, 0, 255).astype(np.uint8).reshape(-1, 1, 3)
            return cv2.cvtColor(u8, cv2.COLOR_BGR2LAB).reshape(-1, 3).astype(np.float32)

        def shown(b, table):
            bits = np.unpackbits(b["bitmap"].reshape(25, 40, 8), axis=2).reshape(25, 40, 8, 8)
            mask = bits.transpose(0, 2, 1, 3).reshape(200, 320).astype(bool)
            s = b["screen"].reshape(25, 40)
            if table is None:
                fg, bg = C64_PALETTE_BGR[s >> 4], C64_PALETTE_BGR[s & 15]
            else:
                sb = cast(FlickerComposeBuffers, b)["screen_b"].reshape(25, 40)
                fg = flicker.fuse_indices(s >> 4, sb >> 4)
                bg = flicker.fuse_indices(s & 15, sb & 15)
            f = np.repeat(np.repeat(fg, 8, 0), 8, 1)
            g = np.repeat(np.repeat(bg, 8, 0), 8, 1)
            return np.where(mask[..., None], f, g).astype(np.float32)

        plain = HiresDisplayMode("normal", perceptual=True)
        blend = HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS)
        e_plain = float(
            np.linalg.norm(lab(src) - lab(shown(plain.compose(src), None)), axis=1).mean()
        )
        e_blend = float(
            np.linalg.norm(
                lab(src) - lab(shown(blend.compose(src), blend._blend_table)), axis=1
            ).mean()
        )
        self.assertLess(e_blend, e_plain * 0.9, f"plain {e_plain:.2f} vs blend {e_blend:.2f}")

    def test_blending_forces_the_perceptual_metric(self):
        """The widened palette is Lab-defined; under weighted-BGR it measurably
        regresses below the 16 solids."""
        mode = HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS, perceptual=False)
        self.assertTrue(mode._perceptual)
        self.assertIn("pinned", mode.set_color_match("rgb"))
        self.assertTrue(mode._perceptual)

    def test_edges_styles_never_blend(self):
        for style in ("edges", "edges_inverted"):
            with self.subTest(style=style):
                mode = HiresDisplayMode(style, flicker_tolerance=ALL_TIERS)
                self.assertIsNone(mode._blend_table)


class FlickerSetupWarningTest(unittest.TestCase):
    """The loosest tier is the one nobody should stream, so setup says so.
    The structural tests below run at that tier for its pair yield and treat
    the warning as incidental — this is where it gets asserted instead."""

    def test_the_loosest_tier_warns_about_the_seizure_band(self):
        for cls, logger in (
            (HiresDisplayMode, "c64cast.video.modes.hires"),
            (MultiHiresDisplayMode, "c64cast.video.modes.mhires"),
        ):
            with self.subTest(mode=cls.name), self.assertLogs(logger, level="WARNING") as cm:
                cls(flicker_tolerance="visible", use_reu_staged=True).setup(FakeAPI())
            self.assertIn("photosensitive-seizure band", cm.records[0].getMessage())

    def test_a_fusing_tier_warns_about_nothing(self):
        with self.assertNoLogs("c64cast.video.modes.hires", level="WARNING"):
            HiresDisplayMode("normal", flicker_tolerance="clean", use_reu_staged=True).setup(
                FakeAPI()
            )
        with self.assertNoLogs("c64cast.video.modes.mhires", level="WARNING"):
            MultiHiresDisplayMode(flicker_tolerance="clean", use_reu_staged=True).setup(FakeAPI())


class FlickerPushTest(unittest.TestCase):
    def setUp(self):
        # ALL_TIERS makes every setup() here emit the seizure-band warning;
        # FlickerSetupWarningTest owns that assertion.
        self.enterContext(quiet_logging())

    def _modes(self):
        for mode in (
            HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS, use_reu_staged=True),
            MultiHiresDisplayMode(flicker_tolerance=ALL_TIERS, use_reu_staged=True),
        ):
            with self.subTest(mode=mode.name):
                yield mode

    def test_setup_installs_the_flicker_dispatcher(self):
        for mode in self._modes():
            for pump in (False, True):
                mode.audio_reu_pump_active = pump
                api = FakeAPI()
                mode.setup(api)
                self.assertEqual(
                    api.mem_files[f"{BANK_SWAP_IRQ_HANDLER_ADDR:04X}"],
                    bank_swap_irq_handler(
                        api.profile,
                        mhires=mode.name == "mhires",
                        pump=pump,
                        flicker=True,
                    ),
                )

    def test_setup_blanks_the_second_page_of_both_banks(self):
        for mode in self._modes():
            api = FakeAPI()
            mode.setup(api)
            for bank in (VIC_BANK_0, VIC_BANK_2):
                self.assertEqual(api.mem_files[f"{bank.SCREEN_ALT:04X}"], bytes(1000))

    def test_push_stages_the_second_page_behind_the_first(self):
        for mode in self._modes():
            api = FakeAPI()
            mode.setup(api)
            staged = {}
            api.reu_write = staged.__setitem__  # type: ignore[method-assign]
            buffers = cast(FlickerComposeBuffers, mode.compose(gradient()))
            mode.push(api, buffers)
            self.assertNotEqual(buffers["screen"].tobytes(), buffers["screen_b"].tobytes())
            self.assertEqual(
                staged[REU_VIDEO_BITMAP_SCREEN_BASE],
                buffers["screen"].tobytes() + buffers["screen_b"].tobytes(),
            )

    def test_cycling_to_an_edges_style_keeps_both_pages_in_step(self):
        """The handler alternates whatever the two pages hold, so an armed
        scene cycled onto a 2-color style owes push() a real copy in page B."""
        api = FakeAPI()
        mode = HiresDisplayMode("normal", flicker_tolerance=ALL_TIERS, use_reu_staged=True)
        mode.setup(api)
        for style in ("edges", "edges_inverted"):
            with self.subTest(style=style):
                mode.cycle_style(api)
                self.assertEqual(mode.style, style)
                buffers = mode.compose(gradient())
                mode.push(api, buffers)
                page_b = cast(FlickerComposeBuffers, buffers)["screen_b"]
                np.testing.assert_array_equal(page_b, buffers["screen"])

    def test_teardown_restores_d018(self):
        """Nothing else re-asserts it, so a following char scene would read its
        matrix from the $0C00 offset."""
        for mode in self._modes():
            api = FakeAPI()
            mode.setup(api)
            api.memories.clear()
            mode.teardown(api)
            self.assertEqual(api.memories.get("D018"), "14")


class FlickerResolveTest(unittest.TestCase):
    def _resolve(self, setting, display, **gates):
        return resolve_flicker_tolerance(setting, display, **{"use_reu_staged": True, **gates})

    def test_opt_in(self):
        self.assertEqual("off", self._resolve("off", "hires"))
        self.assertEqual("clean", self._resolve("clean", "hires"))

    def test_the_two_bitmap_modes_only(self):
        """A mode blends only if its per-cell color lives in the screen matrix,
        which is the one thing the field flip re-points."""
        self.assertEqual("clean", self._resolve("clean", "mhires"))
        self.assertEqual("off", self._resolve("clean", "mcm"))
        self.assertEqual("off", self._resolve("clean", "petscii"))
        self.assertEqual("off", self._resolve("clean", "hires_edges"))

    def test_refused_when_a_buffer_overlay_owns_the_second_page(self):
        self.assertEqual("off", self._resolve("clean", "hires", has_buffer_overlays=True))

    def test_refused_without_reu_staging(self):
        self.assertEqual("off", self._resolve("clean", "hires", use_reu_staged=False))


class FlickerSceneTest(unittest.TestCase):
    """End-to-end through the factory, because the gate agreeing in isolation
    proves nothing about what the caller hands it."""

    def _build(self, *, reu_available, display="hires", **cfg_sections) -> Any:
        from c64cast.app.config import Config, SceneCfg
        from c64cast.app.scene_factory import build_scene

        cfg = Config()
        cfg.color.flicker_tolerance = "clean"
        for section, values in cfg_sections.items():
            for name, value in values.items():
                setattr(getattr(cfg, section), name, value)
        scene = SceneCfg(type="generative", source="plasma", display=display)
        return build_scene(
            scene, cfg, cast(C64Backend, FakeAPI()), None, None, reu_available=reu_available
        ).display_mode

    def test_a_scene_blends_on_a_machine_that_stages(self):
        for display in ("hires", "mhires"):
            for pump in (False, True):
                with self.subTest(display=display, pump=pump):
                    with self.assertNoLogs("c64cast.app.scene_factory", "WARNING"):
                        mode = self._build(
                            reu_available=True, display=display, audio={"use_reu_pump": pump}
                        )
                    self.assertIsNotNone(mode._blend_table)
                    self.assertTrue(mode.use_reu_staged)

    def test_a_scene_that_cannot_stage_says_so_and_does_not_blend(self):
        for name, gates in (
            ("no REU", {"reu_available": False}),
            ("staging off", {"reu_available": True, "video": {"use_reu_staged": False}}),
        ):
            with self.subTest(name):
                with self.assertLogs("c64cast.app.scene_factory", "WARNING") as logs:
                    mode = self._build(**gates)
                self.assertIn("flicker_tolerance = 'clean' is ignored", logs.output[0])
                self.assertIsNone(mode._blend_table)

    def test_a_display_that_never_blends_is_not_warned_about(self):
        with self.assertNoLogs("c64cast.app.scene_factory", "WARNING"):
            self._build(reu_available=False, display="petscii")

    def _warnings(self, **scene) -> list[str]:
        """What building the scene says of its blend, on a machine with no REU."""
        from c64cast.app import scene_factory
        from c64cast.app.config import Config, SceneCfg

        cfg = Config()
        cfg.color.flicker_tolerance = "clean"
        ctx = scene_factory._SceneBuildContext(
            s=SceneCfg(**scene),
            cfg=cfg,
            api=cast(C64Backend, FakeAPI()),
            audio=None,
            source=None,
            is_ensemble=False,
            reu_available=False,
            sampler_available=False,
        )
        with mock.patch.object(scene_factory.log, "warning") as warning:
            scene_factory._warn_if_flicker_is_dropped(ctx)
        return [call.args[0] for call in warning.call_args_list]

    def test_a_scene_an_reu_would_not_help_is_not_warned_about(self):
        plasma = {"type": "generative", "source": "plasma", "display": "hires"}
        for name, scene in (
            ("a SID tune owns $0314", {**plasma, "audio_source": "sid"}),
            ("a text overlay owns the second page", {**plasma, "overlays": [{"type": "clock"}]}),
            ("the scene draws its own display", {"type": "midi", "display": "hires"}),
        ):
            with self.subTest(name):
                self.assertEqual(self._warnings(**scene), [])

    def test_a_random_slideshow_is_warned_about_once(self):
        self.assertEqual(len(self._warnings(type="slideshow", display="random")), 1)


class MHiresFlickerSlotTest(unittest.TestCase):
    """mhires can only alternate two of its four color slots, so the rules the
    compose path has to keep are about which entry may land where."""

    def setUp(self):
        self.enterContext(quiet_logging())

    def _composed(self, **kwargs):
        mode = MultiHiresDisplayMode(flicker_tolerance=ALL_TIERS, **kwargs)
        mode.frame_target_size = (160, 200)
        return mode, cast(MHiresFlickerComposeBuffers, mode.compose(gradient()))

    def test_color_ram_never_carries_a_blend(self):
        """c3 is $D800 — one copy, read by both fields. A pair parked there
        would show only half of itself and mis-render the cell."""
        _mode, buffers = self._composed()
        self.assertTrue(
            bool((buffers["color"] < 16).all()),
            "color RAM carried an entry outside the 16 real colors",
        )

    def test_bg0_never_carries_a_blend(self):
        """bg0 is the single $D021 register the swap handler writes once per
        committed frame, not per field."""
        _mode, buffers = self._composed()
        self.assertLess(buffers["bg"], 16)

    def test_both_pages_are_produced_and_actually_differ(self):
        _mode, buffers = self._composed()
        self.assertEqual(buffers["screen"].shape, buffers["screen_b"].shape)
        self.assertTrue(
            bool((buffers["screen"] != buffers["screen_b"]).any()),
            "the two pages are identical, so nothing blends",
        )

    def test_a_global_palette_mode_holds_the_pages_identical(self):
        """The global-4 modes pick one set for the frame and do not blend, but
        the handler alternates the pages regardless — so page B still has to be
        a real copy rather than the last blended frame's."""
        for palette_mode in ("cheap", "vivid", "grayscale"):
            with self.subTest(palette_mode=palette_mode):
                _mode, buffers = self._composed(palette_mode=palette_mode)
                np.testing.assert_array_equal(buffers["screen"], buffers["screen_b"])

    def test_the_forced_palette_remap_holds_the_pages_identical(self):
        """force_palette exists to emit exactly the colors it was given, and a
        blend is not one of them."""
        mode = MultiHiresDisplayMode(flicker_tolerance=ALL_TIERS, force_palette=True)
        mode.frame_target_size = (160, 200)
        # A hand-built remap onto four exact colors — the contents don't matter,
        # only that the forced-palette branch is the one that runs.
        bins = np.indices((8, 8, 8)).sum(axis=0) % 4
        forced = (0, 2, 6, 14)
        mode.set_color_map(
            palette.ColorMap(lut=np.array(forced, dtype=np.uint8)[bins], shift=5, indices=forced)
        )
        buffers = cast(MHiresFlickerComposeBuffers, mode.compose(gradient()))
        np.testing.assert_array_equal(buffers["screen"], buffers["screen_b"])

    def test_solid_last_rotates_rather_than_demoting_when_a_solid_was_picked(self):
        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        first_blend, last_blend = 16, table.size - 1
        top3 = np.array([[3, first_blend, last_blend]], dtype=np.int64)
        out = _solid_last(top3, table)
        self.assertEqual(out[0, 2], 3, "the solid should have moved to c3")
        self.assertEqual(sorted(out[0]), [3, first_blend, last_blend], "the set changed")

    def test_solid_last_gives_up_the_pair_that_was_buying_the_least(self):
        """All three picks are pairs, so one has to go. The cheapest is the one
        whose fused color was closest to a real color anyway."""
        table = flicker.build_blend_table(DEFAULT_LUMA_DELTA, tolerance=ALL_TIERS)
        picks = [16, 17, table.size - 1]
        out = _solid_last(np.array([picks], dtype=np.int64), table)
        given_up = picks[int(np.argmin(table.demotion_cost[picks]))]
        self.assertEqual(out[0, 2], table.nearest_solid[given_up])
        self.assertNotIn(given_up, out[0, :2].tolist())

    def test_the_cell_fit_and_the_lab_metric_are_pinned(self):
        """Both were forced for the same measured reason — a frequency pick over
        the widened palette, or a weighted-BGR fit of it, can measure worse than
        the 16 solids."""
        mode = MultiHiresDisplayMode(flicker_tolerance=ALL_TIERS, cell_strategy="frequency")
        self.assertEqual(mode._cell_strategy, "error-min")
        self.assertTrue(mode._perceptual)
        self.assertIn("pinned", mode.set_cell_strategy("luminance"))
        self.assertEqual(mode._cell_strategy, "error-min")
        self.assertIn("pinned", mode.set_color_match("rgb"))
        self.assertTrue(mode._perceptual)


class ErrorMinHysteresisGateTest(unittest.TestCase):
    """ERROR_MIN_HYSTERESIS_MARGIN's justification (base.py's comment on the
    constant) is blend-specific: a blend pair's fused color sitting
    deliberately close to a solid or another pair is what makes near-ties
    common enough to need it. Plain error-min (a user-selected cell_strategy
    with no flicker_tolerance armed) was never profiled for the same near-tie
    rate, so _compose_percell must not pass it through to pick_cell_colors
    when self._blend_table is None — asserted directly on the call rather
    than inferred from output, since a wrong gate here is easy for pixel-level
    output to hide."""

    def setUp(self):
        self.enterContext(quiet_logging())

    def test_non_blend_error_min_gets_no_hysteresis(self):
        mode = MultiHiresDisplayMode(cell_strategy="error-min")
        mode.frame_target_size = (160, 200)
        with mock.patch(
            "c64cast.video.modes.mhires.pick_cell_colors", wraps=pick_cell_colors
        ) as spy:
            mode.compose(gradient())
        prev_trio, margin = spy.call_args.args[-2:]
        self.assertIsNone(prev_trio, "plain error-min must not see a previous trio")
        self.assertEqual(margin, 0.0, "plain error-min must not get the blend margin")

    def test_blend_armed_error_min_gets_the_margin(self):
        mode = MultiHiresDisplayMode(flicker_tolerance=ALL_TIERS)
        mode.frame_target_size = (160, 200)
        with mock.patch(
            "c64cast.video.modes.mhires.pick_cell_colors", wraps=pick_cell_colors
        ) as spy:
            mode.compose(gradient())
        _prev_trio, margin = spy.call_args.args[-2:]
        self.assertEqual(margin, ERROR_MIN_HYSTERESIS_MARGIN)


class MHiresFlickerPushTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(quiet_logging())

    def test_a_forced_palette_arriving_mid_scene_keeps_composing(self):
        """A live scene's rolling force_palette bakes its first map seconds in,
        which swaps the widened entry space for the 16 colors between frames."""
        mode = MultiHiresDisplayMode(force_palette=True, flicker_tolerance=ALL_TIERS)
        blended = cast(MHiresFlickerComposeBuffers, mode.compose(gradient()))
        self.assertFalse(np.array_equal(blended["screen"], blended["screen_b"]))
        mode.set_color_map(palette.build_fixed_color_map([0, 2, 6, 7, 1]))
        forced = cast(MHiresFlickerComposeBuffers, mode.compose(gradient()))
        np.testing.assert_array_equal(forced["screen"], forced["screen_b"])
        mode.set_color_map(None)
        mode.compose(gradient())


class FlickerMirrorTest(unittest.TestCase):
    """The mirror shows the fused blend, which no capture of the real display
    can do — see caveats.md."""

    def setUp(self):
        self.enterContext(quiet_logging())

    def _pushed(self, mode, page_a: int, page_b: int, *, bitmap: int, color: int = 0):
        """What the mirror shows of one frame pushed through `mode`, the same
        byte in every cell."""
        api = RenderBackend()
        mirror = Framebuffer()
        api.add_write_listener(mirror.on_write)
        api.add_reu_write_listener(mirror.on_reu_write)
        mode.setup(api)
        fill = {"bitmap": (8000, bitmap), "screen": (1000, page_a), "screen_b": (1000, page_b)}
        buffers = {k: np.full(n, v, np.uint8) for k, (n, v) in fill.items()}
        buffers |= {"color": np.full(1000, color, np.uint8), "bg": 0}
        mode.push(api, buffers)
        return mirror, api

    def _assert_mid_grey(self, pixel):
        self.assertTrue(
            np.all(pixel > 180) and np.all(pixel < 200),
            f"expected the linear-light fusion of black and white, got {pixel}",
        )

    def _hires(self, **kwargs):
        return HiresDisplayMode("normal", use_reu_staged=True, **kwargs)

    def _mhires(self):
        return MultiHiresDisplayMode(use_reu_staged=True, flicker_tolerance=ALL_TIERS)

    def test_hires_fuses_the_two_pages_in_linear_light(self):
        # White only on page B, so a page that never arrives leaves black.
        mirror, _ = self._pushed(self._hires(flicker_tolerance=ALL_TIERS), 0x01, 0x10, bitmap=0xFF)
        self._assert_mid_grey(mirror.render()[100, 160])

    def test_without_flicker_only_the_first_page_shows(self):
        mirror, _ = self._pushed(self._hires(), 0x10, 0x01, bitmap=0xFF)
        np.testing.assert_array_equal(mirror.render()[100, 160], [255, 255, 255])

    def test_the_fusion_ends_with_the_scene(self):
        """Teardown leaves the handler in RAM, so the handler bytes alone
        would keep reporting a blend into the next scene."""
        mode = self._hires(flicker_tolerance=ALL_TIERS)
        mirror, api = self._pushed(mode, 0x10, 0x01, bitmap=0xFF)
        self.assertIsNotNone(mirror._flicker_page_b(bytes(mirror.ram)))
        mode.teardown(api)
        self.assertIsNone(mirror._flicker_page_b(bytes(mirror.ram)))

    def test_mhires_fuses_c1_across_the_two_pages(self):
        # %01 everywhere; c1 is black on page A and white on page B.
        mirror, _ = self._pushed(self._mhires(), 0x00, 0x10, bitmap=0x55, color=2)
        self._assert_mid_grey(mirror.render()[100, 160])

    def test_mhires_leaves_color_ram_unfused(self):
        """c3 is the un-banked $D800: both fields read the one value, so the
        mirror must show it as the solid color it is."""
        mirror, _ = self._pushed(self._mhires(), 0x10, 0x00, bitmap=0xFF, color=2)
        np.testing.assert_array_equal(mirror.render()[100, 160], palette.C64_PALETTE_BGR[2])


if __name__ == "__main__":
    unittest.main()
