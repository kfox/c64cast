"""TeensyROM+ backend — the TR-family implementation of `C64Backend`.

Implements the same duck-typed surface the rest of c64cast depends on, on
top of the TR token protocol ([teensyrom_dma.py](teensyrom_dma.py)):

  * **Writes** (`write_memory*`, `write_regs`, `write_region`) ride the
    shared `BufferedWriteBackend` delta-cache path; `_emit` splits each push
    into WriteC64Mem segments and waits for the per-segment ack.
  * **reset** maps to ResetC64Token; **run_prg** is synthesized from
    PostFile (upload to SD/USB) + LaunchFile; **probe** uses Ping.
  * **read_memory** rides ReadC64Mem (`0x64FD`), added in the cycle-clean TR+
    firmware (v0.7.2.5). `__init__` probes for the token at connect and
    downgrades `supports_read` if the connected build lacks it. That flag is
    the module-wide proxy for "new enough firmware".
  * **run_sid_player / cue_song_reinit** ride the shared `_SidPlayerMixin`
    orchestration (parse / layout / build / divider auto-tune); only the kick
    differs — a `$0314` vector-swap, not LaunchFile. Audio start is deferrable
    (`defer_audio` / `begin_sid_audio`) so WaveformScene paints the scope
    first. Gated on `supports_read`; older firmware raises
    `BackendCapabilityError`. See `_launch_sid_player`.
  * **dump_char_rom** rides the shared `_StubRunnerBackend` orchestration and
    the same `$0314` vector-swap kick. See `_kick_char_rom_dump`.
  * **reu_write** rides WriteREU (`0x64FA`, TR+ firmware with REU host
    writes), which `run_basic_clear_loop` probes once its launch has started
    REU emulation. Callers gate on `profile.supports_reu`, which the probe
    grants; without the command or with REU emulation off it stays False and
    every REU path keeps to host DMA. See `reu_write` for the offset fold.

The semantic helpers (`silence_sid`, `restore_kernal_irq_vector`,
`disable_case_switch`) are inherited from `BufferedWriteBackend` — they're pure
writes on the standard C64 map.

See docs/architecture/hardware-io.md#teensyrom_apipy--the-teensyrom-backend.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace

from .api import (
    _build_basic_sys_stub,
    _PlayerLayout,
    _SidLaunch,
    _SidPlayerMixin,
    _StubRunnerBackend,
)
from .backend import (
    BackendCapabilityError,
    DacPacing,
    HardwareProfile,
    LinkError,
    NmiSampleStore,
    printable_device_text,
    read_program_file,
)
from .c64 import DEFAULT_DAC_SAMPLE_RATE, LOCKED_BITMAP_DAC_SAMPLE_RATE, SCREEN, VECTORS
from .spans import Span
from .teensyrom_dma import (
    DRIVE_SD,
    DRIVE_USB,
    SNOOP_IN_USE,
    SPANS_FIELD_MAX,
    SPANS_MAX,
    SPANS_SEGMENT_BYTES,
    ReuProbe,
    SpansProbe,
    TRClient,
    TRError,
    TRNak,
    TRSpansRefused,
    TRTransport,
    span_touches_cart_io,
)

log = logging.getLogger(__name__)

# After WriteC64Spans is refused at its token (the bus is held: REU emulation
# running, or the C64 paused), sliced writes are not asked for again until the
# back-off has passed; each refusal costs ~0.3 s of reading the firmware's
# refusal text over USB serial, with the link held. The back-off doubles per
# refusal in a row and an accepted command clears it, so a held bus costs one
# refusal per 16 s at the cap, and a bus that comes free is sliced again
# within one back-off.
SPANS_REFUSED_BACKOFF_MIN_S = 1.0
SPANS_REFUSED_BACKOFF_MAX_S = 16.0

# The only slice shape the sliced tempo was measured at (the config default),
# and what it measured; see dac_bitmap_tempo.
_SLICED_TEMPO_SHAPE = (32, 40)
_SLICED_TEMPO = 0.97
# Locked slices lose no NMI ticks, so the ring drains in real time (measured NTSC
# clock/wall: 0.9999 MultiHires, 0.9997 PETSCII).
_LOCKED_TEMPO = 1.0
# REU-staged frames never cross the link, so the slices that cap a locked
# bitmap video at 10 kHz carry only the audio ring, and 12 kHz holds the full
# frame rate. The NMI player still loses a few ticks to the REU copies
# (measured NTSC clock/wall: 0.9923 MultiHires, 0.9921 Hires).
_STAGED_LOCKED_TEMPO = 0.992
# The same with the audio ring written in WriteC64Mem halts (measured NTSC
# clock/wall: 0.982 MultiHires).
_STAGED_UNLOCKED_TEMPO = 0.98

# A locked slice halts the 6510 for its bytes plus the firmware's assert,
# re-align and release cycles. Below the floor a slice no longer pays for its
# three round trips, and the writes go on unlocked.
_LOCKED_SLICE_OVERHEAD_CYCLES = 5
_LOCKED_SLICE_MIN_BYTES = 8
# The slices one `write_spans` command carries while the sample player runs.
# The audio worker's ring writes wait behind each command, at about 0.15 ms a
# slice; of the sizes tried, this one kept them most even.
_SPANS_COMMAND_SLICES = 48
# With no sample player to spare, a span is written whole, and a list entry
# costs about as much as carrying this many unchanged bytes.
_WHOLE_SPAN_WINDOW_BYTES = 64
# How many NMI periods a locked slice waits for a store before starting anyway.
_LOCKED_STORE_WAIT_PERIODS = 2

# WriteREU's refusal from firmware that has the command, at the menu or with
# Special IO set to something other than an REU.
_REU_EMULATION_OFF = "REU emulation is off"


class TRReuWriteError(LinkError):
    """A WriteREU did not land: the link failed, or the firmware refused it
    (REU emulation stopped, say, because a launched program reset the C64)."""


# Where uploaded helper PRGs live on the TR's storage. PostFile auto-creates
# the directory; a dedicated folder keeps our files out of the user's roots.
_UPLOAD_DIR = "c64cast"
_SPIN_NAME = "spin.prg"
_CLEARLOOP_NAME = "clearloop.prg"

# Spin-stub idle, the fallback for firmware older than the cycle-clean DMA
# (pre-v0.7.2.5, i.e. `not profile.supports_read`): DMA'd to $C000 and entered
# by a launched BASIC `SYS 49152` stub. It parks the CPU with IRQs masked in a
# NOP sled that loops on itself, so a DMA-perturbed cycle lands somewhere in
# the sled and slides back to the JMP with no interpreter state to corrupt.
# $028D freezes with it — no physical-keyboard control on old firmware. The
# cycle-clean path launches api.BASIC_CLEAR_LOOP_PRG instead; see
# run_basic_clear_loop.
#   $C000 SEI            ; 78        mask IRQs
#   $C001 NOP × 252      ; EA…       glitch-tolerant sled
#   $C0FD JMP $C000      ; 4C 00 C0  loop forever
_SPIN_STUB_ADDR = 0xC000
_SPIN_STUB = bytes([0x78]) + bytes([0xEA]) * 252 + bytes([0x4C, 0x00, 0xC0])

# After ResetC64Token the TR reboots its menu + re-inits SD, which takes a few
# seconds; PostFile is refused (FailToken) until the menu handler is ready, so
# bring-up retries rather than trusting a fixed post-reset delay.
_BRINGUP_ATTEMPTS = 6
_BRINGUP_RETRY_S = 1.0

# After the SID player's $0314 vector-swap, give the next kernal IRQ a few ticks
# to run the re-INIT stub (JSR init → installs the PLAY handler) before the
# divider auto-tune samples CIA #1 and the post-swap read verifies $0314. ~5
# ticks at 60 Hz; matches cue_song_reinit's settle.
_SID_REINIT_SETTLE_S = 0.08

# LaunchFile acks and *then* streams its own console text back over the same
# link ("Remote Launch: / P: … / F: … / Resetting C64"), which a fixed sleep
# that guessed short let the next command's reply misalign with — on hardware
# the first post-launch command came back as the ASCII of "…mote Launch:"
# instead of an ack. drain_text re-arms on every chunk, so this waits for the
# stream to go quiet, and the loader's on-screen "RUNNING..." lands before the
# DMA screen-clear.
_LAUNCH_QUIET_S = 0.6

# Standard C64 screen RAM + dimensions, used to blank the boot banner / loader
# message the spin stub leaves on screen (it does not PRINT CHR$(147)).
_SCREEN_RAM = 0x0400
_SCREEN_CELLS = 1000
_SC_SPACE = 0x20

# BASIC program area + the pointers a hand-DMA'd program has to leave consistent
# (see _ensure_clear_loop_running): TXTTAB is where the program body goes, VARTAB
# ($2D/$2E) must end up just past it or RUN's CLR puts variables on top of the
# program. RUN is then typed as PETSCII into the kernal keyboard buffer.
_BASIC_TXTTAB = 0x0801
_BASIC_VARTAB = 0x002D
# CURLIN ($39/$3A) — the line number BASIC is currently executing. Read to tell
# "at the READY prompt" from "running the clear loop" (see _basic_is_at_ready).
# HW-measured, against the usual "$FF in the high byte means direct mode"
# summary: at READY this machine reads $0000 and in the clear loop $0014 (line
# 20), so both $0000 and a $FFxx high byte count as "not executing a line".
_BASIC_CURLIN = 0x0039
_BASIC_NO_LINE_HI = 0xFF
_RUN_RETURN = bytes([0x52, 0x55, 0x4E, 0x0D])  # R U N + RETURN
# BASIC has to notice the keystrokes (60 Hz kernal scan), tokenize RUN, and get
# into the loop before the state probe can see it.
_RUN_SETTLE_S = 0.5


def _span_batches(spans: Sequence[Span], slice_bytes: int) -> Iterator[list[Span]]:
    """`spans` in order, cut into lists one WriteC64Spans each can carry. A
    span longer than a command's room is split, on a slice boundary."""
    piece = slice_bytes or SPANS_SEGMENT_BYTES
    batch: list[Span] = []
    room = _SPANS_COMMAND_SLICES if slice_bytes else SPANS_MAX
    left = room
    for address, data in spans:
        while data:
            if left == 0 or len(batch) == SPANS_MAX - 1:
                yield batch
                batch, left = [], room
            part, data = data[: left * piece], data[left * piece :]
            batch.append((address, part))
            address += len(part)
            left -= -(-len(part) // piece)
    if batch:
        yield batch


class TeensyROMBackend(_SidPlayerMixin, _StubRunnerBackend):
    def __init__(
        self,
        transport: TRTransport,
        *,
        profile: HardwareProfile,
        storage: str = "sd",
        dma_slicing: str = "off",
        dma_slice_bytes: int = 0,
        dma_slice_gap_us: int = 0,
    ):
        super().__init__()
        self.profile = profile
        self._drive = DRIVE_SD if storage.lower() == "sd" else DRIVE_USB
        self.tr = TRClient(transport)
        # connect() raises TRError on a bad port / unreachable listener; the
        # CLI renders that into a user-actionable message.
        self.tr.connect()
        # The profile declares read support at the protocol level, but a given
        # device may run pre-v0.7.2.5 firmware lacking the token.
        if self.profile.supports_read and not self._probe_read():
            self.profile = replace(self.profile, supports_read=False)
            log.info(
                "TR firmware lacks ReadC64Mem — physical-keyboard control "
                "disabled (use the control plane); upgrade to fw >= v0.7.2.5"
            )
        # (slice_bytes, gap_us) while WriteC64Spans carries writes; None keeps
        # every write on WriteC64Mem, which is all a regular TR or pre-v0.9 TR+
        # firmware has.
        self._spans: tuple[int, int] | None = None
        self._nmi_consumer = False
        # Whether the firmware can start slices on a sample store, and the
        # (store address, slice bytes, wait us) of the lock while a noted
        # consumer has one; None writes as _spans says.
        self._lock_capable = False
        self._lock: tuple[int, int, int] | None = None
        self._lock_lost = False
        # Only "on" slices without the lock: unlocked slices still lose ticks,
        # and their lower throughput drops short-lived bitmap frames.
        self._slice_unlocked = dma_slicing == "on"
        # Whether the last WriteC64Spans asked for was refused because the bus
        # is held, and when to ask again. Written only under _spans_lock, which
        # is held from the back-off check through the ask to its recorded
        # outcome, so every ask sees what the one before it learned. TRClient's
        # own lock orders the asks on the link but is released before the
        # outcome is noted, which let two threads ask for one hold and record
        # outcomes in the opposite order to the link. Reads outside it (the
        # tempo, _emit's first look) are only hints.
        self._spans_lock = threading.Lock()
        self._spans_held = False
        self._spans_retry_at = 0.0
        self._spans_backoff_s = SPANS_REFUSED_BACKOFF_MIN_S
        self._reu_probed = False
        if dma_slicing != "off":
            self._spans = self._resolve_spans(dma_slicing, dma_slice_bytes, dma_slice_gap_us)
            if self._spans is not None and dma_slicing in ("auto", "locked"):
                self._lock_capable = self._probe_lock(dma_slicing)
                if not self._lock_capable:
                    self._spans = None
            if self._spans is not None:
                log.info("TR writes: %s", self.describe_writes())

    def _probe_read(self) -> bool:
        """Confirm the connected firmware answers ReadC64Mem. Reads 2 bytes of
        KERNAL ROM ($FFFC reset vector — always mapped, value-stable) and only
        checks the round-trip succeeds; older builds NAK/timeout the unknown
        token. Best-effort: any failure -> no read support. A refusal does not
        put the client's link out of step, but old firmware reads the four
        argument bytes after an unknown token as commands of its own, so the
        next command resyncs to discard their replies."""
        try:
            data = self.tr.read_segment(0xFFFC, 2)
            return len(data) == 2
        except (OSError, TRError) as e:
            log.debug("TR read-capability probe failed (%s); assuming no read", e)
            self.tr.leave_out_of_step()
            return False

    def _resolve_spans(self, mode: str, slice_bytes: int, gap_us: int) -> tuple[int, int] | None:
        try:
            probe = self.tr.probe_spans()
        except (OSError, TRError) as e:
            log.debug("TR WriteC64Spans probe failed (%s); assuming absent", e)
            probe = SpansProbe.ABSENT
        # At slice 0 no WriteC64Spans is ever sent, so there is no ask to put off.
        if probe is SpansProbe.HELD and slice_bytes != 0:
            with self._spans_lock:
                self._note_spans_refused("WriteC64Spans probe: bus held")
        if probe is not SpansProbe.ABSENT:
            if mode == "on" and slice_bytes != 0 and (slice_bytes, gap_us) != _SLICED_TEMPO_SHAPE:
                log.info(
                    "TR slice shape %d bytes / %d us was not measured for bitmap + DAC "
                    "tempo; an unset [audio].dac_bitmap_tempo_* starts from the "
                    "unsliced figure and follows the drain",
                    slice_bytes,
                    gap_us,
                )
            return slice_bytes, gap_us
        if mode in ("on", "locked"):
            log.warning(
                "[teensyrom].dma_slicing = %r but this firmware lacks WriteC64Spans "
                "(TR+ v0.9+) — writing with WriteC64Mem",
                mode,
            )
        return None

    def _probe_lock(self, mode: str) -> bool:
        try:
            capable = self.tr.probe_spans_lock()
        except (OSError, TRError) as e:
            capable, cause = False, f"the lock-to-store probe failed ({e})"
        else:
            # A held bus refuses the probe at its token, whatever the firmware
            # carries; at slice 0 a hold is not recorded, hence the either-or.
            cause = (
                "REU emulation or a pause held the bus at connect, so the "
                "lock-to-store probe could not run"
                if self._spans_held
                else "the lock-to-store probe was refused: the firmware lacks the "
                "flag, or REU emulation or a pause held the bus"
            )
        if not capable:
            log.log(
                logging.WARNING if mode == "locked" else logging.DEBUG,
                "[teensyrom].dma_slicing = %r but %s — writing with WriteC64Mem "
                "until the next connect",
                mode,
                cause,
            )
        return capable

    def describe_writes(self) -> str:
        """The write path `_resolve_spans` settled on, for the connect log and
        the diag tools' banners. At slice 0 no WriteC64Spans is ever sent."""
        if self._spans is None:
            return "WriteC64Mem"
        if self._lock_capable:
            return (
                "WriteC64Spans, each slice started on the NMI player's sample store and "
                "sized to its period, while an NMI consumer runs"
            )
        slice_bytes, gap_us = self._spans
        if slice_bytes == 0:
            return (
                f"WriteC64Mem in {SPANS_SEGMENT_BYTES}-byte halts while an NMI consumer "
                "runs (dma_slice_bytes = 0)"
            )
        return (
            f"WriteC64Spans, {slice_bytes}-byte slices, {gap_us} us gap, while an NMI "
            "consumer runs, for writes longer than one slice"
        )

    def dac_pacing(self, *, bitmap: bool, multicolor: bool, staged: bool = False) -> DacPacing:
        unsliced = super().dac_pacing(bitmap=bitmap, multicolor=multicolor)
        if not bitmap:
            return unsliced
        if self._writes_locked():
            if staged:
                return DacPacing(DEFAULT_DAC_SAMPLE_RATE, _STAGED_LOCKED_TEMPO, lowers_pitch=True)
            return DacPacing(LOCKED_BITMAP_DAC_SAMPLE_RATE, _LOCKED_TEMPO)
        if staged:
            return DacPacing(DEFAULT_DAC_SAMPLE_RATE, _STAGED_UNLOCKED_TEMPO, lowers_pitch=True)
        # Unlocked sliced writes lose ~3.5x fewer NMI ticks, so the ring drains
        # nearer real time (measured NTSC at 32 B / 40 us: 0.972 MultiHires,
        # 0.974 Hires). Any other shape, slice 0 (one 1 KiB halt per command)
        # and a held bus (writes go on WriteC64Mem) get the measured unsliced
        # figure rather than a guess between the two.
        if self._slice_unlocked and self._spans == _SLICED_TEMPO_SHAPE and not self._spans_held:
            return replace(unsliced, bitmap_tempo=_SLICED_TEMPO, lowers_pitch=True)
        return unsliced

    def _writes_locked(self) -> bool:
        return self._lock_capable and not self._lock_lost and not self._spans_held

    def _spans_backing_off(self) -> bool:
        return self._spans_held and time.monotonic() < self._spans_retry_at

    def _note_spans_refused(self, detail: object) -> None:
        """Remember a refusal and double the back-off. Caller holds _spans_lock."""
        first = not self._spans_held
        wait = self._spans_backoff_s
        self._spans_held = True
        self._spans_retry_at = time.monotonic() + wait
        self._spans_backoff_s = min(SPANS_REFUSED_BACKOFF_MAX_S, wait * 2)
        log.log(
            logging.INFO if first else logging.DEBUG,
            "%s; writing with WriteC64Mem, asking again in %.0f s",
            detail,
            wait,
        )

    def _clear_spans_refusal(self) -> bool:
        """Forget a remembered refusal; True when there was one. Caller holds
        _spans_lock."""
        was_held = self._spans_held
        self._spans_held = False
        self._spans_backoff_s = SPANS_REFUSED_BACKOFF_MIN_S
        return was_held

    def _ask_spans(
        self, batch: Sequence[Span], shape: tuple[int, int], lock_store: int | None = None
    ) -> bool:
        """One WriteC64Spans of `batch`, unless a refusal's back-off is still
        running. True when it landed; False when it was not asked for, or was
        refused, and nothing was written."""
        with self._spans_lock:
            if self._spans_backing_off():
                return False
            try:
                self.tr.write_spans(batch, *shape, lock_store=lock_store)
            except TRSpansRefused as e:
                self._note_spans_refused(e)
                return False
            except TRNak as e:
                if lock_store is None or SNOOP_IN_USE not in str(e):
                    raise
                # A cartridge handler took the bus snoop after the watch began.
                self._lock = None
                self._lock_lost = True
                log.info("TR refused a locked write (%s); writing with WriteC64Mem", e)
                return False
            if self._clear_spans_refusal():
                log.info("TR WriteC64Spans accepted again; slicing resumed")
            return True

    def note_nmi_consumer(self, active: bool, store: NmiSampleStore | None = None) -> None:
        # Slicing spares only an NMI consumer and costs ~2.4x in bulk
        # throughput, so with none running no write is sliced.
        self._nmi_consumer = active
        lock = self._lock_for(store) if active and self._lock_capable else None
        if lock is None and self._lock is None:
            if active:
                self._lock_lost = True
            return
        try:
            self.tr.sample_watch(None if lock is None else lock[0])
        except TRNak as e:
            # The board's one bus snoop belongs to something else (a
            # cartridge handler), so no store can be seen.
            log.info("TR cannot watch the sample store (%s); writing with WriteC64Mem", e)
            lock = None
        except (OSError, TRError) as e:
            log.debug("TR SampleWatch failed (%s); writing with WriteC64Mem", e)
            lock = None
        if active:
            self._lock_lost = lock is None
        self._lock = lock

    def note_nmi_period(self, store: NmiSampleStore) -> None:
        if self._lock is not None:
            self._lock = self._lock_for(store)
            self._lock_lost = self._lock is None

    @staticmethod
    def _lock_for(store: NmiSampleStore | None) -> tuple[int, int, int] | None:
        if store is None:
            return None
        slice_bytes = min(SPANS_FIELD_MAX, store.free_cycles - _LOCKED_SLICE_OVERHEAD_CYCLES)
        if slice_bytes < _LOCKED_SLICE_MIN_BYTES:
            return None
        wait_us = math.ceil(_LOCKED_STORE_WAIT_PERIODS * store.period_s * 1e6)
        return store.addr, slice_bytes, min(SPANS_FIELD_MAX, wait_us)

    _EMIT_WRITE_LABEL = "TR write"
    _EMIT_DEVICE_LABEL = "TR"

    def _emit(self, addr: int, payload: bytes) -> None:
        """Split `payload` into segments and push each, waiting on its ack —
        as sliced WriteC64Spans commands when the firmware has them, an NMI
        consumer is noted, the segment is longer than one halt (one slice, or
        one command at slice 0) and the write stays clear of cart IO; else as WriteC64Mem. Like the Ultimate's
        _emit, transient transport failures are absorbed (logged on the shared
        escalating ladder) rather than raised — a blip shouldn't crash the
        playlist."""
        spans = self._spans
        lock = self._lock if spans is not None and self._nmi_consumer else None
        lock_store = None
        if lock is not None:
            # WriteC64Mem's own handshake halts the 6510 for most of an NMI
            # period, so while the lock holds even a short write goes locked.
            lock_store, slice_bytes, wait_us = lock
            spans = slice_bytes, wait_us
            one_halt = 0
        else:
            if not self._slice_unlocked:
                spans = None
            # A write no longer than one halt (one slice, or one command at
            # slice 0) halts as long on WriteC64Mem, which spares two round trips.
            one_halt = (spans[0] or SPANS_SEGMENT_BYTES) if spans is not None else 0
        if spans is not None and (
            not self._nmi_consumer
            or span_touches_cart_io(addr, len(payload))
            or len(payload) <= one_halt
            or self._spans_backing_off()
        ):
            spans = None
        try:
            off, n = 0, len(payload)
            while off < n:
                step = self.tr.MAX_SEGMENT_BYTES if spans is None else SPANS_SEGMENT_BYTES
                chunk = payload[off : off + step]
                sliced = False
                if spans is not None and len(chunk) > one_halt:
                    sliced = self._ask_spans([(addr + off, chunk)], spans, lock_store)
                    if not sliced:
                        # Re-asking per segment, or per write, would pay the
                        # refusal's text drain each time the bus is still held.
                        spans = None
                if not sliced:
                    self.tr.write_segment(addr + off, chunk)
                self._stats["writes"] += 1
                off += len(chunk)
            self._note_emit_success()
        except (OSError, TRError) as e:
            self._note_emit_failure(addr, e)

    def _span_shape(self) -> tuple[tuple[int, int], int | None] | None:
        """(slice bytes, gap) and the lock store `write_spans` uses now, or
        None to send each span as a write of its own."""
        if self._spans is None or self._spans_backing_off():
            return None
        if self._slice_unlocked and self._spans[0] == 0:
            return None
        if not self._nmi_consumer:
            return (0, 0), None
        if self._lock is not None:
            lock_store, slice_bytes, wait_us = self._lock
            return (slice_bytes, wait_us), lock_store
        return (self._spans, None) if self._slice_unlocked else None

    @property
    def span_window_bytes(self) -> int:
        shape = self._span_shape()
        if shape is None:
            return super().span_window_bytes
        return shape[0][0] or _WHOLE_SPAN_WINDOW_BYTES

    def write_spans(self, spans: Sequence[Span]) -> None:
        shape = self._span_shape()
        if shape is None:
            super().write_spans(spans)
            return
        refused = False
        for batch in _span_batches(spans, shape[0][0]):
            # Re-asking per batch would pay the refusal's text drain each time.
            refused = refused or not self._send_span_batch(batch, *shape)
            if refused:
                super().write_spans(batch)

    def _send_span_batch(
        self, batch: list[Span], shape: tuple[int, int], lock_store: int | None
    ) -> bool:
        """False when the TR refused the command and wrote nothing. A failed
        one is counted as a loss, as `_emit` counts it."""
        try:
            if not self._ask_spans(batch, shape, lock_store):
                return False
            self._stats["writes"] += 1
            self._note_emit_success()
        except (OSError, TRError) as e:
            self._note_emit_failure(batch[0][0], e)
        for address, data in batch:
            self._stats["bytes"] += len(data)
            if self._listeners:
                self._notify(address, data)
        return True

    def flush(self) -> None:
        # Writes are acked, so the barrier is already satisfied.
        self.tr.flush()

    def close(self) -> None:
        self.tr.close()

    def format_write_latency(self) -> str | None:
        return self.tr.format_latency()

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        """Read `length` bytes from C64 `address` via ReadC64Mem, chunked at
        MAX_SEGMENT_BYTES. Returns the bytes, or **None** on any transport /
        protocol failure.

        Returning None (never raising) is a hard contract: keyboard.py and the
        menu poller call this every ~100 ms and rely on None meaning "couldn't
        tell" so a transient blip doesn't crash the playlist (parallel to the
        Ultimate's REST read). `timeout` is accepted for the C64Backend
        signature; the transport's own io_timeout governs the actual wait."""
        try:
            out = bytearray()
            off = 0
            while off < length:
                n = min(length - off, self.tr.MAX_SEGMENT_BYTES)
                out += self.tr.read_segment(address + off, n)
                off += n
            return bytes(out)
        except (OSError, TRError) as e:
            log.debug("TR read_memory $%04X failed: %s", address, e)
            return None

    def probe(self, timeout: float = 2.0) -> str | None:
        """Liveness probe via Ping; returns the TR's status line or None.

        `TRClient.ping()` -> `drain_text()` never raises on a timeout, so a
        hung or disconnected TR that sends back zero bytes returns "" rather
        than raising TRError — that "" must be treated as no answer, not
        papered over with a fabricated firmware-label string, or a genuinely
        dead device would be reported as alive."""
        try:
            return self.tr.ping() or None
        except TRError as e:
            log.debug("TR ping failed: %s", e)
            return None

    def describe_device(self, *, detailed: bool = False) -> str:
        """This board's identity for the connect-time log: ``"TeensyROM+
        12345678 (full firmware, serial /dev/cu.usbmodem12345678@2000000)"``.
        The USB serial number is the only per-unit identifier the TR exposes and
        a TCP-attached board offers none, so the link description carries the
        rest."""
        transport = self.tr.transport
        parts = ["TeensyROM+"]
        if serial_number := transport.serial_number:
            parts.append(printable_device_text(serial_number))
        parts.append(f"({self.tr.firmware} firmware, {transport.description})")
        return " ".join(parts)

    def reset(self) -> None:
        """Reset the C64 (boots to the TR menu). Best-effort: a failure logs
        but doesn't raise (mirrors the Ultimate's reset)."""
        self.invalidate_cache()
        try:
            self.tr.reset()
        except (OSError, TRError) as e:
            log.warning("TR reset failed: %s", e)
            return
        # A reset ends both holds the firmware refuses WriteC64Spans for (REU
        # emulation and a pause). Under _spans_lock, so an ask the link carried
        # before the reset records its refusal first rather than after.
        with self._spans_lock:
            self._clear_spans_refusal()

    def reu_write(self, reu_offset: int, data: bytes) -> None:
        """Bus-clean write into the TR+'s REU emulation at `reu_offset`.

        The offset is folded by the REU's size mask, splitting a write that
        crosses the end, because that is where the C64's own REU transfers
        find it: the firmware wraps a transfer's 24-bit REU address at the REU
        size, but refuses a host write past the end rather than wrapping it.
        So c64cast's REU layout, placed for the Ultimate's 16 MB, lands where
        the 6510 reads it on a 512 KiB REU.

        Sent in `TRClient.MAX_SEGMENT_BYTES` pieces, the WriteC64Mem bound, so
        the audio worker's writes are not held behind one long command."""
        size = self.profile.reu_size_bytes
        if not self.profile.supports_reu or size is None:
            raise BackendCapabilityError("reu_write")
        mask = size - 1
        view = memoryview(data)
        pos = reu_offset & mask
        try:
            while view:
                n = min(len(view), size - pos, self.tr.MAX_SEGMENT_BYTES)
                self.tr.write_reu(pos, bytes(view[:n]))
                view = view[n:]
                pos = (pos + n) & mask
        except (OSError, TRError) as e:
            raise TRReuWriteError(str(e)) from e
        self._notify_reu(reu_offset, data)

    def run_basic_clear_loop(self, timeout: float = 5.0) -> None:
        """Bring the C64 to a clean, streamable idle state.

        Two strategies, picked by firmware (see the _SPIN_STUB strategy comment
        above):

          * **cycle-clean firmware** (proxied by `profile.supports_read`, since
            ReadC64Mem + the cycle-clean DMA fix shipped together) — launch the
            same IRQ-enabled BASIC clear-loop the Ultimate runs, so the kernal
            keyboard scan keeps `$028D` live for the keyboard poller.
          * **older firmware** (no read support) — fall back to the IRQ-masked
            spin stub, which survives a non-cycle-clean DMA but freezes `$028D`
            (no physical-keyboard control).

        Best-effort: failures log, don't raise. Requires the TR menu active
        (true right after reset()).
        """
        if self.profile.supports_read:
            self._bring_up_irq_clear_loop()
        else:
            self._bring_up_spin_stub()
        self._probe_reu()

    def _probe_reu(self) -> None:
        """Grant or revoke `supports_reu` from WriteREU's probe. Here, after the
        launch, because REU emulation runs only while a program launched with
        Special IO set to an REU does: at the menu the probe always answers
        that it is off."""
        try:
            found = self.tr.probe_reu()
        except (OSError, TRError) as e:
            found = ReuProbe(None, f"the WriteREU probe failed ({e})")
        first = not self._reu_probed
        self._reu_probed = True
        if found.size == self.profile.reu_size_bytes and not first:
            return
        self.profile = replace(
            self.profile,
            supports_reu=found.size is not None,
            reu_bus_clean=found.size is not None,
            reu_size_bytes=found.size,
        )
        if found.size is not None:
            log.info(
                "TR REU emulation: %d KiB, written over WriteREU off the C64 bus",
                found.size >> 10,
            )
        elif _REU_EMULATION_OFF in found.detail:
            log.info(
                "TR REU emulation is off, so REU-staged video stays on host DMA; "
                "set Special IO to an REU in the TeensyROM menu to stage it"
            )
        else:
            log.debug("TR REU host writes unavailable: %s", found.detail)

    def pause_idle(self) -> None:
        """TR paused-idle state — clear the screen but keep the VIC display ON.

        Two hard constraints, both HW-confirmed, shape this:

        1. **Don't reset.** A TR reset() lands at the TeensyROM menu, whose own
           input handling doesn't run the kernal keyboard scan — $028D would
           freeze and the C= press that resumes could never be detected.

        2. **Keep DEN on (don't blank_display).** On firmware before v0.9,
           turning the display OFF (DEN=0) stalls the cycle-clean DMA and
           wedges the TR until a power-cycle, which strands resume. v0.9 keeps
           reading and writing with DEN=0, but older firmware is still
           supported, so DEN stays on.

        Neither a reset nor a blank is needed: the IRQ-enabled BASIC clear-loop
        set up at bring-up is still running underneath every scene (it's what
        keeps $028D live so pause/skip/cycle work *during* a scene — the DMA
        only overwrites screen/VIC RAM, never the BASIC program). So we just
        DMA-clear screen RAM to spaces for a clean 'paused' screen, leaving DEN
        on so the poller's reads keep working on every firmware. This
        is the closest possible idle to the (working) live-scene state."""
        self._clear_screen()

    def _bring_up_irq_clear_loop(self) -> None:
        """IRQ-enabled idle: PostFile + LaunchFile the BASIC clear-loop PRG
        (`10 PRINT CHR$(147):20 GOTO 20`, shared with the Ultimate). The kernal
        IRQ keeps the keyboard scan alive — so `$028D` updates for the keyboard
        poller — and the DMA is cycle-clean, so this is safe over a live
        interpreter.

        HW note: TR LaunchFile prints "RUNNING..." and doesn't reliably leave
        the tiny PRG in its `GOTO` loop — so `_ensure_clear_loop_running` checks
        and repairs that before the screen is cleaned up. DEN stays on, so the
        cycle-clean DMA keeps working."""
        from .api import BASIC_CLEAR_LOOP_PRG

        self.invalidate_cache()
        path = f"{_UPLOAD_DIR}/{_CLEARLOOP_NAME}"
        if self._upload_and_launch_retry(BASIC_CLEAR_LOOP_PRG, path, "clear-loop"):
            self._settle_after_launch()
            self._ensure_clear_loop_running(BASIC_CLEAR_LOOP_PRG)
            self._clear_screen()
            self._blacken_border_and_background()
            self.invalidate_cache()

    def _clear_screen(self) -> None:
        """DMA screen RAM to spaces — never a kernal CLR, which would need the
        CPU that the idle loop is using."""
        self.write_memory_file(f"{_SCREEN_RAM:04X}", bytes([_SC_SPACE]) * _SCREEN_CELLS)

    def _require_irq_idle(self, operation: str) -> None:
        """Refuse `operation` on firmware without the IRQ-enabled idle, whose
        spin-stub alternative masks IRQs forever — a `$0314` vector swap would
        never fire, so the operation would hang or play silently instead of
        failing. `supports_read` is the proxy for that firmware: ReadC64Mem and
        the cycle-clean DMA fix shipped together."""
        if not self.profile.supports_read:
            raise BackendCapabilityError(
                f"{operation} on TeensyROM (needs the IRQ-enabled idle from "
                "cycle-clean firmware v0.7.2.5+)"
            )

    def _settle_after_launch(self) -> None:
        """Wait out the console text LaunchFile streams back after its ack, so
        the next command's reply doesn't misalign with it (see
        _LAUNCH_QUIET_S). Goes through TRClient.drain_after_command, not
        self.tr.transport directly — this runs after launch_file() has
        already released the client's lock, and the keyboard/menu poller's
        concurrent read_memory calls take that same lock, so an unlocked
        drain here would reopen the exact race this wait exists to avoid
        (see the launcher-upload race note in docs/architecture/hardware-io.md)."""
        text = self.tr.drain_after_command(_LAUNCH_QUIET_S)
        if text.strip():
            log.debug("TR post-launch chatter drained: %s", text.strip())

    def _basic_is_at_ready(self) -> bool | None:
        """Is BASIC idling at the READY prompt, in the editor's input-wait loop?
        None when the probe couldn't be read back.

        Read-only, from CURLIN: BASIC is at READY when it isn't executing a line
        (see the constants for the measured values). The earlier probe wrote $80
        to BLNSW ($CC) and read it back, inferring the state from whether the
        editor's input-wait loop had clobbered it — reading the state only as a
        side effect of a write that shouldn't have been happening at all. Note
        the write was not what made that probe fail on the launch path: the
        collision there is with the loader's console text, which derails a read
        just as readily (measured). `_settle_after_launch` fixes that part."""
        got = self.read_memory(_BASIC_CURLIN, 2)
        if got is None:
            return None
        return got[1] == _BASIC_NO_LINE_HI or (got[0] | (got[1] << 8)) == 0

    def _ensure_clear_loop_running(self, prg: bytes) -> None:
        """Make BASIC actually *run* the clear loop LaunchFile just loaded.

        HW-measured: LaunchFile lands the program body at $0801 but leaves the
        first line's link pointer zeroed and VARTAB at $0803 — the signature of
        a BASIC cold-start init landing after the copy. BASIC therefore sees an
        empty program, RUN falls straight back to READY, and the machine spends
        the whole session in the editor's input-wait loop.

        That loop is why a cursor blinks on the TR, and getting BASIC out of it
        is the *only* thing that stops the blink — repeatedly tried and failed:
        the loop copies NDX into BLNSW ($CC) on every pass, so a DMA'd $80 there
        is gone microseconds later (verified — on this path the byte never reads
        back). Nothing the host writes can hold that address down. Escaping the
        editor also stops it *consuming* the keystrokes the keyboard poller
        reads out of KEYD.

        So repair it by hand: DMA the program body in, fix VARTAB, and type RUN
        into the kernal keyboard buffer. The injection works precisely because
        BASIC is stuck at READY — that wait loop is what consumes it. Skipped
        when the loop is already running (typing into a running program would
        leave keystrokes in KEYD for the poller to read as menu input) and when
        the state can't be read back."""
        if self._basic_is_at_ready() is not True:
            return
        body = prg[2:]  # drop the 2-byte load address
        end = _BASIC_TXTTAB + len(body)
        self.write_memory_file(f"{_BASIC_TXTTAB:04X}", body)
        self.write_memory(f"{_BASIC_VARTAB:04X}", f"{end & 0xFF:02X}{(end >> 8) & 0xFF:02X}")
        self.write_memory_file(f"{SCREEN.KB_BUFFER:04X}", _RUN_RETURN)
        self.write_memory(f"{SCREEN.KB_BUFFER_LEN:04X}", f"{len(_RUN_RETURN):02X}")
        self.flush()
        time.sleep(_RUN_SETTLE_S)
        if self._basic_is_at_ready() is not False:
            log.warning(
                "TR clear-loop: BASIC stayed at the READY prompt; the cursor will "
                "blink and physical-keyboard control may be eaten by the editor"
            )

    def _bring_up_spin_stub(self) -> None:
        """Legacy IRQ-masked idle for pre-cycle-clean firmware: DMA the spin MC
        to $C000, then launch a `SYS 49152` stub so the 6510 jumps into it.
        LaunchFile loads the BASIC stub at $0801 and won't touch $C000, so the
        MC is still there when SYS jumps to it."""
        self.invalidate_cache()
        self.write_memory_file(f"{_SPIN_STUB_ADDR:04X}", _SPIN_STUB)
        self.flush()
        stub_prg = _build_basic_sys_stub(_SPIN_STUB_ADDR)
        path = f"{_UPLOAD_DIR}/{_SPIN_NAME}"
        if self._upload_and_launch_retry(stub_prg, path, "spin-stub"):
            # The CPU is parked; clear the boot banner / "RUNNING..." left on
            # screen, after the settle so the loader's print lands first.
            self._settle_after_launch()
            self._clear_screen()
            self._blacken_border_and_background()
            self.invalidate_cache()

    def _upload_and_launch_retry(self, prg: bytes, dest: str, label: str) -> bool:
        """Upload `prg` to `dest` and LaunchFile it, retrying through the brief
        post-reset window where the menu/SD isn't ready yet. `_upload` drains
        stale chatter + deletes any prior copy (PostFile won't overwrite) so
        retries resync cleanly. Returns True on success, False after exhausting
        attempts (logged, not raised — bring-up is best-effort)."""
        last_err: Exception | None = None
        for attempt in range(1, _BRINGUP_ATTEMPTS + 1):
            try:
                self._upload(prg, dest)
                self.tr.launch_file(dest, self._drive)
                if attempt > 1:
                    log.info("TR %s bring-up OK on attempt %d", label, attempt)
                return True
            except (OSError, TRError) as e:
                last_err = e
                log.debug(
                    "TR %s bring-up attempt %d/%d failed: %s",
                    label,
                    attempt,
                    _BRINGUP_ATTEMPTS,
                    e,
                )
                time.sleep(_BRINGUP_RETRY_S)
        log.warning(
            "TR %s bring-up failed after %d attempts: %s", label, _BRINGUP_ATTEMPTS, last_err
        )
        return False

    def _upload(self, data: bytes, dest: str) -> None:
        """Upload `data` to `dest`, replacing any existing file. PostFile
        refuses to overwrite ("File already exists."), so delete first; a
        missing file makes the delete fail, which is expected and ignored —
        but so does every other delete failure (busy, disconnect, malformed
        reply). The firmware's FailToken carries only free text, with no
        known, stable "file not found" pattern to match against, so this
        can't reliably narrow the catch further; a non-missing-file failure
        here just surfaces again, more informatively, from the post_file()
        call that follows (`_upload_and_launch_retry`'s retry loop gives
        that a second chance — launch_program's direct call does not).

        This reset+PostFile+LaunchFile sequence shares the link with the
        keyboard/menu poller's concurrent read_memory calls on read-capable
        firmware — the launcher-upload race, not seen since the link resync
        (see docs/architecture/hardware-io.md). Logged here so a field report's
        cryptic on-screen ?SYNTAX ERROR can be correlated back to it."""
        if self.profile.supports_read:
            log.debug(
                "TR upload: keyboard poller may be active during upload of %s "
                "— corruption race possible",
                dest,
            )
        try:
            self.tr.delete_file(dest, self._drive)
        except (OSError, TRError) as e:
            log.debug("TR pre-upload delete of %s ignored: %s", dest, e)
        self.tr.post_file(data, dest, self._drive)

    def launch_program(self, path: str, timeout: float = 10.0) -> None:
        """Upload a local .prg/.crt to TR storage and launch it. Unlike the
        clear-loop, failures re-raise — the caller (LauncherScene) needs to
        know the launch never happened. Requires the TR menu active.

        No host-side readback/integrity check runs between the upload and the
        launch: post_file()'s checksum is computed and verified device-side
        only, and the wire protocol has no ReadFile-from-storage token, so
        there is nothing this method could read back and compare even if it
        wanted to. A corrupted or desynced upload (see the launcher-upload
        race above) is launched exactly as trustingly as a clean one."""
        _, data = read_program_file(path)
        self.invalidate_cache()
        dest = f"{_UPLOAD_DIR}/{os.path.basename(path)}"
        self._upload(data, dest)
        self.tr.launch_file(dest, self._drive)

    def _launch_sid_player(self, launch: _SidLaunch) -> bool:
        """TeensyROM kick — pure DMA, no LaunchFile/reset/boot.

        The cycle-clean idle leaves the C64 running the IRQ-enabled clear-loop
        with the stock kernal IRQ chaining through `$0314`. So the player is
        started exactly like a subtune cue (see `cue_song_reinit`): DMA the
        payload + player MC + re-INIT stub, then atomically swap `$0314/$0315` to
        the re-INIT stub. The next kernal IRQ runs the stub once — `JSR init`
        (banking $01 per-call), restore `$D418`, install `$0314` → the player's
        PLAY handler, `JMP $EA31` — and every subsequent IRQ runs PLAY. The
        BASIC clear-loop the IRQ returns to keeps looping harmlessly underneath
        (the player MC's own `SEI…JMP *` entry is never used on this path; only
        its PLAY-handler tail at `irq_handler_addr` is).

        No reset means no boot, no fast-LOAD window to corrupt, and the display
        the caller set up survives — so WaveformScene's scope is on screen before
        the first note when `defer_audio=True` holds the `$0314` swap for
        `begin_sid_audio()`. Always returns False (the TR self-finalizes after
        its own kick — the `$0314` swap must precede the divider's CIA read, so
        it can't let `run_sid_player` finalize first).

        Requires the IRQ-enabled idle (cycle-clean fw, proxied by
        `supports_read`); the spin-stub idle on older firmware masks IRQs, so the
        vector-swap would never fire — raise rather than play silently."""
        self._require_irq_idle("run_sid_player")
        self._write_sid_blobs(launch)
        self.flush()
        if launch.defer_audio:
            # Loaded but silent: the $0314 swap that starts INIT/PLAY waits for
            # begin_sid_audio.
            self._sid_audio_pending = True
        else:
            self._start_sid_audio(launch.layout)
        return False

    def _char_rom_stub_wants_irq_exit(self) -> bool:
        return True

    def _kick_char_rom_dump(self, stub_addr: int, timeout: float, mark: int) -> None:
        """TeensyROM kick — pure DMA, no LaunchFile/reset/boot, the same
        primitive as the SID player's start: swap `$0314/$0315` to the stub so
        the next kernal IRQ runs it once. It executes with interrupts already
        masked (the CPU sets I on IRQ entry), restores the vector itself, and
        exits through `$EA31` — see the `irq_exit` tail in
        `api.build_char_rom_dump_stub`.

        Needs the IRQ-enabled idle from cycle-clean firmware: the spin-stub idle
        on older firmware masks IRQs forever, so the vector swap would never
        fire and the dump would silently time out. `supports_read` is the proxy
        for that firmware (it also gates the read-back), so this refuses rather
        than hanging."""
        self._require_irq_idle("dump_char_rom")
        self.write_regs(f"{VECTORS.IRQ:04X}", stub_addr & 0xFF, (stub_addr >> 8) & 0xFF)
        self.flush()

    def begin_sid_audio(self) -> None:
        """Release a deferred SID start (see `_launch_sid_player`). Swaps `$0314`
        to the re-INIT stub so the next kernal IRQ runs INIT + installs PLAY.
        No-op unless a `defer_audio=True` launch is actually pending."""
        if not self._sid_audio_pending:
            return
        layout = self._sid_player_layout
        if layout is not None:
            self._start_sid_audio(layout)
        self._sid_audio_pending = False

    def _start_sid_audio(self, layout: _PlayerLayout) -> None:
        """Swap `$0314/$0315` → the re-INIT stub (kicks INIT+PLAY on the next
        kernal IRQ), record the audio-start instant, tune the PLAY-rate divider,
        and verify the swap took. The re-INIT stub was built for the start song,
        and the player MC already carries the right playBank, so no re-patch is
        needed — just the vector swap (same primitive as `cue_song_reinit`)."""
        self.write_regs(
            f"{VECTORS.IRQ:04X}", layout.stub_base & 0xFF, (layout.stub_base >> 8) & 0xFF
        )
        self.flush()
        # Let the stub run + INIT reprogram CIA #1, then auto-tune the divider.
        self._start_sid_clock(settle_s=_SID_REINIT_SETTLE_S)
        self._verify_player_irq(layout)

    def _verify_player_irq(self, layout: _PlayerLayout) -> None:
        """Confirm the re-INIT stub ran: after it executes it restores `$0314` to
        the player's PLAY handler, so a read of `$0314` should equal
        `irq_handler_addr`. Best-effort (a mismatch logs, doesn't raise); the bus
        is calm by now (no boot), so this lone read is safe."""
        target = layout.irq_handler_addr
        want = bytes([target & 0xFF, (target >> 8) & 0xFF])
        if self.read_memory(VECTORS.IRQ, 2) != want:
            log.warning(
                "TR SID player: $0314 not at the PLAY handler $%04X after the "
                "vector-swap — the re-INIT stub may not have run (audio may be dead)",
                target,
            )
