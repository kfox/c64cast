"""A soundtrack streamed through the REU to the C64-side audio pump.

The host keeps up to ``LEAD_BYTES`` of sound in a 64 KB ring in the REU, the
C64 pumps it into the `$4000` ring the NMI plays, and the playback clock is
where the NMI has got to, read back from the C64 once a second.

Positions are absolute stream bytes, padding included; a position's place in
the REU ring is its low 16 bits. See
docs/architecture/audio.md#reu_streampy--reustream-a-streamed-soundtrack-on-the-reu-pump."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np

from c64cast.hw.backend import LinkError

from .audio_handlers import (
    REU_MIC_BASE,
    REU_MIC_SIZE,
    REU_PUMP_INITIAL_MARGIN,
    REU_UPLOAD_SLICE,
    RING_BUFFER_SIZE,
    SAMPLE_TAP_SIZE,
)
from .mic_lead import MicPumpReading, read_mic_pump

if TYPE_CHECKING:
    from .audio import AudioStreamer

log = logging.getLogger(__name__)

RING_BYTES = REU_MIC_SIZE
# About two seconds at 12 kHz: what a network or link stall can last unheard.
# Bounded by the demuxer's 240-frame picture buffer, which has to reach past
# this plus the sample queue: 4 s of a 60 fps video.
LEAD_BYTES = 24 * 1024
# The pump runs REU_PUMP_INITIAL_MARGIN ahead of the NMI, so sound written
# closer than that is never fetched. The rest covers one REU write's latency
# and the clock's error between readings.
MIN_LEAD_BYTES = REU_PUMP_INITIAL_MARGIN + 2048
START_BYTES = MIN_LEAD_BYTES + 2048
WRITE_BYTES = 2048
# Played sound stays readable this far behind the reader, for the overlays'
# analysis window, before it is silenced.
KEEP_BEHIND_BYTES = 2 * SAMPLE_TAP_SIZE
READ_INTERVAL_S = 1.0
READ_TIMEOUT_S = 0.5
RATE_WINDOW_S = 8.0
# A reading this far off the estimate is a jump, not drift: the unplayed part
# of the $4000 ring is known only modulo the ring. A tenth of the NMI's ticks
# lost, as host-DMA screens cost it, drifts 1200 bytes a second.
SNAP_BYTES = RING_BUFFER_SIZE // 2
CORRECTION_GAIN = 0.5
IDLE_WAIT_S = 0.05
LINK_RETRY_S = 0.5
ARM_LOCK_TIMEOUT_S = 3.0

assert LEAD_BYTES + KEEP_BEHIND_BYTES + 2 * WRITE_BYTES < RING_BYTES


class PlayedEstimate:
    """The stream position the NMI has played to, from occasional readings of
    the pump's pointers. Pure: the caller supplies the time."""

    def __init__(self, rate: float) -> None:
        self.rate = rate
        self._nominal = rate
        self._position = 0.0
        self._at: float | None = None
        self._held = False
        self._marks: deque[tuple[float, float]] = deque()
        self.measured = False

    @property
    def started(self) -> bool:
        return self._at is not None

    def start(self, now: float) -> None:
        self._at = now

    def at(self, now: float) -> float:
        if self._at is None or self._held:
            return self._position
        return self._position + self.rate * max(0.0, now - self._at)

    def hold(self, now: float) -> None:
        self._position = self.at(now)
        self._held = True

    def release(self, now: float) -> None:
        self._held = False
        self._at = now
        self._marks.clear()

    def forget_rate(self) -> None:
        """Measure the rate afresh, from the nominal one."""
        self.rate = self._nominal
        self.measured = False
        self._marks.clear()

    def observe(self, now: float, reading: MicPumpReading) -> None:
        if self._at is None or self._held:
            return
        unplayed = (reading.w - reading.r) % RING_BUFFER_SIZE
        expected = self.at(now)
        error = (reading.src - unplayed - expected + RING_BYTES / 2) % RING_BYTES - RING_BYTES / 2
        measured = expected + error
        self._at = now
        if abs(error) > SNAP_BYTES:
            self._position = measured
            self._marks.clear()
        else:
            self._position = expected + (CORRECTION_GAIN if self.measured else 1.0) * error
        self._marks.append((now, measured))
        while len(self._marks) > 2 and self._marks[1][0] <= now - RATE_WINDOW_S:
            self._marks.popleft()
        (t0, p0), (t1, p1) = self._marks[0], self._marks[-1]
        if t1 - t0 >= RATE_WINDOW_S / 2:
            self.rate = min(self._nominal, (p1 - p0) / (t1 - t0))
            self.measured = True


