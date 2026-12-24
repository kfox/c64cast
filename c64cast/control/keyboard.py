"""Polls the C64's keyboard modifier state and drives pause/resume/skip/cycle.

The kernal IRQ scans the keyboard at 60 Hz and writes the modifier bits to
$028D (:data:`BIT_SHIFT` / :data:`BIT_COMMODORE` / :data:`BIT_CONTROL`).
:class:`CommodoreKeyPoller` reads it every ``poll_interval_s`` and turns edge
transitions into the thread events the Playlist's run loop watches.

It also takes SPACE from the kernal keyboard buffer — NDX ($00C6) + KEYD
($0277), the same buffer the U64's CMD_KEYB opcode injects into. With the on-C64
menu wired SPACE toggles the menu and cursor/RETURN codes drive it; without it
SPACE pauses and resumes, as C= does.

See docs/architecture/control.md#keyboardpy--commodore-key-pauseresume-ctrl-key-skip-shift-key-style-cycle.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass

from c64cast._pollthread import PollThread
from c64cast._transport_log import quiet_transport
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import KEYBUF, SCREEN

ADDR_MODIFIERS = SCREEN.MODIFIERS
ADDR_KB_BUFFER_LEN = SCREEN.KB_BUFFER_LEN
ADDR_KB_BUFFER = SCREEN.KB_BUFFER
_KB_BUFFER_LEN_HEX = f"{SCREEN.KB_BUFFER_LEN:04X}"
_KB_BUFFER_HEX = f"{SCREEN.KB_BUFFER:04X}"
_KB_BUFFER_MAX = 10  # KEYD is 10 bytes; clamp a bogus NDX read
BIT_SHIFT = 0x01
BIT_COMMODORE = 0x02
BIT_CONTROL = 0x04

# Cursor + RETURN codes that drive menu navigation. SPACE is the open/close
# toggle, handled separately and never enqueued.
_NAV_CODES = frozenset(
    {KEYBUF.CRSR_DOWN, KEYBUF.CRSR_UP, KEYBUF.CRSR_RIGHT, KEYBUF.CRSR_LEFT, KEYBUF.RETURN}
)
# Debounce for SPACE→toggle: the kernal repeats a held SPACE.
_SPACE_COOLDOWN_S = 0.4


@dataclass
class _KeyPollState:
    """Mutable per-tick state of the key poll loop (one per _loop run).
    Mirrors vision._GestureState — the two pollers share this shape."""

    last_cbm_seen: bool = False
    last_ctrl_seen: bool = False
    last_shift_seen: bool = False
    last_space_toggle: float = 0.0  # monotonic time of the last SPACE menu toggle
    baselines_stale: bool = False
    # Whether the keyboard buffer may hold keys typed before this poller was
    # the one to act on them.
    keys_stale: bool = True
    space_in_last_read: bool = False
    # The last modifier read, with the delivery epoch from before it.
    previous: tuple[int, int] | None = None

    def set_baselines(self, cbm: bool, ctrl: bool, shift: bool) -> None:
        self.last_cbm_seen = cbm
        self.last_ctrl_seen = ctrl
        self.last_shift_seen = shift


class CommodoreKeyPoller:
    def __init__(
        self,
        api: C64Backend,
        poll_interval_s: float = 0.1,
        name: str = "system",
    ):
        self.api = api
        self.name = name
        # Per-instance logger so ensemble runs can tell which system a press
        # came from. A child of `c64cast.control.keyboard`, so the tests'
        # assertLogs on that name still matches via the logging hierarchy.
        self.log = logging.getLogger(f"c64cast.control.keyboard.{name}")
        self.poll_interval_s = poll_interval_s
        self._poll = PollThread(self._loop, name="cbm-key-poll", manual=True, join_timeout=1.0)
        self._pause_event: threading.Event | None = None
        self._resume_event: threading.Event | None = None
        self._skip_event: threading.Event | None = None
        self._cycle_event: threading.Event | None = None
        self._menu_event: threading.Event | None = None
        self._menu_active: threading.Event | None = None
        self._menu_eligible: threading.Event | None = None
        self._program_owns_keyboard: threading.Event | None = None
        self._nav_queue: deque[int] | None = None
        # A range above $028D that each modifier read also covers, for a
        # reader on another thread (`watch_bytes`). Riding the read the poller
        # already makes was chosen over a read of its own, which would add
        # REST traffic during playback, where it is what wedges the Ultimate.
        self._watched: tuple[int, int] | None = None
        self._reads_started = 0
        self._watched_sample: tuple[int, bytes] | None = None
        self._key_buffer = b""

    def start(
        self,
        pause_event: threading.Event,
        resume_event: threading.Event,
        skip_event: threading.Event | None = None,
        cycle_event: threading.Event | None = None,
        menu_event: threading.Event | None = None,
        menu_active: threading.Event | None = None,
        menu_eligible: threading.Event | None = None,
        nav_queue: deque[int] | None = None,
        program_owns_keyboard: threading.Event | None = None,
    ):
        """Begin polling.

        pause_event   set when C= is pressed during normal play.
        resume_event  set when C= is pressed while paused.
        skip_event    (optional) set when CTRL is pressed during normal
                      play, signaling the playlist to advance. Ignored
                      while paused. If None, CTRL is silently dropped.
        cycle_event   (optional) set when SHIFT is pressed during normal
                      play, signaling the playlist to cycle the current
                      scene's display style. Ignored while paused, and
                      ignored on any tick where C= or CTRL is also held.
                      If None, SHIFT is silently dropped.
        menu_event    (optional) toggled when SPACE is pressed — opens the
                      on-C64 menu when running, closes it when open. If None,
                      SPACE pauses and resumes instead.
        menu_active   (optional) set by the Playlist while the menu overlay is
                      open. While set and not paused, the whole
                      pause/skip/cycle branch is suspended and cursor/RETURN
                      codes are enqueued for nav.
        menu_eligible (optional) set by the Playlist when the current scene can
                      host the menu. Gates buffer access: the poller only
                      drains/clears NDX ($00C6) when the menu is open or this
                      is set, so a kernal-input launcher's own $00C6 watch is
                      never disturbed.
        nav_queue     (optional) bounded deque the poller appends decoded
                      PETSCII cursor/RETURN codes to while `menu_active`.
        program_owns_keyboard
                      (optional) set by the Playlist while a scene that hands
                      the machine to a program of its own (a launcher) is
                      current. While set and not paused, $028D is not read and
                      C=/CTRL/SHIFT do nothing: the program's bytes there are
                      not the kernal's modifier bits. C= still resumes a
                      pause, which idles the machine at the kernal's READY
                      screen."""
        self._pause_event = pause_event
        self._resume_event = resume_event
        self._skip_event = skip_event
        self._cycle_event = cycle_event
        self._menu_event = menu_event
        self._menu_active = menu_active
        self._menu_eligible = menu_eligible
        self._nav_queue = nav_queue
        self._program_owns_keyboard = program_owns_keyboard
        self._poll.start()

    def stop(self):
        self._poll.stop()

    def watch_bytes(self, address: int, length: int) -> None:
        """Extend every modifier read to cover `address` .. `address+length-1`
        (above $028D), so `watched_since` can hand those bytes to another
        thread without a read of its own."""
        if address <= ADDR_MODIFIERS:
            raise ValueError(f"watched range ${address:04X} is not above $028D")
        self._watched = (address, length)

    @property
    def reads_started(self) -> int:
        """How many modifier reads have been issued so far."""
        return self._reads_started

    def watched_since(self, reads: int) -> tuple[int, bytes] | None:
        """The watched bytes from the latest read issued after the first
        `reads` reads, with that read's number; None when there is none yet.
        A read issued earlier may predate a write the caller made since."""
        sample = self._watched_sample
        if sample is None or sample[0] <= reads:
            return None
        return sample

    def _read_modifiers(self) -> int | None:
        """Read $028D, return the raw modifier byte or None on read failure.

        We return None (rather than 0) so the caller can distinguish
        'no modifiers pressed' from 'unable to tell'. A failed read
        shouldn't accidentally trigger any state change."""
        watched = self._watched
        # KEYD sits just below the modifiers, so SPACE costs no read of its own.
        first = ADDR_MODIFIERS if self._menu_event is not None else ADDR_KB_BUFFER
        length = (ADDR_MODIFIERS + 1 if watched is None else sum(watched)) - first
        self._reads_started += 1
        number = self._reads_started
        with quiet_transport():
            data = self.api.read_memory(first, length)
        if data is None or len(data) <= ADDR_MODIFIERS - first:
            return None
        if watched is not None and len(data) == length:
            self._watched_sample = (number, bytes(data[watched[0] - first :]))
        self._key_buffer = bytes(data[:_KB_BUFFER_MAX]) if first == ADDR_KB_BUFFER else b""
        return data[ADDR_MODIFIERS - first]

    def _take_space(self, st: _KeyPollState) -> bool:
        """Whether SPACE was pressed, from the buffer image the modifier read
        brought along. A held SPACE is one press. Call it only for a read that
        `_held_through_two_reads` trusts.

        The buffer is cleared only once it holds a SPACE, or is full of keys
        that would keep one out: a program start types its RUN there, and a
        clear in the middle of that would lose the start."""
        codes = self._key_buffer
        seen, st.space_in_last_read = st.space_in_last_read, KEYBUF.SPACE in codes
        stale, st.keys_stale = st.keys_stale, False
        space = st.space_in_last_read and (seen or stale)
        if not (space or (codes and all(codes))):
            return False
        self.api.write_memory(_KB_BUFFER_LEN_HEX, "00")
        self.api.write_memory(_KB_BUFFER_HEX, "00" * _KB_BUFFER_MAX)
        st.space_in_last_read = False
        if not space or stale:
            return False
        now = time.monotonic()
        pressed = now - st.last_space_toggle >= _SPACE_COOLDOWN_S
        st.last_space_toggle = now
        return pressed

    def _drain_kbbuf(self) -> list[int]:
        """Read and consume the kernal keyboard buffer.

        Reads NDX ($00C6); if non-zero, reads that many decoded PETSCII codes
        from KEYD ($0277…) and zeroes NDX to consume them — the BASIC clear
        loop never GETINs them itself, so without the clear we'd re-process
        the same codes every tick. Returns the codes in arrival order; an
        empty list on no keys OR any read failure (the None-on-failure guard
        means a dropped read never fabricates input). On a buffer read failure
        NDX is left intact so the keystrokes survive to the next tick."""
        with quiet_transport():
            ndx = self.api.read_memory(ADDR_KB_BUFFER_LEN, 1)
        if ndx is None or len(ndx) < 1:
            return []
        count = ndx[0]
        if count == 0:
            return []
        count = min(count, _KB_BUFFER_MAX)
        with quiet_transport():
            data = self.api.read_memory(ADDR_KB_BUFFER, count)
        if data is None or len(data) < count:
            return []
        self.api.write_memory(_KB_BUFFER_LEN_HEX, "00")
        return list(data[:count])

    def _loop(self, stop: threading.Event):
        assert self._pause_event is not None
        assert self._resume_event is not None
        state = _KeyPollState()
        while not stop.wait(self.poll_interval_s):
            self._tick(state)

    def _tick(self, st: _KeyPollState) -> None:
        """One poll tick: unless a launched program owns the keyboard, read
        $028D, drain the kernal key buffer when the menu wants it, then
        dispatch to the menu-open / paused / running handler. A failed read
        keeps prior state (try again next tick); the first read after the
        program lets go only takes the baselines, so no edge fires on it.

        A key counts as down only when two reads in a row say so, and only
        when no write was lost between the first read and the second
        (`delivery_epoch`): a link that has fallen out of step answers a read
        with another command's reply, whose byte reads as a modifier held
        down, and the write after it fails on the rest of that reply."""
        assert self._pause_event is not None
        if self._program_owns_keyboard_now():
            st.baselines_stale = True
            st.keys_stale = True
            st.previous = None
            return
        epoch = self.api.delivery_epoch
        mod = self._read_modifiers()
        if mod is None:
            st.previous = None
            return
        held = self._held_through_two_reads(st, mod, epoch)
        if held is None:
            return
        cbm = bool(held & BIT_COMMODORE)
        ctrl = bool(held & BIT_CONTROL)
        shift = bool(held & BIT_SHIFT)
        if st.baselines_stale:
            st.set_baselines(cbm, ctrl, shift)
            st.baselines_stale = False

        # Only when the menu is wired AND open or the scene is eligible: the
        # drain zeroes $00C6, which must not happen under a kernal-input
        # launcher scene that watches it itself.
        menu_open = self._menu_active is not None and self._menu_active.is_set()
        eligible = self._menu_eligible is not None and self._menu_eligible.is_set()
        keys: list[int] = []
        if self._menu_event is not None and (menu_open or eligible):
            keys = self._drain_kbbuf()

        if menu_open and not self._pause_event.is_set():
            self._tick_menu_open(st, keys, cbm, ctrl, shift)
            return
        self._maybe_open_menu(st, keys)
        if self._menu_event is None and self._take_space(st):
            self._toggle_pause("SPACE")
            st.set_baselines(cbm, ctrl, shift)
            return
        if self._pause_event.is_set():
            self._tick_paused(st, cbm, ctrl, shift)
        else:
            self._tick_running(st, cbm, ctrl, shift)

    def _held_through_two_reads(self, st: _KeyPollState, mod: int, epoch: int) -> int | None:
        """The modifier bits down in both `mod` and the read before it, or
        None when the two are no pair to trust: there was no read before it,
        or a write was lost since that read began."""
        previous = st.previous
        st.previous = (mod, epoch)
        if previous is None or previous[1] != self.api.delivery_epoch:
            return None
        return mod & previous[0]

    def _program_owns_keyboard_now(self) -> bool:
        assert self._pause_event is not None
        owned = self._program_owns_keyboard
        return owned is not None and owned.is_set() and not self._pause_event.is_set()

    def _tick_menu_open(
        self, st: _KeyPollState, keys: list[int], cbm: bool, ctrl: bool, shift: bool
    ) -> None:
        """MENU OPEN: suspend pause/skip/cycle entirely. SPACE toggles the
        menu closed (debounced); cursor/RETURN codes are nav events. The
        kernal already folded SHIFT into the cursor codes (CRSR-up/left =
        $91/$9D), so direction rides on the code."""
        now = time.monotonic()
        for code in keys:
            if code == KEYBUF.SPACE and self._menu_event is not None:
                if now - st.last_space_toggle >= _SPACE_COOLDOWN_S:
                    self._menu_event.set()
                    st.last_space_toggle = now
            elif code in _NAV_CODES and self._nav_queue is not None:
                self._nav_queue.append(code)
        # Keep the modifier edge baselines current so a SHIFT/C=/CTRL held
        # across the menu session can't fire a phantom event as it closes.
        st.set_baselines(cbm, ctrl, shift)

    def _maybe_open_menu(self, st: _KeyPollState, keys: list[int]) -> None:
        """SPACE while running opens the menu. While paused the run loop is
        blocked in _handle_pause and would not see it."""
        assert self._pause_event is not None
        if not (
            keys
            and KEYBUF.SPACE in keys
            and self._menu_event is not None
            and not self._pause_event.is_set()
        ):
            return
        now = time.monotonic()
        if now - st.last_space_toggle >= _SPACE_COOLDOWN_S:
            self.log.info("SPACE press detected — opening menu")
            self._menu_event.set()
            st.last_space_toggle = now

    def _toggle_pause(self, key: str) -> None:
        assert self._pause_event is not None and self._resume_event is not None
        paused = self._pause_event.is_set()
        self.log.info("%s press detected — %s", key, "resuming" if paused else "pausing")
        (self._resume_event if paused else self._pause_event).set()

    def _tick_paused(self, st: _KeyPollState, cbm: bool, ctrl: bool, shift: bool) -> None:
        """PAUSED: a C= press resumes. CTRL and SHIFT are explicitly ignored
        per the UI contract."""
        if cbm and not st.last_cbm_seen:
            self._toggle_pause("C=")
        st.set_baselines(cbm, ctrl, shift)

    def _tick_running(self, st: _KeyPollState, cbm: bool, ctrl: bool, shift: bool) -> None:
        """RUNNING: edge-trigger C= press → pause, CTRL press → skip, SHIFT
        press → cycle. Chord rules:
          C= + CTRL same tick → pause wins, skip dropped (user is
            trying to freeze the scene; don't skip past it).
          SHIFT held with C= or CTRL → SHIFT dropped (user reaching
            for pause/skip with thumb on shift shouldn't phantom-
            cycle the style)."""
        assert self._pause_event is not None
        cbm_edge = cbm and not st.last_cbm_seen
        ctrl_edge = ctrl and not st.last_ctrl_seen
        shift_edge = shift and not st.last_shift_seen
        if cbm_edge:
            self._toggle_pause("C=")
        elif ctrl_edge and self._skip_event is not None:
            self.log.info("CTRL press detected — skipping")
            self._skip_event.set()
        elif shift_edge and not cbm and not ctrl and self._cycle_event is not None:
            self.log.info("SHIFT press detected — cycling display style")
            self._cycle_event.set()
        st.set_baselines(cbm, ctrl, shift)
