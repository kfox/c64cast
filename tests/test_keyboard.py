"""Tests for the Commodore-key poller and the Playlist pause/resume flow."""

from __future__ import annotations

import threading
import unittest
from collections import deque
from typing import cast
from unittest import mock

from _fakes import FrozenClock
from test_playlist import FakeApi as PlaylistApi
from test_playlist import FakeScene

from c64cast.app.playlist import Playlist
from c64cast.control import keyboard as keyboard_mod
from c64cast.control.keyboard import (
    ADDR_KB_BUFFER,
    ADDR_KB_BUFFER_LEN,
    ADDR_MODIFIERS,
    CommodoreKeyPoller,
)
from c64cast.hw.api import Ultimate64API
from c64cast.hw.backend import TEENSYROM_PROFILE, ULTIMATE_PROFILE
from c64cast.hw.c64 import KEYBUF
from c64cast.scenes.scenes import Scene

# Only a poll thread that never runs takes this long.
_THREAD_WAIT_S = 10.0
# Clear of the SPACE cooldown, which counts from 0.0.
_CLOCK_START_S = 100.0


class FakeApi:
    """Replays a scripted sequence of $028D reads. Each read pops the next
    byte from the script; the last byte loops forever."""

    def __init__(self):
        self.script = [b"\x00"]
        self._lock = threading.Lock()
        self._idx = 0
        self.delivery_epoch = 0
        self.profile = TEENSYROM_PROFILE
        self.writes_lost_after_read: set[int] = set()

    def set_script(self, seq):
        with self._lock:
            self.script = list(seq)
            self._idx = 0

    def read_memory(self, address, length, timeout=1.0):
        with self._lock:
            b = self.script[min(self._idx, len(self.script) - 1)]
            if self._idx in self.writes_lost_after_read:
                self.delivery_epoch += 1
            self._idx += 1
        if address == ADDR_KB_BUFFER and b is not None:
            b = bytes(ADDR_MODIFIERS - ADDR_KB_BUFFER) + b
        assert b is None or len(b) == length
        return b

    # Never called by the poller; the Playlist's _safe_setup uses these.
    @property
    def stats(self):
        return {"writes": 0, "skipped": 0, "errors": 0, "bytes": 0}


def _drive_ticks(
    poller,
    ticks,
    pause,
    resume,
    *,
    skip=None,
    cycle=None,
    display=None,
    pause_idled=None,
    menu_event=None,
    menu_active=None,
    menu_eligible=None,
    nav_queue=None,
    program_owns_keyboard=None,
    state=None,
):
    """Drive the poller's state machine synchronously: one scripted read per
    tick on a virtual clock, no poll thread. The threaded version of the
    negative tests slept and then asserted an event was still clear — which
    stays green even with the feature deleted whenever a loaded box keeps
    the poll thread from running inside the sleep window. After N
    synchronous ticks, "nothing fired" means the state machine said no."""
    with mock.patch.object(poller._poll, "start"):
        poller.start(
            pause,
            resume,
            skip_event=skip,
            cycle_event=cycle,
            display_event=display,
            pause_idled=pause_idled,
            menu_event=menu_event,
            menu_active=menu_active,
            menu_eligible=menu_eligible,
            nav_queue=nav_queue,
            program_owns_keyboard=program_owns_keyboard,
        )
    if state is None:
        state = keyboard_mod._KeyPollState()
    clock = FrozenClock(_CLOCK_START_S, "monotonic")
    with mock.patch.object(keyboard_mod, "time", clock):
        for _ in range(ticks):
            poller._tick(state)
            clock.advance(poller.poll_interval_s)
    return state


