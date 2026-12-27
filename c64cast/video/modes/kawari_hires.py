"""Pictures with any of 16 colors at every pixel, drawn by a VIC-II Kawari."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import Any, ClassVar, NamedTuple

import numpy as np

from c64cast.audio.sampler import SAMPLER_LINK_BUDGET
from c64cast.hw.backend import C64Backend, HardwareProfile
from c64cast.hw.c64 import VIC, cpu_clock, cycles_per_frame
from c64cast.hw.kawari import (
    DMA_COUNT,
    DMA_WAIT_S,
    HIRES_160X200,
    HIRES_320X200,
    Kawari,
    dram_copy_spans,
)
from c64cast.hw.spans import Span, changed_spans
from c64cast.video import frame_delta
from c64cast.video.modes_irq import (
    FRAME_TRACKER_ADDR,
    KAWARI_DELTA_OFF_ARMED,
    KAWARI_DELTA_OFF_HOLD,
    KAWARI_DELTA_TRACKER_LEN,
    KAWARI_DELTA_WALKER_ADDR,
    KAWARI_HIRES_FLIP_IRQ_HANDLER,
    KAWARI_HIRES_TRACKER_LEN,
    KAWARI_HIRES_TRACKER_OFF_READY,
    KAWARI_MAX_RUN_BYTES,
    KAWARI_REU_SLOTS_BYTES,
    arming_span,
    install_bank_swap_irq,
    kawari_delta_code,
    kawari_delta_tracker,
    kawari_irq_budget_bytes,
    kawari_reu_base,
    kawari_reu_slot,
    kawari_run_cost_bytes,
    mask_irq_sources,
    reu_chunk_bytes,
    uninstall_bank_swap_irq,
)

from .bitmap import COMMIT_POLL_INTERVAL_S, COMMIT_WAIT_TIMEOUT_S
from .char import clear_char_screen
from .packed import PackedComposeBuffers, PackedPixelDisplayMode

log = logging.getLogger(__name__)

PART_BYTES = 8000
# Where a frame's parts are staged, in turn: above the DAC audio ring, and where
# the bitmap modes draw. The Kawari's copy reads C64 RAM through the VIC's
# address path, so the char ROM would shadow $x1000 of banks 0 and 2, and a
# TeensyROM+ loses some of the bytes it writes to RAM that has a ROM over it.
STAGING_ADDRS = (0x6000, 0x2000)
# How long copying a part takes, so it is not polled for before it can be done.
PART_COPY_S = 0.0125
_READY_ADDR = FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY
# Display on, 25 rows, the kernal's text-mode default.
_D011_TEXT = 0x1B
_ARMED_ADDR = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_ARMED
_HOLD_ADDR = FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_HOLD
# How long an IRQ that started before the hold landed can still use the
# Kawari's registers: the walk and the copy it starts last fit in a field at
# 50 Hz, and the flush ahead of this wait has seen the hold land.
HOLD_SETTLE_S = 0.06
# A TeensyROM+ drives a Kawari's copies from the host at about 20 kawari160
# frames a second, and nothing has yet measured the REU path there against
# that. True sends its frames through the REU, where the REU fits them.
REU_TRANSPORT_ON_TEENSYROM = False
# Through the REU a delta applies to the frame two before it, so a block that
# missed a frame stays wrong until a keyframe reaches it. Every this many
# frames, each block gets one.
KEYFRAME_INTERVAL = 16
# Each run costs the C64 as much as dozens of bytes do
# (kawari_run_cost_bytes), so past this many the narrowest gaps between runs
# are sent instead.
KAWARI_MAX_RUNS = 128
# Against the general sampler budget, not KAWARI_SAMPLER_LINK_BUDGET: the
# 16-bit 16 kHz ring was measured on time beside frames paced to this share,
# and no tighter pacing has been measured.
VIDEO_LINK_SHARE = 1 - SAMPLER_LINK_BUDGET


class FramePace(NamedTuple):
    """How long a frame keeps the link busy within its share, and the fields
    the C64 takes to walk it and flip, and how long those take."""

    link_s: float
    fields: int
    c64_s: float

    @property
    def interval_s(self) -> float:
        return max(self.link_s, self.c64_s)


class FramePart(NamedTuple):
    """A stretch of a frame: the writes that stage it in C64 RAM at
    `staged_at`, and the `count` bytes from `offset` that it fills."""

    writes: list[Span]
    staged_at: int
    offset: int
    count: int


class KawariHiresDisplayMode(PackedPixelDisplayMode):
    """Each pixel any of the 16 colors, from a Kawari's video memory.

    A frame goes into whichever of two video memory blocks is off screen, and
    a raster IRQ then flips to it. A frame the same as the last one is not
    sent again.

    Over a TeensyROM+ a frame crosses C64 RAM in parts of up to `PART_BYTES`,
    and the host stages each part and waits on its copy. Over an Ultimate,
    which cannot read the C64 while a picture plays, the host writes the runs
    a frame changed into the REU (`frame_delta`), and the C64 copies and flips
    them itself (`modes_irq.kawari_delta_code`)."""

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
        self._api: C64Backend | None = None
        self._c64_copies = False
        self._frame_number = 0
        # Through the REU: the frames armed last, by number, while a delta
        # can still be based on them.
        self._armed_frames: dict[int, np.ndarray] = {}
        self._keyframes_due = 0
        self._since_keyframes = 0
        self._link_free_at = 0.0
        self._irq_budget_bytes = 0
        self._run_cost_bytes = 0
        self._reu_base = 0

    @property
    def frame_bytes(self) -> int:
        width, height = self.frame_target_size
        return width * height // 2

    @property
    def hooks_irq(self) -> bool:
        return self._hooked

    @property
    def cues_palette_changes(self) -> bool:
        return self._hooked and not self._c64_copies

    def setup(self, api: C64Backend) -> None:
        super().setup(api)
        found, reu_base = require_kawari_hires(api, self.name)
        c64_copies = reu_base is not None
        self._reu_base = reu_base or 0
        self._kawari = found
        self._api = api
        self._c64_copies = c64_copies
        self._hooked = True
        self._shown = 0
        self._frame_number = 0
        self._link_free_at = 0.0
        self._forget_frames()
        self._armed = False
        self._palette_cue = 0
        mask_irq_sources(api, drain_reu_copy=api.profile.supports_reu)
        # The text screen shows until the Kawari's own mode covers it.
        clear_char_screen(api)
        api.write_memory(f"{VIC.D018_MEMORY:04X}", f"{VIC.D018_CHAR_DEFAULT:02X}")
        # Bit 7 is bit 8 of the raster compare. The TeensyROM+ boot can leave
        # it set, which moves the flip IRQ's line off the bottom of the frame.
        api.write_memory(f"{VIC.D011_CONTROL_1:04X}", f"{_D011_TEXT:02X}")
        for block in self.blocks:
            if not found.fill_vram(block * self.block_bytes, self.frame_bytes, 0):
                raise RuntimeError("the Kawari did not clear its video memory")
        if not found.enter_hires(self.hires_mode, self.blocks[self._shown]):
            raise RuntimeError(f"the Kawari would not enter its {self.name} mode")
        if not c64_copies:
            install_bank_swap_irq(
                api,
                KAWARI_HIRES_FLIP_IRQ_HANDLER,
                KAWARI_HIRES_TRACKER_LEN,
                audio_pump_active=False,
            )
            return
        chunk_bytes = reu_chunk_bytes(api.profile, nmi_audio=self.nmi_audio)
        code = kawari_delta_code(
            self.blocks,
            self.block_bytes,
            reu_base=self._reu_base,
            chunk_bytes=chunk_bytes,
            verify=api.profile.reu_register_writes_unreliable,
        )
        self._irq_budget_bytes = kawari_irq_budget_bytes(chunk_bytes)
        self._run_cost_bytes = kawari_run_cost_bytes(chunk_bytes)
        api.write_memory_file(f"{KAWARI_DELTA_WALKER_ADDR:04X}", code.walker)
        install_bank_swap_irq(
            api,
            code.handler,
            KAWARI_DELTA_TRACKER_LEN,
            audio_pump_active=False,
            tracker_init=kawari_delta_tracker(self.blocks[self._shown]),
        )
        found.copies_driven_by_the_c64(self._copies_held)

    def teardown(self, api: C64Backend) -> None:
        if not self._hooked:
            return
        self._hooked = False
        if self._kawari is not None and self._c64_copies:
            self._kawari.copies_driven_by_the_c64(None)
        uninstall_bank_swap_irq(api, drain_reu_copy=self._c64_copies)
        if self._kawari is not None:
            self._kawari.leave_hires()
        api.invalidate_cache()

    def paint_shown_rows(self, api: C64Backend, top: int, rows: np.ndarray) -> None:
        """Put up to `PART_BYTES` of packed `rows` into the picture on screen,
        from line `top`. Only between setup and the first push: the staging
        area and the block on screen are then no frame's."""
        assert self._kawari is not None
        offset = top * self.frame_target_size[0] // 2
        staged_at = STAGING_ADDRS[0]
        part = FramePart([(staged_at, rows.tobytes())], staged_at, offset, len(rows))
        with self._kawari.frame_copies():
            api.write_spans([*part.writes, *self._copy(self.blocks[self._shown], part)])
            api.flush()
            if self._c64_copies:
                # Timed, because polling the count over an Ultimate is a REST
                # read, and the sampler may already be filling its ring.
                time.sleep(PART_COPY_S)
            else:
                self._await_copy(api, time.monotonic())

    def push(self, api: C64Backend, buffers: PackedComposeBuffers) -> None:
        assert self._kawari is not None
        pixels = buffers["pixels"]
        if self._c64_copies:
            self._push_through_the_reu(api, pixels)
            return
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

    def _push_through_the_reu(self, api: C64Backend, pixels: np.ndarray) -> None:
        """Write the runs that turn the frame two before into this one into
        the next REU slot, in one write, and arm its number. A frame that
        comes before the link and the C64 are done with the last is dropped."""
        assert self._kawari is not None
        newest = self._armed_frames.get(self._frame_number)
        if newest is not None and np.array_equal(newest, pixels):
            return
        now = time.monotonic()
        if now < self._link_free_at:
            return
        if self._since_keyframes >= KEYFRAME_INTERVAL:
            self._keyframes_due = len(self.blocks)
            self._since_keyframes = 0
        number = (self._frame_number + 1) & 0xFF
        base_number = (number - 2) & 0xFF
        base = None if self._keyframes_due else self._armed_frames.get(base_number)
        payload = frame_delta.encode(
            base,
            pixels,
            number=number,
            base_number=base_number,
            max_runs=KAWARI_MAX_RUNS,
            max_run_bytes=KAWARI_MAX_RUN_BYTES,
            cost=lambda size, runs: self._pace(api.profile, size, runs).interval_s,
        )
        mark = api.write_loss_mark()
        with self._kawari.frame_copies():
            api.reu_write(kawari_reu_slot(self._reu_base, number), payload)
            api.write_memory(f"{_ARMED_ADDR:04X}", f"{number:02X}")
        self._frame_number = number
        head = frame_delta.header(payload)
        pace = self._pace(api.profile, len(payload), head.runs)
        self._link_free_at = now + pace.interval_s
        log.debug(
            "%s frame %d%s: %d bytes, %d runs; link %.1f ms, C64 %d fields (%.1f ms); "
            "next in %.1f ms",
            self.name,
            number,
            " (keyframe)" if head.keyframe else "",
            len(payload),
            head.runs,
            pace.link_s * 1e3,
            pace.fields,
            pace.c64_s * 1e3,
            pace.interval_s * 1e3,
        )
        if api.writes_lost_since(mark):
            self._forget_frames()
            return
        previous = (number - 1) & 0xFF
        self._armed_frames = {n: f for n, f in self._armed_frames.items() if n == previous}
        self._armed_frames[number] = pixels.copy()
        self._since_keyframes += 1
        self._keyframes_due = max(0, self._keyframes_due - 1)

    def _pace(self, profile: HardwareProfile, size: int, runs: int) -> FramePace:
        """What a payload of `size` bytes in `runs` runs costs the link, with
        its arming, and the C64, to walk and flip."""
        link_s = (profile.write_cost_s(size) + profile.write_cost_s(1)) / VIDEO_LINK_SHARE
        work = size + runs * self._run_cost_bytes
        fields = -(-work // self._irq_budget_bytes) + 1
        field_s = cycles_per_frame(profile.system) / cpu_clock(profile.system)
        return FramePace(link_s, fields, fields * field_s)

    @contextmanager
    def _copies_held(self) -> Iterator[None]:
        """Keep the C64 off the Kawari's registers: no part is fetched or
        copied, and no frame flips, until this exits."""
        api = self._api
        assert api is not None
        api.write_memory(f"{_HOLD_ADDR:04X}", "01")
        api.flush()
        time.sleep(HOLD_SETTLE_S)
        try:
            yield
        finally:
            api.write_memory(f"{_HOLD_ADDR:04X}", "00")

    def _already_sent(self, pixels: np.ndarray) -> bool:
        if self._palette_cue or self._sent is None:
            return False
        return np.array_equal(self._sent, pixels)

    def _forget_frames(self) -> None:
        self._sent = self._hidden_frame = None
        self._armed_frames = {}
        self._since_keyframes = 0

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


def reu_transport(profile: HardwareProfile) -> bool:
    """Whether frames cross as runs written to the REU, which the C64 applies
    itself, rather than as parts the host stages and copies."""
    if profile.family == "ultimate":
        return True
    return (
        REU_TRANSPORT_ON_TEENSYROM
        and profile.family == "tr"
        and profile.supports_reu
        and profile.reu_size_bytes is not None
        and kawari_reu_base(profile.reu_size_bytes) is not None
    )


def require_kawari_hires(api: C64Backend, name: str) -> tuple[Kawari, int | None]:
    """The Kawari that shows display mode `name` on this machine, and where in
    the REU its frame slots start, or None when the host stages the parts.
    Raises RuntimeError, worded for the user, when the machine cannot show it.

    On an Ultimate this reads the REU's settings over REST."""
    found = api.kawari
    if found is None or not found.info.has_hires:
        raise RuntimeError(
            f"display = '{name}' needs a VIC-II Kawari with its hires modes, "
            "and none was found on this machine"
        )
    if api.profile.family not in ("ultimate", "tr"):
        raise RuntimeError(f"display = '{name}' needs a TeensyROM+ or an Ultimate II+ connection")
    return found, _slot_base(api, name) if reu_transport(api.profile) else None


def _slot_base(api: C64Backend, name: str) -> int:
    """Where the frame slots start in the REU the C64 has."""
    from c64cast.hw.hw_provision import reu_bytes

    size = reu_bytes(api)
    if size is None:
        raise RuntimeError(
            f"display = '{name}' stages its frames in the REU, and the REU is not "
            "enabled or its size could not be read (F2 -> C64 and Cartridge "
            "Settings -> RAM Expansion Unit)"
        )
    base = kawari_reu_base(size)
    if base is None:
        raise RuntimeError(
            f"display = '{name}' stages its frames in the REU, and a {size >> 10} KiB "
            f"REU cannot hold its {KAWARI_REU_SLOTS_BYTES >> 10} KiB of frame slots "
            "(F2 -> C64 and Cartridge Settings -> REU Size: 512 KB or more)"
        )
    return base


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
