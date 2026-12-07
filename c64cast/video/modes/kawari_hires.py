"""Pictures with any of 16 colors at every pixel, drawn by a VIC-II Kawari."""

from __future__ import annotations

import logging
import time
from itertools import pairwise
from typing import Any, ClassVar, NamedTuple

import numpy as np

from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import VIC
from c64cast.hw.kawari import (
    DMA_COUNT,
    DMA_WAIT_S,
    HIRES_160X200,
    HIRES_320X200,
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

PART_BYTES = 8000
# Where a frame's parts are staged, in turn: VIC bank 1 above the DAC audio
# ring, and bank 3 under the KERNAL. The Kawari's copy reads C64 RAM through
# the VIC's address path, so the char ROM would shadow $x1000 of banks 0 and 2.
STAGING_ADDRS = (0x6000, 0xE000)
# How long copying a part takes, so it is not polled for before it can be done.
PART_COPY_S = 0.0125
_READY_ADDR = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY
# Display on, 25 rows, the kernal's text-mode default.
_D011_TEXT = 0x1B


class FramePart(NamedTuple):
    """A stretch of a frame: the writes that stage it in C64 RAM at
    `staged_at`, and the `count` bytes from `offset` that it fills."""

    writes: list[Span]
    staged_at: int
    offset: int
    count: int


class KawariHiresDisplayMode(PackedPixelDisplayMode):
    """Each pixel any of the 16 colors, from a Kawari's video memory.

    A frame crosses C64 RAM in parts of up to `PART_BYTES`, and the Kawari copies each
    into whichever of two video memory blocks is off screen; a raster IRQ then
    flips to it. A frame the same as the last one is not sent again."""

    hires_mode: ClassVar[int]
    # The two values of $D038 the picture flips between, and how much video
    # memory each step of that register moves it by.
    blocks: ClassVar[tuple[int, int]]
    block_bytes: ClassVar[int]

    def __init__(self, **picture: Any):
        super().__init__(**picture)
        self._kawari: Kawari | None = None
        self._hooked = False
        self._shown = 0
        # The last frame armed, or None when it may not have got there whole.
        self._sent: np.ndarray | None = None
        # The frame before it, which the block the next one goes to holds.
        self._hidden_frame: np.ndarray | None = None
        self._armed = False
        self._failure_logged = False

    @property
    def frame_bytes(self) -> int:
        width, height = self.frame_target_size
        return width * height // 2

    @property
    def cues_palette_changes(self) -> bool:
        return self._hooked

    def setup(self, api: C64Backend) -> None:
        super().setup(api)
        found = api.kawari
        if found is None or not found.info.has_hires:
            raise RuntimeError(
                f"display = '{self.name}' needs a VIC-II Kawari with its hires modes, "
                "and none was found on this machine"
            )
        if api.profile.family != "tr":
            # Every copy and flip is waited on by reading the C64, and an
            # Ultimate II+ answers each read with a REST round trip.
            raise RuntimeError(
                f"display = '{self.name}' needs a TeensyROM+ connection: it reads "
                "the C64 to wait on every copy, and only the TeensyROM+ reads fast enough"
            )
        self._kawari = found
        self._hooked = True
        self._shown = 0
        self._forget_frames()
        self._armed = False
        self._palette_cue = 0
        mask_irq_sources(api, drain_reu_copy=api.profile.supports_reu)
        api.write_memory(f"{VIC.D020_BORDER:04X}", "00")
        # Bit 7 is bit 8 of the raster compare. The TeensyROM+ boot can leave
        # it set, which moves the flip IRQ's line off the bottom of the frame.
        api.write_memory(f"{VIC.D011_CONTROL_1:04X}", f"{_D011_TEXT:02X}")
        for block in self.blocks:
            if not found.fill_vram(block * self.block_bytes, self.frame_bytes, 0):
                raise RuntimeError("the Kawari did not clear its video memory")
        if not found.enter_hires(self.hires_mode, self.blocks[self._shown]):
            raise RuntimeError(f"the Kawari would not enter its {self.name} mode")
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
        if self._already_sent(pixels):
            if not self._await_flip(api):
                self._forget_frames()
            return
        parts = self._parts(api, pixels)
        last_frame = self._sent
        self._forget_frames()
        mark = api.write_loss_mark()
        # The only copy of the last frame that can still be running is its
        # final part's, which reads the other staging area.
        for part in parts[:1]:
            api.write_spans(part.writes)
        if not self._await_flip(api):
            return
        hidden = 1 - self._shown
        block = self.blocks[hidden]
        with self._kawari.frame_copies():
            for part, following in pairwise(parts):
                api.write_spans(self._copy(block, part))
                started = time.monotonic()
                api.write_spans(following.writes)
                if not self._await_copy(api, started) or api.writes_lost_since(mark):
                    return
            final = [span for part in parts[-1:] for span in self._copy(block, part)]
            arm = arming_span(bytes([block, 1]), cue=self._take_palette_cue())
            api.write_spans([*final, arm])
        if api.writes_lost_since(mark):
            return
        self._sent, self._hidden_frame = pixels.copy(), last_frame
        self._armed = True
        self._shown = hidden

    def _already_sent(self, pixels: np.ndarray) -> bool:
        if self._palette_cue or self._sent is None:
            return False
        return np.array_equal(self._sent, pixels)

    def _forget_frames(self) -> None:
        self._sent = self._hidden_frame = None

    def _parts(self, api: C64Backend, pixels: np.ndarray) -> list[FramePart]:
        """What has to be staged and copied to turn the hidden block into
        `pixels`. Parts next to each other use different staging areas, and
        the first a different one from the last frame's final part."""
        raise NotImplementedError

    def _copy(self, block: int, part: FramePart) -> list[Span]:
        dest = block * self.block_bytes + part.offset
        return dram_copy_spans(part.staged_at, dest, part.count)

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
        self._armed = False
        return True

    def _await_copy(self, api: C64Backend, started: float) -> bool:
        time.sleep(max(0.0, started + PART_COPY_S - time.monotonic()))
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


class Kawari160DisplayMode(KawariHiresDisplayMode):
    """160x200, where only the bytes that changed cross the link."""

    name = "kawari160"
    frame_target_size = (160, 200)
    hires_mode = HIRES_160X200
    # Clear of block 0, whose first 256 bytes are the overlay, and of block 3,
    # where a shot's palette is staged (kawari.PALETTE_SLOT).
    blocks = (1, 2)
    block_bytes = 0x4000

    def _parts(self, api: C64Backend, pixels: np.ndarray) -> list[FramePart]:
        """Each half has a staging area to itself, which still holds that half
        of the last frame."""
        parts = []
        for offset, address in zip((0, PART_BYTES), STAGING_ADDRS, strict=True):
            half = pixels[offset : offset + PART_BYTES]
            if self._sent is None:
                writes = [(address, half.tobytes())]
            else:
                staged = self._sent[offset : offset + PART_BYTES]
                writes = changed_spans(staged, half, address, api.span_window_bytes)
            parts.append(FramePart(writes, address, offset, PART_BYTES))
        return parts


class Kawari320DisplayMode(KawariHiresDisplayMode):
    """320x200, where the link carries everything from the first byte that
    differs from the hidden block's frame to the last, so a letterboxed
    video's bars are not sent."""

    name = "kawari320"
    frame_target_size = (320, 200)
    hires_mode = HIRES_320X200
    # The first picture starts under the overlay, which only redirects accesses
    # made with FLAGS_OVERLAY set; the second ends below kawari.PALETTE_SLOT.
    blocks = (0, 1)
    block_bytes = 0x8000

    def __init__(self, **picture: Any):
        super().__init__(**picture)
        self._next_area = 0

    def _parts(self, api: C64Backend, pixels: np.ndarray) -> list[FramePart]:
        start, end = 0, self.frame_bytes
        if self._hidden_frame is not None:
            changed = np.flatnonzero(pixels != self._hidden_frame)
            start, end = (int(changed[0]), int(changed[-1]) + 1) if changed.size else (0, 0)
        parts = []
        for offset in range(start, end, PART_BYTES):
            data = pixels[offset : min(offset + PART_BYTES, end)].tobytes()
            address = STAGING_ADDRS[self._next_area]
            self._next_area = 1 - self._next_area
            parts.append(FramePart([(address, data)], address, offset, len(data)))
        return parts