class CommodoreKeyPollerTest(unittest.TestCase):
    def test_start_polls_on_a_thread_of_its_own(self):
        api = FakeApi()
        api.set_script([b"\x02"])
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        self.addCleanup(poller.stop)
        display = threading.Event()
        poller.start(threading.Event(), threading.Event(), display_event=display)
        self.assertTrue(display.wait(_THREAD_WAIT_S))

    def _drive(self, api, ticks, *, state=None):
        self.pause, self.resume, self.display = (threading.Event() for _ in range(3))
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        return _drive_ticks(
            poller, ticks, self.pause, self.resume, display=self.display, state=state
        )

    def test_a_press_asks_for_the_next_display_mode_and_no_pause(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02"])  # released, then pressed
        self._drive(api, 3)
        self.assertTrue(self.display.is_set())
        self.assertFalse(self.pause.is_set() or self.resume.is_set())

    def test_a_key_already_down_at_the_start_is_a_press(self):
        api = FakeApi()
        api.set_script([b"\x02", b"\x02"])
        self._drive(api, 2)
        self.assertTrue(self.display.is_set())

    def test_a_held_key_is_one_press_and_the_next_tap_another(self):
        api = FakeApi()
        api.set_script([b"\x00"] + [b"\x02"] * 5 + [b"\x00"] * 2 + [b"\x02"] * 2)
        state = self._drive(api, 3)
        self.assertTrue(self.display.is_set())
        self._drive(api, 5, state=state)
        self.assertFalse(self.display.is_set(), "a C= still held was a second press")
        self._drive(api, 2, state=state)
        self.assertTrue(self.display.is_set())

    def test_a_press_while_paused_resumes_only_when_the_pause_left_no_picture(self):
        for torn_down in (False, True):
            with self.subTest(torn_down=torn_down):
                api = FakeApi()
                api.set_script([b"\x00", b"\x02"])
                poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
                pause, resume, display, idled = (threading.Event() for _ in range(4))
                pause.set()
                if torn_down:
                    idled.set()
                _drive_ticks(poller, 3, pause, resume, display=display, pause_idled=idled)
                self.assertEqual(resume.is_set(), torn_down)
                self.assertEqual(display.is_set(), not torn_down)

    def test_the_time_a_read_takes_comes_out_of_the_wait(self):
        for read_s, rest in ((0.06, 0.04), (0.3, keyboard_mod._MIN_REST_S)):
            with self.subTest(read_s=read_s):
                poller = CommodoreKeyPoller(cast(Ultimate64API, FakeApi()), poll_interval_s=0.1)
                clock = FrozenClock(_CLOCK_START_S, "monotonic")
                stop = mock.Mock(wait=mock.Mock(side_effect=[False, True]))
                poller._pause_event = poller._resume_event = threading.Event()
                with (
                    mock.patch.object(keyboard_mod, "time", clock),
                    mock.patch.object(poller, "_tick", lambda _s, c=clock, s=read_s: c.advance(s)),
                ):
                    poller._loop(stop)
                self.assertAlmostEqual(stop.wait.call_args.args[0], rest)

    def test_read_failure_is_no_press(self):
        class BadApi(FakeApi):
            def read_memory(self, *a, **kw):
                return None

        self._drive(BadApi(), 5)
        self.assertFalse(self.display.is_set(), "read failures must not phantom-press")


class OutOfStepReadTest(unittest.TestCase):
    """A link that has fallen out of step answers a read with another
    command's reply, whose byte reads as a modifier held down for one read."""

    def _drive(self, api, ticks):
        display = threading.Event()
        skip = threading.Event()
        cycle = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api))
        _drive_ticks(
            poller,
            ticks,
            threading.Event(),
            threading.Event(),
            skip=skip,
            cycle=cycle,
            display=display,
        )
        return display, skip, cycle

    def test_a_modifier_seen_on_one_read_only_is_no_press(self):
        for name, byte in (("C=", b"\x02"), ("CTRL", b"\x04"), ("SHIFT", b"\x01")):
            with self.subTest(name):
                api = FakeApi()
                api.set_script([b"\x00", byte, b"\x00"])
                display, skip, cycle = self._drive(api, 5)
                self.assertFalse(display.is_set() or skip.is_set() or cycle.is_set())

    def test_two_reads_with_a_lost_write_between_them_are_no_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02", b"\x00"])
        api.writes_lost_after_read = {1}
        display, _, _ = self._drive(api, 6)
        self.assertFalse(display.is_set())

    def test_a_write_lost_during_the_second_read_is_no_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02", b"\x00"])
        api.writes_lost_after_read = {2}
        display, _, _ = self._drive(api, 6)
        self.assertFalse(display.is_set())

    def test_two_reads_with_a_failed_read_between_them_are_no_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", None, b"\x02", b"\x00"])
        display, _, _ = self._drive(api, 7)
        self.assertFalse(display.is_set())

    def test_one_read_is_a_press_where_reads_travel_apart_from_the_writes(self):
        api = FakeApi()
        api.profile = ULTIMATE_PROFILE
        api.set_script([b"\x00", b"\x02", b"\x00"])
        display, skip, cycle = self._drive(api, 3)
        self.assertTrue(display.is_set())
        self.assertFalse(skip.is_set() or cycle.is_set())

    def test_a_key_still_down_after_a_lost_write_is_a_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02", b"\x02"])
        api.writes_lost_after_read = {1}
        with self.assertLogs("c64cast.control.keyboard", level="INFO"):
            display, _, _ = self._drive(api, 6)
        self.assertTrue(display.is_set())


