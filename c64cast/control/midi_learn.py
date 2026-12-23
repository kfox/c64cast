"""MIDI learn for the web console: what a control sent, one browser at a time.

``--midi-setup`` learns by blocking on a port and asking at a prompt. A browser
can do neither, so here a thread listens and the browser polls: :class:`Ear`
turns the messages into "this control, sending this", and :class:`MidiLearner`
owns the one session there may be at a time. Both read a message through
:func:`c64cast.control.midi_control.classify_message` and share the wizard's
heuristics, so the two ways to learn a controller agree about it.

See docs/architecture/control.md#midi_learnpy--midi_profilespy--mapping-a-controller-from-the-web-console.
"""

from __future__ import annotations

import logging
import math
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, Protocol

from c64cast._midi import MIDI_AVAILABLE, mido, poll_pending
from c64cast._pollthread import PollThread

from .midi_control import CC_PRESS_MIN, MidiControlListener, classify_message
from .midi_setup import detect_encoder, dominant_control, sends_a_release, values_for

log = logging.getLogger(__name__)

Event = tuple[str, int, int, bool]

#: A pause this long ends one touch of a control and starts the next.
SETTLE_S = 0.6

#: How long a session outlives the last poll. A browser polls several times a
#: second, and one in a background tab about once.
LEASE_S = 5.0

_LISTEN_PERIOD_S = 0.005
_MAX_BURSTS = 8
_MAX_BURST_EVENTS = 512
_CC_MAX = 127

#: What listing or opening a port raises: rtmidi's SystemError is an OSError and
#: its InvalidPortError a ValueError, and mido imports rtmidi on first use.
PORT_ERRORS = (OSError, ValueError, ImportError)

MISSING_EXTRA = "MIDI needs the 'midi' extra on the host: uv tool install --force 'c64cast[all]'"


class LearnRefused(RuntimeError):
    """Learning may not start in the state the host is in."""


class PortUnavailable(RuntimeError):
    """The chosen MIDI port cannot be listened to."""


class SessionGone(RuntimeError):
    """No learn session goes by that id."""


class Shape(StrEnum):
    """What kind of control a cc comes from. The values are the wire format."""

    BUTTON = "button"
    KNOB = "knob"
    ENCODER = "encoder"


class Ask(StrEnum):
    """What the user has to do before a cc button's kind is known."""

    FINGER_OFF = "finger_off"
    PRESS_AGAIN = "press_again"


def control_shape(values: list[int]) -> Shape:
    moved = set(values) - {0}
    down_and_up = 0 in values and len(moved) <= 1
    lone_press = moved == {_CC_MAX} and len(values) < 3
    if down_and_up or lone_press:
        return Shape.BUTTON
    return Shape.ENCODER if detect_encoder(values) else Shape.KNOB


@dataclass(frozen=True)
class Heard:
    kind: str
    number: int
    value: int | None
    shape: Shape | None  # None for a kind other than "cc"
    latching: bool | None  # None until it is known, and for anything but a cc button
    ask: Ask | None


