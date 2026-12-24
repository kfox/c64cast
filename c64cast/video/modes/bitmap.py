"""Bitmap-mode mid-base: engage_bitmap_mode (the clear-then-reveal VIC
bring-up choreography) + BitmapDisplayMode."""

from __future__ import annotations

import logging
import time
from typing import cast

from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import (
    CIA2,
    D018_HIRES_PAGE_A,
    D018_HIRES_PAGE_B,
    SCREEN,
    VIC,
    VIC_BANK_0,
    VIC_BANK_2,
    RegionID,
)
from c64cast.video.flicker import (
    FLASH_CRITERION_LUMA_DELTA,
    WARN_LUMA_DELTA,
    BlendTable,
)
from c64cast.video.modes_irq import (
    BANK_SWAP_IRQ_HANDLER_ADDR,
    COMMIT_REPORT_ADDR,
    DD00_BANK_0,
    DD00_BANK_2,
    FLICKER_SWAP_IRQ_HANDLER,
    FLICKER_SWAP_REPORTING_IRQ_HANDLER,
    FLICKER_TRACKER_LEN,
    FRAME_TRACKER_LEN,
    HOSTDMA_SWAP_IRQ_HANDLER,
    HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
    HOSTDMA_TRACKER_LEN,
    REU_VIDEO_BITMAP_LEN,
    REU_VIDEO_BITMAP_SCREEN_LEN,
    arm_frame,
    install_bank_swap_irq,
    mask_irq_sources,
    uninstall_bank_swap_irq,
)
from c64cast.video.palette import build_fade_lut

from .base import BitmapComposeBuffers, DisplayMode, FlickerComposeBuffers, fade_nibbles

log = logging.getLogger(__name__)

# How long a push waits for the C64 to report the previous page flip. A flip
# lands within two fields (flicker commits on phase 0 only), so this is about
# fifteen fields of a C64 that is not running its IRQ, such as one the
# Ultimate menu has frozen.
COMMIT_WAIT_TIMEOUT_S = 0.25
COMMIT_POLL_INTERVAL_S = 0.001