class CtrlSkipTest(unittest.TestCase):
    def test_ctrl_press_sets_skip_event(self):
        api = FakeApi()
        # released, then CTRL pressed (bit 2 = 0x04).
        api.set_script([b"\x00", b"\x04", b"\x04"])
        pause = threading.Event()
        resume = threading.Event()
        skip = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 3, pause, resume, skip=skip)
        self.assertTrue(skip.is_set(), "CTRL edge should set skip_event")
        self.assertFalse(pause.is_set(), "CTRL alone must not trigger pause")

    def test_ctrl_press_while_paused_is_no_op(self):
        api = FakeApi()
        # CTRL pressed continuously, but we start in PAUSED state.
        api.set_script([b"\x04"])
        pause = threading.Event()
        pause.set()
        resume = threading.Event()
        skip = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 5, pause, resume, skip=skip)
        self.assertFalse(skip.is_set(), "CTRL while paused must be ignored")
        self.assertFalse(resume.is_set(), "CTRL while paused must not trigger resume either")

    def test_ctrl_dropped_when_no_skip_event_provided(self):
        # Callers that don't pass skip_event still work; CTRL is a no-op.
        api = FakeApi()
        api.set_script([b"\x00", b"\x04"])
        pause = threading.Event()
        resume = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 4, pause, resume)  # no skip event wired
        self.assertFalse(pause.is_set())

    def test_c_and_ctrl_together_skip_and_change_no_display(self):
        # Frame-perfect chord: $02 | $04 = $06.
        api = FakeApi()
        api.set_script([b"\x00", b"\x06", b"\x06"])
        skip, display = threading.Event(), threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 4, threading.Event(), threading.Event(), skip=skip, display=display)
        self.assertTrue(skip.is_set())
        self.assertFalse(display.is_set())

    def test_ctrl_press_and_shift_chord_does_not_cycle(self):
        # SHIFT + CTRL → skip wins, cycle suppressed (SHIFT in any
        # multi-mod chord is dropped per the UI contract).
        api = FakeApi()
        api.set_script([b"\x00", b"\x05", b"\x05"])  # SHIFT|CTRL
        pause = threading.Event()
        resume = threading.Event()
        skip = threading.Event()
        cycle = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 3, pause, resume, skip=skip, cycle=cycle)
        self.assertTrue(skip.is_set(), "CTRL in the chord should still trigger skip")
        self.assertFalse(cycle.is_set(), "SHIFT must NOT cycle when chorded with CTRL")

    def test_ctrl_skips_once_per_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x04", b"\x04", b"\x04", b"\x00", b"\x04", b"\x04"])
        pause, resume, skip = (threading.Event() for _ in range(3))
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        state = _drive_ticks(poller, 3, pause, resume, skip=skip)
        self.assertTrue(skip.is_set())
        skip.clear()
        _drive_ticks(poller, 1, pause, resume, skip=skip, state=state)
        self.assertFalse(skip.is_set(), "a CTRL still held skipped a second time")
        _drive_ticks(poller, 3, pause, resume, skip=skip, state=state)
        self.assertTrue(skip.is_set(), "a second CTRL press was ignored")