class Ear:
    """Works out which control the user is touching, and whether a cc button
    latches. Fed by a listening thread and read by a request's, so every method
    takes the lock.

    A tap of a momentary button sends both its values within :data:`SETTLE_S`
    and settles it. One value alone is a latching button, or a momentary one
    still held down, and only the user can say which."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self._bursts: deque[deque[Event]] = deque(maxlen=_MAX_BURSTS)
        self._last_at = -math.inf
        self._control: tuple[str, int] | None = None
        self._value: int | None = None
        self._latching: bool | None = None
        self._finger_off = False
        self._retrying = False

    def forget(self) -> None:
        with self._lock:
            self._reset()

    def finger_off(self) -> None:
        with self._lock:
            self._finger_off = True

    def hear(self, event: Event, now: float) -> None:
        with self._lock:
            if not self._bursts or now - self._last_at >= SETTLE_S:
                self._bursts.append(deque(maxlen=_MAX_BURST_EVENTS))
            self._last_at = now
            self._bursts[-1].append(event)

    def heard(self, now: float) -> Heard | None:
        with self._lock:
            control = self._current_control()
            if control is None:
                return None
            if control != self._control:
                self._start_on(control)
            kind, number = control
            presses = [values_for(list(burst), kind, number) for burst in self._bursts]
            presses = [values for values in presses if values]
            if presses:
                self._value = presses[-1][-1]
            if kind != "cc":
                return Heard(kind, number, self._value, shape=None, latching=None, ask=None)
            shape = control_shape([v for p in presses for v in p]) if presses else Shape.BUTTON
            if shape is not Shape.BUTTON:
                return Heard(kind, number, self._value, shape, latching=None, ask=None)
            ask = None
            if self._latching is None:
                ask = self._judge(presses, settled=now - self._last_at >= SETTLE_S)
            return Heard(kind, number, self._value, shape, self._latching, ask)

    def _current_control(self) -> tuple[str, int] | None:
        for burst in reversed(self._bursts):
            control = dominant_control(list(burst))
            if control is not None:
                return control
        return self._control

    def _start_on(self, control: tuple[str, int]) -> None:
        while not values_for(list(self._bursts[0]), *control):
            self._bursts.popleft()
        self._control = control
        self._latching = None
        self._finger_off = False
        self._retrying = False

    def _judge(self, presses: list[list[int]], *, settled: bool) -> Ask | None:
        if any(sends_a_release(values) for values in presses):
            self._latching = False
            return None
        if not presses:
            return Ask.PRESS_AGAIN
        if not settled:
            return None
        went_high = {values[0] >= CC_PRESS_MIN for values in presses}
        if len(went_high) == 2:
            return self._ask_for_a_fresh_press()
        if not self._finger_off:
            return Ask.FINGER_OFF
        if went_high == {False} and not self._retrying:
            return self._ask_for_a_fresh_press()
        self._latching = True
        return None

    def _ask_for_a_fresh_press(self) -> Ask:
        self._bursts.clear()
        self._finger_off = False
        self._retrying = True
        return Ask.PRESS_AGAIN


@dataclass(frozen=True)
class ShowState:
    """What learning has to know about the session supervisor."""

    #: Changes whenever a show starts, ends or is replaced. A learn session
    #: ends with it: a starting show may want the port, and an ending one takes
    #: a lent port with it.
    epoch: tuple[str, int]
    in_transit: bool
    listener: MidiControlListener | None

    @property
    def held_port(self) -> str | None:
        return self.listener.opened_port if self.listener is not None else None


class _Source(Protocol):
    def pump(self, stop: threading.Event) -> None: ...
    def close(self) -> None: ...


class _OpenedPort:
    def __init__(self, port: Any, hear: Callable[[Any], None]) -> None:
        self._port = port
        self._hear = hear

    def pump(self, stop: threading.Event) -> None:
        for msg in poll_pending(self._port, stop):
            self._hear(msg)

    def close(self) -> None:
        self._port.close()


class _LentPort:
    """The port of a running show's listener, whose own thread does the reading.
    Not opened a second time, because WinMM gives a port to one opener only."""

    def __init__(self, listener: MidiControlListener, hear: Callable[[Any], None]) -> None:
        self._listener = listener
        listener.lend(hear)

    def pump(self, stop: threading.Event) -> None:
        pass

    def close(self) -> None:
        self._listener.reclaim()


class _LearnSession:
    def __init__(
        self,
        open_source: Callable[[Callable[[Any], None]], _Source],
        *,
        show: Callable[[], ShowState],
        epoch: tuple[str, int],
    ) -> None:
        self.id = secrets.token_urlsafe(16)
        self.ended: str | None = None
        self._ear = Ear()
        self._show = show
        self._epoch = epoch
        self._lease_ends = time.monotonic() + LEASE_S
        self._source = open_source(self._hear)
        self._thread = PollThread(self._listen, name="midi-learn", manual=True, join_timeout=1.0)
        self._thread.start()

    def _hear(self, msg: Any) -> None:
        event = classify_message(msg)
        if event is not None:
            self._ear.hear(event, time.monotonic())

    def _listen(self, stop: threading.Event) -> None:
        reason = None
        try:
            while reason is None and not stop.wait(_LISTEN_PERIOD_S):
                self._source.pump(stop)
                reason = self._reason_to_end()
        finally:
            self._source.close()
            self.ended = reason or "Learning stopped."

    def _reason_to_end(self) -> str | None:
        if time.monotonic() >= self._lease_ends:
            return "Learning stopped, because the page stopped asking."
        if self._show().epoch != self._epoch:
            return "Learning stopped, because a show started or ended."
        return None

    def poll(self, *, finger_off: bool, forget: bool) -> dict[str, Any]:
        self._lease_ends = time.monotonic() + LEASE_S
        if forget:
            self._ear.forget()
        if finger_off:
            self._ear.finger_off()
        heard = self._ear.heard(time.monotonic())
        return {
            "id": self.id,
            "ended": self.ended,
            "heard": asdict(heard) if heard is not None else None,
        }

    def stop(self) -> None:
        self._thread.stop()


class MidiLearner:
    """The host's one learn session. Starting, stopping and closing wait on the
    MIDI system, so they stay off an event loop."""

    def __init__(self, show: Callable[[], ShowState]) -> None:
        self._show = show
        self._lock = threading.Lock()
        self._session: _LearnSession | None = None

    def start(self, port_name: str, *, borrow: bool) -> dict[str, Any]:
        """Listen to `port_name`. `borrow` is the user's agreement to take it
        from a running show, whose mappings then do nothing until learning
        ends."""
        if not MIDI_AVAILABLE:
            raise PortUnavailable(MISSING_EXTRA)
        with self._lock:
            if self._session is not None and self._session.ended is None:
                raise LearnRefused("another browser is learning on this host; stop it there first")
            show = self._show()
            if show.in_transit:
                raise LearnRefused("the show is starting or stopping; try again in a moment")
            if show.held_port == port_name and not borrow:
                raise LearnRefused(
                    "the running show uses this controller and would stop answering it "
                    "while you learn; that needs your go-ahead"
                )
            self._session = _LearnSession(
                _opener(port_name, show), show=self._show, epoch=show.epoch
            )
            return self._session.poll(finger_off=False, forget=False)

    def poll(self, session_id: str, *, finger_off: bool, forget: bool) -> dict[str, Any]:
        return self._named(session_id).poll(finger_off=finger_off, forget=forget)

    def stop(self, session_id: str) -> None:
        self._named(session_id).stop()

    def close(self) -> None:
        with self._lock:
            if self._session is not None:
                self._session.stop()

    def _named(self, session_id: str) -> _LearnSession:
        session = self._session
        if session is None or session.id != session_id:
            raise SessionGone("this learn session is over; start a new one")
        return session


def _opener(port_name: str, show: ShowState) -> Callable[[Callable[[Any], None]], _Source]:
    def open_source(hear: Callable[[Any], None]) -> _Source:
        if show.listener is not None and show.held_port == port_name:
            return _LentPort(show.listener, hear)
        try:
            if port_name not in mido.get_input_names():
                raise PortUnavailable("that controller is not connected to the host any more")
            return _OpenedPort(mido.open_input(port_name), hear)
        except PORT_ERRORS as e:
            log.warning("could not open the MIDI port %r: %s", port_name, e)
            raise PortUnavailable(
                "the host could not open that MIDI port; another program may be using it, "
                "and the host's log has the reason"
            ) from e

    return open_source
