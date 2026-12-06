"""160x200 with any of 16 colors at every pixel, drawn by a VIC-II Kawari."""

from __future__ import annotations

import logging
import time
from typing import Any

import numpy as np

from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import VIC
from c64cast.hw.kawari import (
    DMA_COUNT,
    DMA_WAIT_S,
    HIRES_160X200,
    HIRES_BLOCK_BYTES,
    Kawari,
    dram_copy_spans,
)
from c64cast.hw.spans import Span, changed_spans
from c64cast.video.modes_irq import (
    FRAME_TRACKER_ADDR,
    KAWARI_HIRES_FLIP_IRQ_HANDLER,
    KAWARI_HIRES_TRACKER_LEN,
    KAWARI_HIRES_TRACKER_OFF_READY,
    arming_span,
    install_bank_swap_irq,
    mask_irq_sources,
    uninstall_bank_swap_irq,
)

from .bitmap import COMMIT_POLL_INTERVAL_S, COMMIT_WAIT_TIMEOUT_S
from .packed import PackedComposeBuffers, PackedPixelDisplayMode

log = logging.getLogger(__name__)

WIDTH, HEIGHT = 160, 200
FRAME_BYTES = WIDTH * HEIGHT // 2
HALF_BYTES = FRAME_BYTES // 2
# Where each half of a frame is staged: VIC bank 1 above the DAC audio ring,
# and bank 3 under the KERNAL. The Kawari's copy reads C64 RAM through the
# VIC's address path, so the char ROM would shadow $x1000 of banks 0 and 2.
HALF_ADDRS = (0x6000, 0xE000)
# Clear of block 0, whose first 256 bytes are the overlay, and of block 3,
# where a shot's palette is staged (kawari.PALETTE_SLOT).
HIRES_BLOCKS = (1, 2)
# How long copying a half takes, so it is not polled for before it can be done.
HALF_COPY_S = 0.0125
_READY_ADDR = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY
# Display on, 25 rows, the kernal's text-mode default.
_D011_TEXT = 0x1B