class ShiftCycleTest(unittest.TestCase):
    """SHIFT (bit 0 of $028D) press → cycle_event. SHIFT alone only;
    any chord with C= or CTRL suppresses it."""

    def test_shift_press_sets_cycle_event(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x01", b"\x01"])  # SHIFT
        pause = threading.Event()
        resume = threading.Event()
        cycle = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 3, pause, resume, cycle=cycle)
        self.assertTrue(cycle.is_set(), "SHIFT edge should set cycle_event")
        self.assertFalse(pause.is_set(), "SHIFT alone must not trigger pause")

    def test_shift_press_while_paused_is_no_op(self):
        api = FakeApi()
        api.set_script([b"\x01"])
        pause = threading.Event()
        pause.set()
        resume = threading.Event()
        cycle = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 5, pause, resume, cycle=cycle)
        self.assertFalse(cycle.is_set(), "SHIFT while paused must be ignored")
        self.assertFalse(resume.is_set(), "SHIFT while paused must not trigger resume either")

    def test_shift_dropped_when_no_cycle_event_provided(self):
        # Backwards compat: callers that don't pass cycle_event still work.
        api = FakeApi()
        api.set_script([b"\x00", b"\x01"])
        pause = threading.Event()
        resume = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 4, pause, resume)  # no cycle event wired
        self.assertFalse(pause.is_set())

    def test_shift_chord_with_cbm_drops_cycle(self):
        # SHIFT + C= → the display changes, cycle suppressed.
        api = FakeApi()
        api.set_script([b"\x00", b"\x03", b"\x03"])  # SHIFT|CBM
        pause = threading.Event()
        resume = threading.Event()
        cycle = threading.Event()
        display = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 3, pause, resume, cycle=cycle, display=display)
        self.assertTrue(display.is_set(), "C= in the chord should still change the display")
        self.assertFalse(cycle.is_set(), "SHIFT must NOT cycle when chorded with C=")

    def test_shift_joining_a_held_cbm_drops_cycle(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02", b"\x03", b"\x03"])  # CBM, then SHIFT|CBM
        cycle = threading.Event()
        display = threading.Event()
        poller = CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)
        _drive_ticks(poller, 5, threading.Event(), threading.Event(), cycle=cycle, display=display)
        self.assertTrue(display.is_set())
        self.assertFalse(cycle.is_set())


class MenuKeyApi:
    """Serves $028D (modifiers) and the kernal keyboard buffer — NDX ($00C6)
    + KEYD ($0277) — and consumes the buffer on a write of $00C6=0, modeling
    how the U64's CMD_KEYB / the kernal feed decoded keystrokes and how the
    poller drains them. `inject(codes)` is the CMD_KEYB analog. mod_seq's
    last byte loops forever."""

    def __init__(self, mod_seq=None):
        self._lock = threading.Lock()
        self.mod_seq = list(mod_seq) if mod_seq else [b"\x00"]
        self._mod_idx = 0
        self._buf: list[int] = []
        self.cleared = 0  # number of buffer-consume writes (for assertions)
        self.delivery_epoch = 0
        self.profile = TEENSYROM_PROFILE

    def inject(self, codes):
        """Push decoded PETSCII codes into the buffer (as CMD_KEYB would)."""
        with self._lock:
            self._buf.extend(codes)

    def read_memory(self, address, length, timeout=1.0):
        with self._lock:
            if address == ADDR_KB_BUFFER and length > ADDR_MODIFIERS - ADDR_KB_BUFFER:
                b = self.mod_seq[min(self._mod_idx, len(self.mod_seq) - 1)]
                self._mod_idx += 1
                return bytes(self._buf).ljust(ADDR_MODIFIERS - ADDR_KB_BUFFER, b"\x00") + b
            if address == ADDR_KB_BUFFER_LEN:
                assert length == 1
                return bytes([len(self._buf)])
            if address == ADDR_KB_BUFFER:
                return bytes(self._buf[:length])
            raise AssertionError(f"unexpected read address {address:#06x}")

    def write_memory(self, address, data_hex):
        # The poller consumes buffered keys by zeroing NDX ($00C6).
        assert int(address, 16) == ADDR_KB_BUFFER_LEN
        assert data_hex == "00"
        with self._lock:
            self._buf.clear()
            self.cleared += 1

    @property
    def stats(self):
        return {"writes": 0, "skipped": 0, "errors": 0, "bytes": 0}


def _menu_poller(api):
    return CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)