def engage_bitmap_mode(
    api: C64Backend,
    *,
    d011: str,
    d018: str,
    d016: str,
    bitmap_base: int = VIC_BANK_0.BITMAP,
    screen_base: int = SCREEN.RAM,
    dd00: int | None = None,
    border: int | None = None,
    bg0: int | None = None,
    clear: bool = True,
    clear_region_ids: tuple[int, int] | None = None,
) -> None:
    """Canonical hires/mhires VIC bitmap-mode bring-up — the single place the
    "clear-then-flip" engage invariant lives. Used by both ``BitmapDisplayMode``
    (Hires/MultiHires single-buffer ``setup``) and ``VoiceScopeRenderer``
    (waveform/midi scope ``_apply_vic_hires_bank``) so the ordering and the VIC
    register set can't drift between them.

    **The invariant:** zero the bitmap (``$2000``) AND screen RAM (``$0400``)
    BEFORE writing ``$D011`` bitmap-on, so the window between the mode flip and
    the first composed frame shows a clean black field — not uninitialized-RAM
    garbage and not a color ghost of the prior scene. A zeroed hires bitmap
    makes every pixel select its cell's BACKGROUND color, and in HIRES that
    background is the LOW nibble of the cell's screen-RAM byte (NOT ``$D021``) —
    so leaving stale ``$0400`` (e.g. the previous scene's PETSCII codes / color
    grid) paints a 40×25 color ghost on engage. Zeroing ``$0400`` too forces
    every cell's background to black. (In mhires/MCBM ``%00`` reads ``$D021``,
    set here via ``bg0``, so the screen clear is belt-and-braces there.) ``$D011``
    is written LAST so the configured sub-bank pointers + colors are already in
    place when bitmap mode reveals them.

    Parameters thread the legitimate per-caller differences (so this stays one
    primitive, not a fork):

    * ``d011`` / ``d018`` / ``d016`` — the VIC register values (hex strings).
      Hires uses ``d016="08"`` (no multicolor); mhires ``d016="18"``.
    * ``bitmap_base`` / ``screen_base`` — the bitmap + screen-matrix addresses.
      Default to VIC bank 0 ($2000/$0400); the scope relocates these to bank 2.
    * ``dd00`` — CIA2 ``$DD00`` VIC-bank select, written FIRST so the clear lands
      in the bank VIC will fetch from. ``None`` leaves the bank as-is (kernal
      default bank 0 — the display modes never relocate).
    * ``border`` / ``bg0`` — ``$D020`` / ``$D021``; written as separate pokes
      (callers that read back ``$D021`` independently rely on the standalone
      register). ``None`` leaves that register untouched. Hires and MultiHires
      both pass ``0x00`` for both on every path (including REU-staged) so the
      engage is unconditionally black — per-frame code (``push()`` for hires,
      the swap-tracker IRQ for REU-staged mhires) takes over from the first
      real frame onward; this call only covers the window before that.
    * ``clear`` — do the ``$2000`` + ``$0400`` zeroing. ``True`` for every
      single-buffer path (the engage clean-field). The REU / host-DMA
      double-buffer paths pass ``False`` because they zero both VIC *banks*
      themselves; they still want the register pokes from here.
    * ``clear_region_ids`` — ``(bitmap_region_id, screen_region_id)`` ⇒ clear via
      the delta-cached ``write_region`` path (the scope, which relocates the VIC
      bank and reuses the IDs as its spacer-row baseline). ``None`` ⇒ clear via
      ``write_memory_file`` (the display modes' one-time bulk clear, which
      bypasses the delta cache the first ``push`` rebuilds)."""
    if dd00 is not None:
        api.write_memory(f"{CIA2.PORT_A:04X}", f"{dd00:02X}")
    if clear:
        if clear_region_ids is None:
            api.write_memory_file(f"{bitmap_base:04X}", bytes(SCREEN.BITMAP_BYTES))
            api.write_memory_file(f"{screen_base:04X}", bytes(SCREEN.N_CELLS))
        else:
            bitmap_region_id, screen_region_id = clear_region_ids
            api.write_region(bitmap_base, bytes(SCREEN.BITMAP_BYTES), region_id=bitmap_region_id)
            api.write_region(screen_base, bytes(SCREEN.N_CELLS), region_id=screen_region_id)
    api.write_memory("d018", d018)
    api.write_memory("d016", d016)
    if border is not None:
        api.write_regs("d020", border)
    if bg0 is not None:
        api.write_regs("d021", bg0)
    api.write_memory("d011", d011)