class Kawari160DisplayMode(PackedPixelDisplayMode):
    """160x200, each pixel any of the 16 colors, from a Kawari's video memory.

    C64 RAM keeps a copy of the last frame, so only the bytes that changed
    cross the link; the Kawari then copies the whole frame into whichever of
    two video memory blocks is off screen, and a raster IRQ flips to it."""

    name = "kawari160"
    frame_target_size = (WIDTH, HEIGHT)

    def __init__(self, **picture: Any):
        super().__init__(**picture)
        self._kawari: Kawari | None = None
        self._hooked = False
        self._shown = 0
        # What HALF_ADDRS holds, or None when that is not known.
        self._staged: np.ndarray | None = None
        self._armed = False
        self._failure_logged = False

    @property
    def cues_palette_changes(self) -> bool:
        return self._hooked

    def setup(self, api: C64Backend) -> None:
        super().setup(api)
        found = api.kawari
        if found is None or not found.info.has_hires:
            raise RuntimeError(
                "display = 'kawari160' needs a VIC-II Kawari with its hires modes, "
                "and none was found on this machine"
            )
        if api.profile.family != "tr":
            # Every copy and flip is waited on by reading the C64, and an
            # Ultimate II+ answers each read with a REST round trip.
            raise RuntimeError(
                "display = 'kawari160' needs a TeensyROM+ connection: it reads "
                "the C64 to wait on every copy, and only the TeensyROM+ reads fast enough"
            )
        self._kawari = found
        self._hooked = True
        self._shown = 0
        self._staged = None
        self._armed = False
        self._palette_cue = 0
        mask_irq_sources(api, drain_reu_copy=api.profile.supports_reu)
        api.write_memory(f"{VIC.D020_BORDER:04X}", "00")
        # Bit 7 is bit 8 of the raster compare. The TeensyROM+ boot can leave
        # it set, which moves the flip IRQ's line off the bottom of the frame.
        api.write_memory(f"{VIC.D011_CONTROL_1:04X}", f"{_D011_TEXT:02X}")
        for block in HIRES_BLOCKS:
            if not found.fill_vram(block * HIRES_BLOCK_BYTES, FRAME_BYTES, 0):
                raise RuntimeError("the Kawari did not clear its video memory")
        if not found.enter_hires(HIRES_160X200, HIRES_BLOCKS[self._shown]):
            raise RuntimeError("the Kawari would not enter its 160x200 mode")
        install_bank_swap_irq(
            api, KAWARI_HIRES_FLIP_IRQ_HANDLER, KAWARI_HIRES_TRACKER_LEN, audio_pump_active=False
        )

    def teardown(self, api: C64Backend) -> None:
        if not self._hooked:
            return
        self._hooked = False
        uninstall_bank_swap_irq(api, drain_reu_copy=False)
        if self._kawari is not None:
            self._kawari.leave_hires()
        api.invalidate_cache()

    def push(self, api: C64Backend, buffers: PackedComposeBuffers) -> None:
        assert self._kawari is not None
        pixels = buffers["pixels"]
        known, self._staged = self._staged, None
        mark = api.write_loss_mark()
        # The last frame's copy of this half finished before its other half's
        # began, so it can be rewritten while that frame waits for its flip.
        api.write_spans(self._changes(api, known, pixels, 0))
        if not self._await_flip(api):
            return
        hidden = 1 - self._shown
        block = HIRES_BLOCKS[hidden]
        with self._kawari.frame_copies():
            api.write_spans(self._copy(block, 0))
            started = time.monotonic()
            api.write_spans(self._changes(api, known, pixels, 1))
            if not self._await_copy(api, started) or api.writes_lost_since(mark):
                return
            arm = arming_span(bytes([block, 1]), cue=self._take_palette_cue())
            api.write_spans([*self._copy(block, 1), arm])
        if api.writes_lost_since(mark):
            return
        self._staged = pixels.copy()
        self._armed = True
        self._shown = hidden

    @staticmethod
    def _changes(
        api: C64Backend, known: np.ndarray | None, pixels: np.ndarray, half: int
    ) -> list[Span]:
        part = slice(half * HALF_BYTES, (half + 1) * HALF_BYTES)
        if known is None:
            return [(HALF_ADDRS[half], pixels[part].tobytes())]
        return changed_spans(known[part], pixels[part], HALF_ADDRS[half], api.span_window_bytes)

    @staticmethod
    def _copy(block: int, half: int) -> list[Span]:
        dest = block * HIRES_BLOCK_BYTES + half * HALF_BYTES
        return dram_copy_spans(HALF_ADDRS[half], dest, HALF_BYTES)

    def _await_flip(self, api: C64Backend) -> bool:
        """Hold the next frame until the IRQ has shown the last one, so it
        goes into the block that has left the screen. False when it never
        did, and the last frame is then withdrawn: the IRQ holds it for as
        long as the copy that feeds it has not finished."""
        if not self._armed:
            return True
        deadline = time.monotonic() + COMMIT_WAIT_TIMEOUT_S
        while api.read_memory(_READY_ADDR, 1) != b"\0":
            if time.monotonic() >= deadline:
                api.write_memory(f"{_READY_ADDR:04X}", "00")
                self._armed = False
                self._shown = 1 - self._shown
                self._log_failed_copy()
                return False
            time.sleep(COMMIT_POLL_INTERVAL_S)
        return True

    def _await_copy(self, api: C64Backend, started: float) -> bool:
        time.sleep(max(0.0, started + HALF_COPY_S - time.monotonic()))
        while api.read_memory(DMA_COUNT, 2) != b"\0\0":
            if time.monotonic() >= started + DMA_WAIT_S:
                self._log_failed_copy()
                return False
        return True

    def _log_failed_copy(self) -> None:
        if self._failure_logged:
            return
        self._failure_logged = True
        log.warning("%s: a copy into the Kawari's video memory did not finish", self.name)