class ReuStream:
    """The producer side of the stream: takes the streamer's sample queue and
    keeps the REU ring filled ahead of the NMI."""

    def __init__(self, streamer: AudioStreamer, generation: int) -> None:
        self._st = streamer
        self._generation = generation
        self._neutral = streamer._neutral_byte
        # Positions and counts; taken after the streamer's _count_lock.
        self._lock = threading.Lock()
        self._played = PlayedEstimate(streamer.effective_rate)
        self._head = 0
        self._landed = 0
        self._pads: deque[tuple[int, int]] = deque()
        self._heard_floor = 0.0
        # The REU holds silence from the head up to here, but for the stretch
        # a rewind left between the head and _stale_to.
        self._silent_to = RING_BYTES
        self._stale_to = 0
        self._sound = np.full(RING_BYTES, self._neutral, dtype=np.uint8)
        # Held across the arm, a pause and a resume.
        self._arm_lock = threading.Lock()
        self._armed = False
        self._closed = False
        self.paused = False
        self.writing = False
        self._silent_since: float | None = None
        self._paused_at = 0.0
        # From a rewind until the lead is back: running dry then is the seek's.
        self._refilling = False
        self._leftover: tuple[int, bytes] | None = None
        self._next_read = 0.0
        self.failed_reads = 0
        self.lead_min: int | None = None

    # ---- the streamer's side

    def close(self) -> None:
        """No arm starts after this returns, unless one in flight outlasts
        the wait."""
        self._closed = True
        if self._arm_lock.acquire(timeout=ARM_LOCK_TIMEOUT_S):
            self._arm_lock.release()

    def clock_bytes(self) -> tuple[int, float]:
        """``(landed, heard)`` in bytes of sound, padding left out."""
        if self._silent_since is not None:
            now = self._paused_at if self.paused else time.monotonic()
            silent = (now - self._silent_since) * self._st.effective_rate
            return int(silent), silent
        now = time.monotonic()
        with self._lock:
            if not self._played.started:
                return self._landed, 0.0
            unplayed = self._sound_between(self._played.at(now), self._head)
            self._heard_floor = max(self._heard_floor, self._landed - unplayed)
            return self._landed, self._heard_floor

    @property
    def measured_drain(self) -> float | None:
        """The fraction of its armed rate the NMI plays at, once measured; 1
        when the clock is the wall's."""
        if self._silent_since is not None:
            return 1.0
        with self._lock:
            if not self._played.measured:
                return None
            return self._played.rate / self._st.effective_rate

    def rewind(self) -> int:
        """Drop the sound a rewrite can still reach ahead of, and return the
        landed count: where the next sound pushed is heard."""
        if self._silent_since is not None:
            return self.clock_bytes()[0]
        with self._lock:
            head = int(self._played.at(time.monotonic())) + MIN_LEAD_BYTES
            if head < self._head:
                self._landed -= round(self._sound_between(head, self._head))
                self._stale_to = max(self._stale_to, self._head)
                self._head = head
                self._refilling = True
                while self._pads and self._pads[-1][0] >= head:
                    self._pads.pop()
                if self._pads and self._pads[-1][1] > head:
                    self._pads[-1] = (self._pads[-1][0], head)
            return self._landed

    def window(self, n: int) -> np.ndarray:
        """The last ``n`` DAC bytes played."""
        with self._lock:
            if not self._played.started:
                return np.full(n, self._neutral, dtype=np.uint8)
            end = int(self._played.at(time.monotonic()))
            return self._sound[np.arange(end - n, end) % RING_BYTES]

    def pause(self) -> None:
        with self._arm_lock:
            self._paused_at = time.monotonic()
            self.paused = True
            if self._armed:
                self._st._pause_pump()
                with self._lock:
                    self._played.hold(time.monotonic())

    def resume(self) -> None:
        with self._arm_lock:
            if self._armed:
                self._st._resume_pump()
                with self._lock:
                    self._played.release(time.monotonic())
            if self._silent_since is not None:
                self._silent_since += time.monotonic() - self._paused_at
            self.paused = False

    def rehook(self, install: Callable[[bool], None]) -> None:
        """Run ``install`` with whether the pump is armed, and with no arm
        under way, for a paused stream whose display mode has changed: the
        new one costs the NMI other ticks."""
        with self._arm_lock:
            if self._silent_since is not None:
                return
            install(self._armed)
            with self._lock:
                self._played.forget_rate()

    def fall_silent(self) -> None:
        with self._arm_lock:
            self._play_silent()
            self._armed = False

    def summary(self) -> str:
        nominal = self._st.effective_rate
        return (
            f"shortest lead {self.lead_min if self.lead_min is not None else 0} B, "
            f"NMI playing at {self._played.rate / nominal:.4f} of its armed rate, "
            f"{self.failed_reads} failed read(s)"
        )

    # ---- the worker

    def run(self) -> None:
        try:
            self._st.api.prioritize_writes_from_this_thread()
            while self._current():
                self._step()
        except Exception:
            if self._current():
                log.exception("audio: the REU stream stopped")
                self._play_silent()

    def _step(self) -> None:
        if self.paused:
            time.sleep(IDLE_WAIT_S)
            return
        if self._st._stomp_requested:
            self._mute_unplayed()
        self._silence_stale()
        if self._armed:
            self._read_pump()
            self._keep_ahead()
        self._feed()
        if not self._armed and self._ready_to_arm():
            self._arm()

    def _current(self) -> bool:
        return not self._closed and not self._st._superseded(self._generation)

    def _play_silent(self) -> None:
        """Run the clock on the wall: a scene slaved to it would freeze if it
        stood still."""
        _, heard = self.clock_bytes()
        now = self._paused_at if self.paused else time.monotonic()
        self._silent_since = now - heard / self._st.effective_rate
        self._st.running = False

    def _sound_between(self, start: float, end: float) -> float:
        if end <= start:
            return 0.0
        padded = 0.0
        for a, b in reversed(self._pads):
            if b <= start:
                break
            padded += max(0.0, min(b, end) - max(a, start))
        return end - start - padded

    def _write(self, position: int, data: bytes) -> None:
        while data:
            offset = position % RING_BYTES
            n = min(len(data), RING_BYTES - offset, REU_UPLOAD_SLICE)
            self.writing = True
            try:
                landed = self._write_through_outage(REU_MIC_BASE + offset, data[:n])
            finally:
                self.writing = False
            if not landed:
                return
            position += n
            data = data[n:]

    def _write_through_outage(self, reu_offset: int, data: bytes) -> bool:
        """False once the stream is over. Skipping the write instead would
        leave an old lap of the ring to be heard."""
        warned = False
        while self._current():
            try:
                self._st.api.reu_write(reu_offset, data)
                return True
            except LinkError as e:
                if not warned:
                    log.warning("audio: the REU stream is waiting for the link: %s", e)
                    warned = True
                time.sleep(LINK_RETRY_S)
        return False

    def _silence(self, start: int, end: int) -> None:
        if end > start:
            with self._lock:
                self._sound[np.arange(start, end) % RING_BYTES] = self._neutral
            self._write(start, bytes([self._neutral]) * (end - start))

    def _silence_stale(self) -> None:
        """Silence what a rewind left past the head, and what has played."""
        with self._lock:
            stale = (self._head, self._stale_to)
            self._stale_to = 0
            end = int(self._played.at(time.monotonic())) + RING_BYTES - KEEP_BEHIND_BYTES
        self._silence(*stale)
        if end - self._silent_to >= WRITE_BYTES:
            self._silence(max(self._silent_to, end - RING_BYTES), end)
            self._silent_to = end

    def _mute_unplayed(self) -> None:
        """Silence what a transport pause left ahead of the NMI: the REU first,
        so that nothing the pump fetches after the pointers are read is sound."""
        self._st._stomp_requested = False
        with self._lock:
            played = int(self._played.at(time.monotonic()))
            end = max(self._head, self._stale_to)
            self._stale_to = 0
        self._silence(played, end)
        if not self._armed:
            return
        self._st.api.flush()
        reading = read_mic_pump(self._st.api.read_memory, READ_TIMEOUT_S)
        if reading is not None:
            self._st._stomp_from(reading.r, reading.w, self._current)

    def _keep_ahead(self) -> None:
        """Step the head over silence once the NMI is too close behind it for
        a write there to be played. The ring already holds silence there."""
        ended = self._input_drained()
        with self._lock:
            played = int(self._played.at(time.monotonic()))
            lead = self._head - played
            if lead >= START_BYTES:
                self._refilling = False
            if not self._refilling:
                self.lead_min = lead if self.lead_min is None else min(self.lead_min, lead)
            # A rewind since _silence_stale ran left old sound past the head.
            if lead >= MIN_LEAD_BYTES or self._stale_to:
                return
            start, self._head = self._head, played + START_BYTES
            if ended:
                # Counted as sound, so the clock runs on past the track's end.
                self._landed += self._head - start
                return
            self._pads.append((start, self._head))
            while self._pads[0][1] < played - RING_BYTES:
                self._pads.popleft()
        if not self._refilling:
            self._st._full_underruns += 1

    def _feed(self) -> None:
        """Move up to one write's worth of queued sound into the ring."""
        with self._lock:
            lead = self._head - self._played.at(time.monotonic())
        if lead + WRITE_BYTES > LEAD_BYTES:
            self._st._worker_parked = not self._armed
            time.sleep(IDLE_WAIT_S)
            return
        epoch, data = self._collect()
        if not data:
            return
        with self._lock:
            # A cut bumps the epoch before it rewinds, so sound of an older
            # one lands either before the rewind, which drops it, or not at all.
            current = epoch == self._st._flush_epoch
            position = self._head
            if current:
                self._head += len(data)
                self._landed += len(data)
                self._sound[np.arange(position, self._head) % RING_BYTES] = np.frombuffer(
                    data, dtype=np.uint8
                )
        if not current:
            self._st._discard_unpushed(len(data), generation=self._generation)
            return
        self._st._consume_queued(len(data), generation=self._generation)
        self._write(position, data)

    def _collect(self) -> tuple[int, bytes]:
        """Up to ``WRITE_BYTES`` of queued sound, all pushed in one epoch."""
        epoch = -1
        taken = bytearray()
        while len(taken) < WRITE_BYTES:
            blob, self._leftover = self._leftover, None
            if blob is None:
                try:
                    blob = self._st.q.get(timeout=0 if taken else IDLE_WAIT_S)
                except queue.Empty:
                    break
            tag, piece = blob
            if not piece:
                continue
            if taken and tag != epoch:
                self._leftover = blob
                break
            epoch = tag
            room = WRITE_BYTES - len(taken)
            taken += piece[:room]
            if len(piece) > room:
                self._leftover = (tag, piece[room:])
        return epoch, bytes(taken)

    def _input_drained(self) -> bool:
        return self._st._input_ended and self._leftover is None and self._st.q.empty()

    def _ready_to_arm(self) -> bool:
        if not self._st._start_hold.is_set():
            return False
        return self._head >= START_BYTES or self._input_drained()

    def _arm(self) -> None:
        with self._arm_lock:
            if self.paused or not self._current():
                return
            with self._lock:
                opening = self._sound[:REU_PUMP_INITIAL_MARGIN].tobytes()
            if not self._st._arm_reu_stream(opening):
                self._play_silent()
                return
            with self._lock:
                self._played.start(self._st._reu_pump_start_time)
            self._armed = True
            self._next_read = time.monotonic() + READ_INTERVAL_S / 2

    def _read_pump(self) -> None:
        sent = time.monotonic()
        if sent < self._next_read:
            return
        self._next_read = sent + READ_INTERVAL_S
        reading = read_mic_pump(self._st.api.read_memory, READ_TIMEOUT_S)
        came_back = time.monotonic()
        if reading is None:
            self.failed_reads += 1
            return
        with self._lock:
            self._played.observe((sent + came_back) / 2, reading)
        self._st.servo.note_r_reading(reading.r, self._current)