class MenuInputTest(unittest.TestCase):
    def test_space_press_opens_menu(self):
        # Eligible scene, menu closed: a buffered SPACE → menu_event (open).
        api = MenuKeyApi()
        api.inject([KEYBUF.SPACE])
        poller = _menu_poller(api)
        pause, resume = threading.Event(), threading.Event()
        menu_event, menu_active, menu_eligible = (threading.Event() for _ in range(3))
        menu_eligible.set()
        _drive_ticks(
            poller,
            2,
            pause,
            resume,
            menu_event=menu_event,
            menu_active=menu_active,
            menu_eligible=menu_eligible,
        )
        self.assertTrue(menu_event.is_set(), "buffered SPACE should set menu_event")
        self.assertFalse(pause.is_set())

    def test_an_open_menu_suspends_the_modifier_keys(self):
        menu_active = threading.Event()
        menu_active.set()
        for name, byte in (("SHIFT", b"\x01"), ("C=", b"\x02"), ("CTRL", b"\x04")):
            with self.subTest(name):
                fired = {n: threading.Event() for n in ("skip", "cycle", "display")}
                _drive_ticks(
                    _menu_poller(MenuKeyApi(mod_seq=[byte])),
                    5,
                    threading.Event(),
                    threading.Event(),
                    menu_event=threading.Event(),
                    menu_active=menu_active,
                    **fired,
                )
                self.assertEqual([n for n, e in fired.items() if e.is_set()], [])

    def test_a_press_resumes_a_pause_that_came_while_the_menu_was_open(self):
        # From the web console or a gesture: the run loop holds the scene with
        # the menu still open over it.
        api = MenuKeyApi(mod_seq=[b"\x00", b"\x00", b"\x02"])
        poller = _menu_poller(api)
        pause, resume, menu_event, menu_active = (threading.Event() for _ in range(4))
        pause.set()
        menu_active.set()
        _drive_ticks(poller, 4, pause, resume, menu_event=menu_event, menu_active=menu_active)
        self.assertTrue(resume.is_set())

    def test_space_while_active_toggles_menu_closed(self):
        api = MenuKeyApi()
        api.inject([KEYBUF.SPACE])
        poller = _menu_poller(api)
        pause, resume = threading.Event(), threading.Event()
        menu_event, menu_active = threading.Event(), threading.Event()
        menu_active.set()  # menu already open
        _drive_ticks(poller, 2, pause, resume, menu_event=menu_event, menu_active=menu_active)
        self.assertTrue(menu_event.is_set(), "buffered SPACE while open toggles (close)")

    def test_nav_keys_enqueued(self):
        # CRSR-up is the kernal's SHIFT+CRSR-down decode, carried in the code
        # itself rather than a separate shift flag.
        nav: deque[int] = deque(maxlen=8)
        api = MenuKeyApi()
        api.inject([KEYBUF.CRSR_DOWN, KEYBUF.CRSR_UP, KEYBUF.CRSR_RIGHT])
        poller = _menu_poller(api)
        pause, resume = threading.Event(), threading.Event()
        menu_event, menu_active = threading.Event(), threading.Event()
        menu_active.set()
        _drive_ticks(
            poller, 4, pause, resume, menu_event=menu_event, menu_active=menu_active, nav_queue=nav
        )
        self.assertEqual(list(nav), [KEYBUF.CRSR_DOWN, KEYBUF.CRSR_UP, KEYBUF.CRSR_RIGHT])

    def test_space_excluded_from_nav_queue(self):
        nav: deque[int] = deque(maxlen=8)
        api = MenuKeyApi()
        api.inject([KEYBUF.SPACE])
        poller = _menu_poller(api)
        pause, resume = threading.Event(), threading.Event()
        menu_event, menu_active = threading.Event(), threading.Event()
        menu_active.set()
        _drive_ticks(
            poller, 3, pause, resume, menu_event=menu_event, menu_active=menu_active, nav_queue=nav
        )
        self.assertEqual(len(nav), 0, "SPACE drives menu_event, never the nav queue")

    def test_buffer_consumed_after_drain(self):
        # Draining must zero NDX so keys aren't reprocessed every tick (and a
        # launcher-style $00C6 watch sees a clean buffer afterward).
        nav: deque[int] = deque(maxlen=8)
        api = MenuKeyApi()
        api.inject([KEYBUF.CRSR_DOWN])
        poller = _menu_poller(api)
        pause, resume = threading.Event(), threading.Event()
        menu_event, menu_active = threading.Event(), threading.Event()
        menu_active.set()
        _drive_ticks(
            poller, 4, pause, resume, menu_event=menu_event, menu_active=menu_active, nav_queue=nav
        )
        self.assertGreaterEqual(api.cleared, 1, "buffer must be consumed via a $00C6=0 write")
        self.assertEqual(list(nav), [KEYBUF.CRSR_DOWN], "exactly one nav event, not repeated")