class BitmapDisplayMode(DisplayMode):
    """Mid-base for bitmap renderers (Hires, MultiHires).

    Inherits default_target_fps = None: the mode sets no rate of its own. The
    frame-pushing scenes (video, webcam, generative) get theirs from
    scene_factory._frame_push_default_fps — 20 fps while the 4-bit $D418 DAC
    streams, half the system rate (30 NTSC / 25 PAL) without it, and the full
    system rate (60 / 50) only with off-bus sampler audio.

    Bitmap modes implement compose()/push() (supports_compose = True) so text
    overlays can fold glyphs into the bitmap before push — including down the
    REU bank-swap path, which a post-hoc direct writer can't reach. compose()
    returns BitmapComposeBuffers ({bitmap, screen, bg, text}); MultiHires adds
    color. The text surface (text_surface.py) folds glyphs into the in-memory
    bitmap/screen(/color) arrays, so push() uploads one combined frame."""

    is_bitmapped = True
    supports_compose = True
    is_bitmap_text_compatible = True
    # Which VIC bank is currently displayed under the host-DMA page flips
    # (plain and flicker): 0 ⇒ bank 0 on screen / paint bank 2 next, 1 ⇒ bank 2
    # on screen / paint bank 0 next. Subclasses reset it in __init__/setup. The
    # REU path never moves it: the C64 owns that bank (BANK_SWAP_STATE_ADDR).
    _displayed_bank: int = 0
    # The REU staging slot the next REU-staged frame goes into; the push
    # helpers take it modulo modes_irq.REU_VIDEO_SLOTS. It advances only after
    # a push returns.
    _reu_slot: int = 0
    # Set before setup() first masks the IRQ sources, so teardown() unhooks only
    # on a mode whose setup began bringing up the bank-swap IRQ, even one the
    # link cut short before $0314 named this mode's handler. Gating on the
    # mode's options instead unhooked the handler of whatever scene was on
    # screen whenever a scene built but never set up was torn down.
    _bank_swap_hooked: bool = False
    # Until the C64 reports the flip to `_awaiting_commit`, the bank
    # `_displayed_bank` names may still be on screen.
    _reports_commits: bool = False
    _awaiting_commit: int | None = None
    _commit_timeout_logged: bool = False
    # Both set by the subclasses' __init__.
    use_reu_staged: bool
    _blend_table: BlendTable | None

    def _quiesce_irqs_for_double_buffer(self, api: C64Backend) -> None:
        """Mask both IRQ sources and wait out a leaked REU dispatcher's copy,
        before a double-buffer setup's engage pokes, bank clears and bank pin,
        any of which a leaked handler could undo. A leaked flicker handler's
        $D018 page B would otherwise stand all scene under a swap handler that
        never writes $D018.

        Recorded as hooked first, so a setup the link cuts short still gets
        the teardown that unmasks CIA #1."""
        self._bank_swap_hooked = True
        # Only a REU dispatcher copies, and a backend with no REU runs none.
        mask_irq_sources(api, drain_reu_copy=api.profile.supports_reu)

    def _install_bank_swap_irq(
        self,
        api: C64Backend,
        handler_bytes: bytes,
        tracker_len: int = FRAME_TRACKER_LEN,
        *,
        audio_pump_active: bool,
        tracker_init: bytes | None = None,
    ) -> None:
        """install_bank_swap_irq, recorded for teardown(). Recorded first, so
        an install the link cuts short is still unhooked."""
        self._bank_swap_hooked = True
        self._palette_cue = 0
        install_bank_swap_irq(
            api,
            handler_bytes,
            tracker_len,
            audio_pump_active=audio_pump_active,
            tracker_init=tracker_init,
        )

    @property
    def cues_palette_changes(self) -> bool:
        return self._bank_swap_hooked

    def teardown(self, api: C64Backend) -> None:
        if not self._bank_swap_hooked:
            return
        self._bank_swap_hooked = False
        uninstall_bank_swap_irq(api, drain_reu_copy=self.use_reu_staged)
        if self._blend_table is not None:
            # uninstall restores $DD00 but not $D018, which the flicker
            # handler may have left on the $0C00 page — a char scene would
            # then read its matrix from the wrong offset. Only safe after
            # uninstall: before it, the next field's IRQ restores the page.
            api.write_memory(f"{VIC.D018_MEMORY:04X}", f"{VIC.D018_CHAR_DEFAULT:02X}")
        api.invalidate_cache()

    def _hostdma_swap_target(self) -> tuple[int, int, int, int, int, int]:
        """Resolve the current off-screen bank to
        (target_bank, bitmap_addr, screen_addr, bitmap_region, screen_region,
        dd00_value). The caller toggles self._displayed_bank after the writes."""
        if 1 - self._displayed_bank == 0:
            return (
                0,
                VIC_BANK_0.BITMAP,
                VIC_BANK_0.SCREEN,
                RegionID.BITMAP,
                RegionID.SCREEN,
                DD00_BANK_0,
            )
        return (
            1,
            VIC_BANK_2.BITMAP,
            VIC_BANK_2.SCREEN,
            RegionID.BITMAP_BANK2,
            RegionID.SCREEN_BANK2,
            DD00_BANK_2,
        )

    def shown_pages(self) -> tuple[int, tuple[int, ...]]:
        """The bitmap address and screen-matrix addresses of the last frame the
        host wrote straight to VIC memory: on screen, or on its way there. A
        flicker blend shows two matrices in turn."""
        bank = VIC_BANK_2 if self._displayed_bank else VIC_BANK_0
        if self._blend_table is None:
            return bank.BITMAP, (bank.SCREEN,)
        return bank.BITMAP, (bank.SCREEN, bank.SCREEN_ALT)

    def _page_flip_handler(self, api: C64Backend, plain: bytes, reporting: bytes) -> bytes:
        """The page-flip handler to install: `reporting` where the host can
        read the commit back, after seeding the register with the bank the
        setup pins, so a value left from an earlier scene cannot pass for the
        first flip's commit."""
        self._awaiting_commit = None
        self._reports_commits = api.profile.supports_debug_register
        if not self._reports_commits:
            return plain
        api.write_memory(f"{COMMIT_REPORT_ADDR:04X}", f"{DD00_BANK_0:02X}")
        return reporting

    def _await_page_flip(self, api: C64Backend) -> None:
        """Hold the next frame's first write until the C64 reports the last
        armed flip committed, so the frame goes into the bank that has left the
        screen (c64cast#834). Bounded by COMMIT_WAIT_TIMEOUT_S, after which the
        frame is written anyway: a C64 that commits nothing for that long is
        not running its IRQ, and a skipped frame would hold the picture for as
        long as that lasts, where a write risks only the tear this wait
        prevents."""
        armed = self._awaiting_commit
        if armed is None:
            return
        deadline = time.monotonic() + COMMIT_WAIT_TIMEOUT_S
        while api.read_debug_register() != armed:
            if time.monotonic() >= deadline:
                if not self._commit_timeout_logged:
                    self._commit_timeout_logged = True
                    log.warning(
                        "%s: the C64 did not report a page flip within %.0f ms; "
                        "writing the next frame anyway, so it may tear",
                        self.name,
                        COMMIT_WAIT_TIMEOUT_S * 1000,
                    )
                break
            time.sleep(COMMIT_POLL_INTERVAL_S)
        self._awaiting_commit = None

    def _note_armed(self, dd00_value: int) -> None:
        if self._reports_commits:
            self._awaiting_commit = dd00_value

    def _arm_hostdma_swap(self, api: C64Backend, bg0: int, dd00_value: int) -> None:
        """Write the 3-byte swap tracker [bg0, bank, ready=1] as one segment,
        after the frame's writes to the off-screen bank. The link runs commands
        in order, so the frame has landed before the tracker does, and the
        next vblank IRQ in the raster window flips $DD00 to a complete frame
        (and sets $D021 from bg0 atomically with the swap — for hires $D021 is
        unused, harmless). The write returns when the kernel has taken the
        bytes, not when the C64 has flipped: `_await_page_flip` is what tells
        the next push the flip has happened."""
        tracker = bytes([bg0 & 0x0F, dd00_value & 0xFF, 0x01])
        arm_frame(api, tracker, cue=self._take_palette_cue())
        self._note_armed(dd00_value)

    def _flicker_swap_target(self) -> tuple[int, int, int, int, int, int, int, int]:
        """Resolve the current off-screen bank to (target_bank, bitmap_addr,
        page_a_addr, page_b_addr, bitmap_region, page_a_region, page_b_region,
        dd00_value). The caller toggles self._displayed_bank after the writes."""
        if 1 - self._displayed_bank == 0:
            return (
                0,
                VIC_BANK_0.BITMAP,
                VIC_BANK_0.SCREEN,
                VIC_BANK_0.SCREEN_ALT,
                RegionID.BITMAP,
                RegionID.SCREEN,
                RegionID.SCREEN_ALT,
                DD00_BANK_0,
            )
        return (
            1,
            VIC_BANK_2.BITMAP,
            VIC_BANK_2.SCREEN,
            VIC_BANK_2.SCREEN_ALT,
            RegionID.BITMAP_BANK2,
            RegionID.SCREEN_BANK2,
            RegionID.SCREEN_ALT_BANK2,
            DD00_BANK_2,
        )

    def _flicker_tracker(self, bg0: int, dd00_value: int, *, ready: bool) -> bytes:
        """The 6-byte flicker tracker. `phase` is seeded 0 and thereafter owned
        by the handler — re-arming must not reset it, or the field alternation
        would restart from page A on every staged frame and stall the blend."""
        return bytes(
            [
                bg0 & 0x0F,
                dd00_value & 0xFF,
                0x01 if ready else 0x00,
                0x00,
                D018_HIRES_PAGE_A,
                D018_HIRES_PAGE_B,
            ]
        )

    def _arm_flicker_swap(self, api: C64Backend, bg0: int, dd00_value: int) -> None:
        """Arm a staged flicker frame. Only the first three tracker bytes are
        written: the handler owns $C703 (phase) and the page pair at $C704 is
        constant for the scene, so re-sending them would fight the alternation."""
        tracker = self._flicker_tracker(bg0, dd00_value, ready=True)[:3]
        arm_frame(api, tracker, cue=self._take_palette_cue())
        self._note_armed(dd00_value)

    def _setup_flicker_doublebuffer(self, api: C64Backend) -> None:
        """Zero both banks' bitmap + both screen pages, pin bank 0, and install
        the flicker swap IRQ with its page pair pre-seeded (see
        install_bank_swap_irq's tracker_init)."""
        zeros_bitmap = bytes(REU_VIDEO_BITMAP_LEN)
        zeros_screen = bytes(REU_VIDEO_BITMAP_SCREEN_LEN)
        for addr in (
            VIC_BANK_0.BITMAP,
            VIC_BANK_2.BITMAP,
        ):
            api.write_memory_file(f"{addr:04X}", zeros_bitmap)
        for addr in (
            VIC_BANK_0.SCREEN,
            VIC_BANK_0.SCREEN_ALT,
            VIC_BANK_2.SCREEN,
            VIC_BANK_2.SCREEN_ALT,
        ):
            api.write_memory_file(f"{addr:04X}", zeros_screen)
        api.write_memory(f"{CIA2.PORT_A:04X}", f"{DD00_BANK_0:02X}")
        self._displayed_bank = 0
        self._install_bank_swap_irq(
            api,
            self._page_flip_handler(
                api, FLICKER_SWAP_IRQ_HANDLER, FLICKER_SWAP_REPORTING_IRQ_HANDLER
            ),
            FLICKER_TRACKER_LEN,
            audio_pump_active=False,
            tracker_init=self._flicker_tracker(0, DD00_BANK_0, ready=False),
        )

    def _log_flicker_arming(self, table: BlendTable, *, blendable: str) -> None:
        """The arming line for a blended scene, plus the warnings that go with
        settings a reader should not reach by accident.

        `blendable` names which of the mode's color slots can actually hold a
        pair, which differs by mode and is the thing a reader most needs: hires
        alternates both nibbles of every screen byte, mhires only two of its
        four slots."""
        # The concrete mode's own logger, so `hires:`/`mhires:` lines keep
        # arriving where a reader filters for them.
        log = logging.getLogger(type(self).__module__)
        log.info(
            "%s: flicker blend armed — %d blend pairs from %s, "
            "ΔY <= %.3f (%d effective colors), blendable slots: %s, "
            "pages $%04X/$%04X, IRQ @ $%04X",
            self.name,
            table.blend_count,
            "an explicit flicker_score_pairs list"
            if table.scoring
            else f"tolerance {table.tolerance!r}",
            table.max_luma_delta,
            table.size,
            blendable,
            VIC_BANK_0.SCREEN,
            VIC_BANK_0.SCREEN_ALT,
            BANK_SWAP_IRQ_HANDLER_ADDR,
        )
        if table.max_luma_delta > FLASH_CRITERION_LUMA_DELTA:
            log.warning(
                "%s: flicker_max_luma_delta = %.3f is past %.2f, where a blended "
                "area's luminance modulation approaches the 20%%-of-peak-white flash "
                "criterion the photosensitive-seizure guidance is written around (it "
                "alternates at 25 Hz PAL / 30 Hz NTSC, inside the risk band). Allowed "
                "rather than refused, because a pair you have looked at and accepted "
                "outranks this number — but don't raise it for a stream anyone else "
                "will watch without knowing that.",
                self.name,
                table.max_luma_delta,
                FLASH_CRITERION_LUMA_DELTA,
            )
        elif table.max_luma_delta > WARN_LUMA_DELTA:
            log.warning(
                "%s: flicker_max_luma_delta = %.3f is above %.2f, where pairs "
                "start to read as luminance flicker rather than color.",
                self.name,
                table.max_luma_delta,
                WARN_LUMA_DELTA,
            )
        if table.scoring:
            log.warning(
                "%s: flicker_score_pairs is set — the blend set is this explicit "
                "list, not the scored one, so neither flicker_tolerance nor "
                "flicker_max_luma_delta is filtering it. This is the scoring path; "
                "a pair reachable only this way was excluded on evidence, and some "
                "of them flicker hard. Don't leave it set for anything but scoring.",
                self.name,
            )
        elif table.tolerance == "visible":
            log.warning(
                "%s: flicker_tolerance = %r admits pairs scored as visibly "
                "flickering rather than fusing. A blended area alternates at the "
                "video field rate (25 Hz PAL / 30 Hz NTSC), inside the recognized "
                "photosensitive-seizure band — don't use this for a stream anyone "
                "else will watch.",
                self.name,
                table.tolerance,
            )
        log.debug("%s: flicker pairs = %s", self.name, ", ".join(table.describe()))

    def _setup_hostdma_doublebuffer(
        self,
        api: C64Backend,
        handler: bytes = HOSTDMA_SWAP_IRQ_HANDLER,
        reporting_handler: bytes = HOSTDMA_SWAP_REPORTING_IRQ_HANDLER,
        tracker_len: int = HOSTDMA_TRACKER_LEN,
    ) -> None:
        """Zero both VIC banks' bitmap+screen, pin bank 0, and install the
        minimal vblank swap IRQ. Mirrors the REU setup minus the REU staging —
        the caller has already set $D011/$D018/$D016 and the initial bg0/border.
        audio_pump_active is always False: NMI audio is on the $FFFA vector,
        independent of this $0314 raster IRQ."""
        zeros_bitmap = bytes(REU_VIDEO_BITMAP_LEN)
        zeros_screen = bytes(REU_VIDEO_BITMAP_SCREEN_LEN)
        api.write_memory_file(f"{VIC_BANK_0.BITMAP:04X}", zeros_bitmap)
        api.write_memory_file(f"{VIC_BANK_0.SCREEN:04X}", zeros_screen)
        api.write_memory_file(f"{VIC_BANK_2.BITMAP:04X}", zeros_bitmap)
        api.write_memory_file(f"{VIC_BANK_2.SCREEN:04X}", zeros_screen)
        api.write_memory(f"{CIA2.PORT_A:04X}", f"{DD00_BANK_0:02X}")
        self._displayed_bank = 0
        self._install_bank_swap_irq(
            api,
            self._page_flip_handler(api, handler, reporting_handler),
            tracker_len,
            audio_pump_active=False,
        )

    def apply_fade(self, buffers: BitmapComposeBuffers) -> BitmapComposeBuffers:
        """Hires per-cell colors are packed into the screen byte (hi nibble =
        fg, lo nibble = bg) plus the global bg/border scalar; the bitmap is a
        per-pixel fg/bg selector, so it's left untouched. Dim both nibbles and
        the bg. MultiHires overrides to also dim its per-cell color RAM (c3)."""
        out: BitmapComposeBuffers = dict(buffers)  # type: ignore[assignment]
        lut = build_fade_lut(self._fade_lut_alpha)
        out["screen"] = fade_nibbles(buffers["screen"], lut)
        out["bg"] = int(lut[buffers["bg"]])
        if "screen_b" in buffers:
            # Page B holds the same packed nibble pair; dimming only page A
            # would alternate a dimmed color against an undimmed one.
            flicker = cast(FlickerComposeBuffers, out)
            flicker["screen_b"] = fade_nibbles(
                cast(FlickerComposeBuffers, buffers)["screen_b"], lut
            )
        return out