class KernalKeys:
    """C64 RAM as the kernal keeps it: `type_key` queues a key as SCNKEY
    does, at KEYD + NDX."""

    def __init__(self) -> None:
        self.ram = bytearray(0x400)
        self.delivery_epoch = 0
        self.profile = TEENSYROM_PROFILE
        self.reads: list[tuple[int, int]] = []

    def type_key(self, code: int) -> None:
        count = self.ram[ADDR_KB_BUFFER_LEN]
        if count < 10:
            self.ram[ADDR_KB_BUFFER + count] = code
            self.ram[ADDR_KB_BUFFER_LEN] = count + 1

    def read_memory(self, address, length, timeout=1.0):
        self.reads.append((address, length))
        return bytes(self.ram[address : address + length])

    def write_memory(self, address, data_hex):
        data = bytes.fromhex(data_hex)
        start = int(address, 16)
        self.ram[start : start + len(data)] = data


class SpacePausesTest(unittest.TestCase):
    """With no menu wired, SPACE is a pause key (#1031)."""

    def setUp(self):
        self.api = KernalKeys()
        self.poller = CommodoreKeyPoller(cast(Ultimate64API, self.api), poll_interval_s=0.1)
        self.pause, self.resume = threading.Event(), threading.Event()
        self.state = keyboard_mod._KeyPollState()
        self.clock = FrozenClock(_CLOCK_START_S, "monotonic")
        with mock.patch.object(self.poller._poll, "start"):
            self.poller.start(self.pause, self.resume)
        self._tick(2)

    def _tick(self, ticks: int = 1) -> None:
        with mock.patch.object(keyboard_mod, "time", self.clock):
            for _ in range(ticks):
                self.poller._tick(self.state)
                self.clock.advance(self.poller.poll_interval_s)

    def test_a_tap_pauses_and_the_next_tap_resumes(self):
        self.api.type_key(KEYBUF.SPACE)
        self._tick(6)
        self.assertTrue(self.pause.is_set())
        self.assertFalse(self.resume.is_set())
        self.api.type_key(KEYBUF.SPACE)
        self._tick(2)
        self.assertTrue(self.resume.is_set())

    def test_a_held_space_is_one_press(self):
        for _ in range(20):
            self.api.type_key(KEYBUF.SPACE)
            self._tick()
        self.assertTrue(self.pause.is_set())
        self.assertFalse(self.resume.is_set(), "the key's repeat undid the pause")

    def test_other_keys_do_not_keep_space_out(self):
        for _ in range(12):
            self.api.type_key(ord("A"))
            self._tick()
        self.assertFalse(self.pause.is_set())
        self.api.type_key(KEYBUF.SPACE)
        self._tick(2)
        self.assertTrue(self.pause.is_set())

    def test_a_command_being_typed_is_left_in_the_buffer(self):
        for code in b"RUN\r":
            self.api.type_key(code)
        self._tick(3)
        self.assertEqual(self.api.ram[ADDR_KB_BUFFER_LEN], 4)

    def test_a_space_typed_into_a_launched_program_is_not_a_press_after_it(self):
        owned = threading.Event()
        self.poller._program_owns_keyboard = owned
        owned.set()
        self._tick()
        self.api.type_key(KEYBUF.SPACE)
        self._tick(3)
        owned.clear()
        self._tick(4)
        self.assertFalse(self.pause.is_set())
        self.api.type_key(KEYBUF.SPACE)
        self._tick(2)
        self.assertTrue(self.pause.is_set())

    def test_it_costs_no_read_of_its_own(self):
        self.poller.watch_bytes(0x0334, 8)
        self.api.reads.clear()
        self.api.ram[0x0334] = 0x5A
        self._tick(3)
        self.assertEqual(self.api.reads, [(ADDR_KB_BUFFER, 0x033C - ADDR_KB_BUFFER)] * 3)
        sample = self.poller.watched_since(0)
        assert sample is not None
        self.assertEqual(sample[1], b"\x5a" + bytes(7))

    def test_a_space_seen_on_one_read_only_is_no_press(self):
        self.api.ram[ADDR_KB_BUFFER] = KEYBUF.SPACE
        self._tick()
        self.api.ram[ADDR_KB_BUFFER] = 0
        self._tick(3)
        self.assertFalse(self.pause.is_set())

    def test_one_read_is_enough_where_reads_travel_apart_from_the_writes(self):
        self.api.profile = ULTIMATE_PROFILE
        self.api.type_key(KEYBUF.SPACE)
        self._tick()
        self.assertTrue(self.pause.is_set())


class SpaceWithTheMenuOnTest(unittest.TestCase):
    """SPACE opens the menu where it can be drawn, pauses where it cannot, and
    always ends a pause."""

    def setUp(self):
        self.api = KernalKeys()
        self.poller = CommodoreKeyPoller(cast(Ultimate64API, self.api), poll_interval_s=0.1)
        self.pause, self.resume = threading.Event(), threading.Event()
        self.menu, self.menu_open, self.drawable = (threading.Event() for _ in range(3))
        self.nav: deque[int] = deque(maxlen=8)
        self.state = keyboard_mod._KeyPollState()
        self.clock = FrozenClock(_CLOCK_START_S, "monotonic")
        with mock.patch.object(self.poller._poll, "start"):
            self.poller.start(
                self.pause,
                self.resume,
                menu_event=self.menu,
                menu_active=self.menu_open,
                menu_eligible=self.drawable,
                nav_queue=self.nav,
            )
        self._tick(2)

    def _tick(self, ticks: int = 1) -> None:
        with mock.patch.object(keyboard_mod, "time", self.clock):
            for _ in range(ticks):
                self.poller._tick(self.state)
                self.clock.advance(self.poller.poll_interval_s)

    def _press_space(self) -> None:
        self.api.type_key(KEYBUF.SPACE)
        self._tick(2)

    def _hold_space(self, ticks: int) -> int:
        """How many times the menu was asked for while SPACE repeated."""
        asked = 0
        for _ in range(ticks):
            self.api.type_key(KEYBUF.SPACE)
            self._tick()
            asked += self.menu.is_set()
            self.menu.clear()
        return asked

    def test_it_pauses_and_resumes_where_the_menu_cannot_be_drawn(self):
        self._press_space()
        self.assertTrue(self.pause.is_set())
        self.assertFalse(self.menu.is_set())
        self._tick(5)
        self._press_space()
        self.assertTrue(self.resume.is_set())
        self.assertFalse(self.menu.is_set())

    def test_it_resumes_where_the_menu_can_be_drawn(self):
        for over in ("the scene", "the open menu"):
            with self.subTest(over=over):
                self.resume.clear()
                self.drawable.set()
                self.pause.set()
                if over == "the open menu":
                    self.menu_open.set()
                self._press_space()
                self.assertTrue(self.resume.is_set())
                self.assertFalse(self.menu.is_set())
                self._tick(5)

    def test_a_space_held_past_the_resume_does_not_open_the_menu(self):
        self.drawable.set()
        self.pause.set()
        self._press_space()
        self.assertTrue(self.resume.is_set())
        self.pause.clear()
        self.assertEqual(self._hold_space(20), 0)

    def test_a_held_space_asks_for_the_menu_once(self):
        self.drawable.set()
        self.assertEqual(self._hold_space(20), 1)
        self._tick(5)
        self.menu_open.set()
        self.assertEqual(self._hold_space(20), 1)

    def test_a_space_the_menu_took_is_not_a_press_on_the_next_scene(self):
        self.drawable.set()
        self._press_space()
        self.assertTrue(self.menu.is_set())
        self._tick(5)
        self.drawable.clear()
        self._tick(5)
        self.assertFalse(self.pause.is_set())

    def test_cursor_keys_typed_in_a_pause_do_not_reach_the_menu_after_it(self):
        self.drawable.set()
        self.menu_open.set()
        self.pause.set()
        self.api.type_key(KEYBUF.CRSR_RIGHT)
        self._tick(3)
        self.pause.clear()
        self._tick(3)
        self.assertEqual(list(self.nav), [])


class LaunchedProgramOwnsTheKeyboardTest(unittest.TestCase):
    """While a launcher scene runs, the program it started owns $028D: its
    bytes there mean nothing to the kernal's C=/CTRL/SHIFT bits (#829)."""

    def _poller(self, api):
        return CommodoreKeyPoller(cast(Ultimate64API, api), poll_interval_s=0.01)

    def test_modifier_bytes_under_a_launched_program_do_nothing(self):
        api = FakeApi()
        api.set_script([m for key in (b"\x02", b"\x04", b"\x01") for m in (b"\x00", key, key)])
        pause, resume, skip, cycle, display = (threading.Event() for _ in range(5))
        owned = threading.Event()
        owned.set()
        _drive_ticks(
            self._poller(api),
            9,
            pause,
            resume,
            skip=skip,
            cycle=cycle,
            display=display,
            program_owns_keyboard=owned,
        )
        self.assertFalse(pause.is_set())
        self.assertFalse(display.is_set(), "a launched program's C= bit changed the display")
        self.assertFalse(skip.is_set(), "a launched program's CTRL bit skipped the scene")
        self.assertFalse(cycle.is_set(), "a launched program's SHIFT bit cycled the style")

    def test_no_modifier_read_while_a_launched_program_runs(self):
        api = FakeApi()
        owned = threading.Event()
        owned.set()
        _drive_ticks(
            self._poller(api),
            5,
            threading.Event(),
            threading.Event(),
            program_owns_keyboard=owned,
        )
        self.assertEqual(api._idx, 0)

    def test_a_modifier_held_as_the_program_lets_go_is_no_press(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02", b"\x02", b"\x00", b"\x02"])
        poller = self._poller(api)
        owned, display = threading.Event(), threading.Event()
        state = keyboard_mod._KeyPollState()

        def drive(ticks: int) -> None:
            _drive_ticks(
                poller,
                ticks,
                threading.Event(),
                threading.Event(),
                display=display,
                program_owns_keyboard=owned,
                state=state,
            )

        drive(1)
        owned.set()
        drive(3)
        owned.clear()
        drive(2)
        self.assertFalse(display.is_set(), "a C= bit already set when the gate lifted counted")
        with self.assertLogs("c64cast.control.keyboard", level="INFO"):
            drive(3)
        self.assertTrue(display.is_set(), "a C= press after the gate lifted was ignored")

    def test_a_press_resumes_a_pause_under_a_launcher(self):
        api = FakeApi()
        api.set_script([b"\x00", b"\x02"])
        pause, resume = threading.Event(), threading.Event()
        pause.set()
        owned = threading.Event()
        owned.set()
        _drive_ticks(self._poller(api), 10, pause, resume, program_owns_keyboard=owned)
        self.assertTrue(resume.is_set())


class _GateWitness(FakeScene):
    def __init__(self, name, *, hands_over_machine):
        super().__init__(name)
        self.HANDS_OVER_MACHINE = hands_over_machine
        self.gate: threading.Event | None = None
        self.gate_at_setup: bool | None = None

    def setup(self):
        super().setup()
        assert self.gate is not None
        self.gate_at_setup = self.gate.is_set()


class PlaylistHandsTheKeyboardToALaunchedProgramTest(unittest.TestCase):
    def test_the_gate_is_up_before_a_launcher_sets_up_and_down_before_the_next_scene(self):
        launcher = _GateWitness("launcher", hands_over_machine=True)
        video = _GateWitness("video", hands_over_machine=False)
        scenes = cast(list[Scene], [launcher, video])
        pl = Playlist(scenes, cast(Ultimate64API, PlaylistApi()), target_fps=30.0)
        launcher.gate = video.gate = pl.program_owns_keyboard
        pl.safe_setup(scenes[0])
        self.assertTrue(
            launcher.gate_at_setup, "the program ran before the keyboard was handed over"
        )
        pl.safe_setup(scenes[1])
        self.assertFalse(video.gate_at_setup)

    def test_run_hands_the_gate_to_the_key_poller(self):
        poller = mock.MagicMock(name="keyboard")
        stop = threading.Event()
        stop.set()
        pl = Playlist(
            cast(list[Scene], [FakeScene("a")]),
            cast(Ultimate64API, PlaylistApi()),
            target_fps=30.0,
            stop_event=stop,
            key_poller=poller,
        )
        pl.run()
        self.assertIs(
            poller.start.call_args.kwargs["program_owns_keyboard"], pl.program_owns_keyboard
        )


if __name__ == "__main__":
    unittest.main()
