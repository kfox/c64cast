"""Process-wide MIDI control surface for live performance: scene jumps, style
cycling, transport, and live effect/generator parameter sweeps from a MIDI
controller.

Unlike :mod:`c64cast.sid.midi_scene` (a *Scene*, live only while it is on
screen), this is a standalone service that runs for the whole process. It opens
its OWN ``mido.open_input()`` — mido ports are exclusive opens, so this is
always a second port, never shared with a running
:class:`~c64cast.sid.midi_scene.MidiScene` even on the same physical controller
(route the controller to two virtual MIDI ports, or use OS-level MIDI Thru, if
you want one physical device to feed both).

**Nothing here rebuilds a scene or touches the DMA socket on the reader
thread.** A discrete action sets a :class:`~c64cast.app.playlist.Playlist`
``threading.Event`` or enqueues onto the transport / performance queues the
playlist thread drains; a continuous parameter sweep is a plain unlocked
``setattr()`` the render loop picks up on its next read. So there is nothing to
coalesce: every message is dispatched immediately, on a 1 ms poll.

Ensemble targeting is by MIDI channel: channel *N* (1-based) addresses the Nth
system in ensemble order, and a reserved broadcast channel (default 16)
addresses every system at once. A performer retargets by switching their
controller's transmit channel. Single-system mode ignores channel entirely.

Requires the `midi` extra (``uv tool install --force 'c64cast[all]'``).

See docs/architecture/control.md#midi_controlpy--process-wide-midi-control-surface-optional-live-performance.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

from c64cast._midi import MIDI_AVAILABLE, PortWatch, mido, open_input_port, poll_pending
from c64cast._pollthread import PollThread
from c64cast._wire_log import LogThrottle
from c64cast.hw.machine_input import JOYSTICK_INPUTS, MOUSE_BUTTONS, is_joystick_port

from . import live_tune
from .transport import HOLD_ACTIONS, TransportEvent

if TYPE_CHECKING:
    from c64cast.app.config import MidiControlCfg
    from c64cast.app.playlist import Playlist

log = logging.getLogger(__name__)

_CC_TYPES = ("cc", "note", "pc", "mmc")
# One message per press and nothing on letting go.
_KINDS_WITHOUT_RELEASE = ("pc", "mmc")
# Mirrors config._MIDI_ACTION_CHOICES; tests/test_midi_control.py asserts the
# two sets match.
_ACTIONS = (
    "pause",
    "resume",
    "toggle_pause",
    "skip",
    "cycle_style",
    "jump",
    "param",
    # DJ-style video transport; these all bottom out in transport.py's
    # TransportSession.
    "transport.play_pause",
    "transport.stop",
    "transport.loop_toggle",
    "transport.rw",
    "transport.ff",
    "transport.jog",
    # transport.record arms a loop (the same _loop_a/_loop_b/_loop_state machine
    # transport.loop_toggle drives); loop_slot recalls/saves/clears a per-video
    # loop preset (save/clear are the Stop-held / Record-held pad chords — see
    # TransportSession._dispatch).
    "transport.record",
    "loop_slot",
    # Press-only: a tap flips the OSD top/bottom, a double-tap
    # (<_OSD_DOUBLE_TAP_S) hides it, a tap while hidden re-enables it.
    "osd.position",
    # Press-only: each hit feeds pl.tempo.tap().
    "tempo_tap",
    # note/PC/pad -> clip `slot`, fired quantized to pl.tempo. Release-aware
    # for a gate clip; see _RELEASE_AWARE_ACTIONS.
    "clip_launch",
    # Flips the `enabled` flag of effect layer `slot` (0-based) on the current
    # scene. A latched toggle: each press flips, releases are ignored.
    "fx_toggle",
    # `look_save` captures the active clip + effect-chain state to look `slot`;
    # `look_recall` re-fires it. Both press-only, needing an int `slot` >= 1.
    "look_save",
    "look_recall",
    # Holds joystick `input` on `port` (default 2) of a launched program while
    # the note is down. Release-aware; a no-op outside a launcher scene.
    "joystick",
    # The mouse the firmware drives on port 1: `mouse_button` holds button
    # `input` like `joystick`; `mouse_move` turns one axis of an XY pad (a cc
    # with absolute positions) into pointer motion. See _PadAxis.
    "mouse_button",
    "mouse_move",
)

# Double-tap window for the osd.position action (a second press within this many
# seconds hides the OSD instead of toggling its corner).
_OSD_DOUBLE_TAP_S = 0.4

# Actions where a release carries meaning; a release for anything else is dropped
# in _dispatch. Covers the transport hold actions (a held rw/ff ramp, a
# Record/Stop hold for the loop_slot pad chords), clip_launch (a gate clip plays
# while held), joystick and mouse_button (a held direction or button).
_RELEASE_AWARE_ACTIONS = (
    "transport.rw",
    "transport.ff",
    "transport.record",
    "transport.stop",
    "clip_launch",
    "joystick",
    "mouse_button",
)

# A cc value at or above this is a press, below it a release: the MIDI spec's
# on/off split for switch controllers.
CC_PRESS_MIN = 64

# Actions that read a cc's value as a position or a delta, so a low value is
# not a release.
_POSITION_ACTIONS = ("param", "transport.jog", "mouse_move")

# Actions that do nothing but last until their release, so a mapping that never
# releases would leave them on for good.
_HELD_ACTIONS = ("transport.rw", "transport.ff", "joystick", "mouse_button")

_NO_LATCHING_ACTIONS = _POSITION_ACTIONS + _HELD_ACTIONS

# MMC (MIDI Machine Control) transport command bytes, from the SysEx frame
# `F0 7F <dev> 06 <cmd> F7`: 01 stop, 02 play, 04 FF, 05 RW, 06 record,
# 09 pause. Shared between cc_map validation and the runtime SysEx parser. An
# MMC frame never carries a release, so a record/stop mapped to `mmc` cannot
# drive the loop_slot pad chords — those need a `note` or a momentary `cc`.
_MMC_COMMANDS = frozenset({0x01, 0x02, 0x04, 0x05, 0x06, 0x09})

# 1ms poll — mirrors MidiScene._reader's interval ("keeps note latency
# tight"). No coalescing here (see module docstring): every message this
# module receives is a plain in-process Event/attribute write, not a DMA
# write, so there's no burst risk to throttle against.
_POLL_INTERVAL_S = 0.001

# `mouse_move` scale: HID counts per pad step, so a full sweep of the pad
# crosses most of a 320-pixel screen at the machine's default sensitivity.
_PAD_DEFAULT_SCALE = 2.0
_PAD_MAX_SCALE = 16.0
_PAD_AXES = ("x", "y")
# What separates a stroke from a finger set down somewhere else. Within a
# stroke one message moves at most _PAD_STROKE_MAX_STEP; after the pad has been
# quiet for _PAD_QUIET_S the finger may have lifted, and only a slow drag's
# one or two steps carry on.
_PAD_STROKE_MAX_STEP = 32
_PAD_QUIET_S = 0.1
_PAD_CREEP_MAX_STEP = 2


class _PadAxis:
    """One axis of an XY pad, which reports where the finger is (0-127),
    turned into how far it moved, as a trackpad does. A change too large to
    belong to the stroke in progress moves nothing and becomes the new anchor,
    so lifting and touching down elsewhere does not fling the pointer."""

    def __init__(self) -> None:
        self._last: int | None = None
        self._last_at = 0.0

    def step(self, value: int, now: float) -> int:
        last, self._last = self._last, value
        quiet = now - self._last_at >= _PAD_QUIET_S
        self._last_at = now
        if last is None:
            return 0
        change = value - last
        limit = _PAD_CREEP_MAX_STEP if quiet else _PAD_STROKE_MAX_STEP
        return change if abs(change) <= limit else 0


@dataclass(frozen=True)
class _CCMapping:
    kind: str  # "cc" | "note" | "pc" | "mmc"
    number: int  # 0-127 (cc/note/pc), or an MMC command byte (mmc)
    action: str  # one of _ACTIONS
    scene: int | None = None  # for "jump"
    target: str | None = None  # for "param": "effect.<name>" | "source.<name>"
    mode: str | None = None  # for "transport.jog": "abs" | "rel" (None -> "rel")
    slot: int | None = None  # loop_slot/clip_launch: pad/preset (>= 1); fx_toggle: layer (>= 0)
    port: int | None = None  # joystick: 1 or 2 (None -> 2)
    input: str | None = None  # joystick / mouse_button: an input name of machine_input
    axis: str | None = None  # mouse_move: "x" | "y"
    scale: float = _PAD_DEFAULT_SCALE  # mouse_move: HID counts per pad step
    invert: bool = False  # mouse_move: against the pad's direction
    latching: bool = False  # cc button: every message is a press, whatever its value


def accepts_latching(action: str) -> bool:
    """Whether a ``cc`` entry for `action` may set ``latching = true``."""
    return action not in _NO_LATCHING_ACTIONS


def _is_press(mapping: _CCMapping, value: int, pressed: bool) -> bool:
    """Whether a message is a press for `mapping`. `pressed` is
    :func:`classify_message`'s verdict, which stands for every kind but ``cc``."""
    if mapping.kind != "cc" or mapping.latching or mapping.action in _POSITION_ACTIONS:
        return pressed
    return value >= CC_PRESS_MIN


def _never_releases(mapping: _CCMapping) -> bool:
    return mapping.latching or mapping.kind in _KINDS_WITHOUT_RELEASE


def _parse_cc_map(raw: list[dict[str, Any]]) -> dict[tuple[str, int], _CCMapping]:
    """Parse cc_map dicts into a (kind, number)-keyed lookup table. Raises
    ValueError on a malformed entry — mirrors scene_factory.validate_midi_control_cfg's
    checks, kept independent so this module is testable without config.py's
    ConfigError (the same "config stays import-light" rationale in reverse:
    midi_control.py doesn't need to import config's private choice tuples).
    A later entry with the same (kind, number) overwrites an earlier one, same
    as any TOML list — matches user-override-wins for the shipped defaults."""
    out: dict[tuple[str, int], _CCMapping] = {}
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"cc_map[{i}] must be a table, got {entry!r}")
        kind = entry.get("type")
        if kind not in _CC_TYPES:
            raise ValueError(f"cc_map[{i}].type must be one of {_CC_TYPES}, got {kind!r}")
        number = entry.get("number")
        if not isinstance(number, int) or not 0 <= number <= 127:
            raise ValueError(f"cc_map[{i}].number must be 0..127, got {number!r}")
        if kind == "mmc" and number not in _MMC_COMMANDS:
            raise ValueError(
                f"cc_map[{i}] type 'mmc' number must be one of "
                f"{sorted(_MMC_COMMANDS)} (an MMC command byte), got {number!r}"
            )
        action = entry.get("action")
        if action not in _ACTIONS:
            raise ValueError(f"cc_map[{i}].action must be one of {_ACTIONS}, got {action!r}")
        scene = entry.get("scene")
        if action == "jump" and (
            not isinstance(scene, int) or isinstance(scene, bool) or scene < 0
        ):
            raise ValueError(f"cc_map[{i}] action 'jump' needs an int 'scene' >= 0, got {scene!r}")
        target = entry.get("target")
        if action == "param" and (not isinstance(target, str) or "." not in target):
            raise ValueError(
                f"cc_map[{i}] action 'param' needs a string 'target' "
                "('effect.<name>' or 'source.<name>')"
            )
        mode = entry.get("mode")
        if action == "transport.jog" and mode is not None and mode not in ("abs", "rel"):
            raise ValueError(
                f"cc_map[{i}] action 'transport.jog' mode must be 'abs' or 'rel', got {mode!r}"
            )
        slot = entry.get("slot")
        if action in ("loop_slot", "clip_launch", "look_save", "look_recall") and (
            not isinstance(slot, int) or isinstance(slot, bool) or slot < 1
        ):
            raise ValueError(f"cc_map[{i}] action {action!r} needs an int 'slot' >= 1")
        # fx_toggle addresses a 0-based effect-chain layer, so >= 0.
        if action == "fx_toggle" and (
            not isinstance(slot, int) or isinstance(slot, bool) or slot < 0
        ):
            raise ValueError(f"cc_map[{i}] action 'fx_toggle' needs an int 'slot' >= 0")
        port = entry.get("port")
        joystick_input = entry.get("input")
        if action == "joystick":
            if kind not in ("note", "cc"):
                raise ValueError(
                    f"cc_map[{i}] action 'joystick' needs type 'note' or 'cc', got {kind!r}"
                )
            if port is not None and not is_joystick_port(port):
                raise ValueError(f"cc_map[{i}] action 'joystick' port must be 1 or 2, got {port!r}")
            if joystick_input not in JOYSTICK_INPUTS:
                raise ValueError(
                    f"cc_map[{i}] action 'joystick' needs an 'input' in {JOYSTICK_INPUTS}"
                )
        if action == "mouse_button":
            if kind not in ("note", "cc"):
                raise ValueError(
                    f"cc_map[{i}] action 'mouse_button' needs type 'note' or 'cc', got {kind!r}"
                )
            if joystick_input not in MOUSE_BUTTONS:
                raise ValueError(
                    f"cc_map[{i}] action 'mouse_button' needs an 'input' in {MOUSE_BUTTONS}"
                )
        axis = entry.get("axis")
        scale = entry.get("scale", _PAD_DEFAULT_SCALE)
        invert = entry.get("invert", False)
        if action == "mouse_move":
            if kind != "cc":
                raise ValueError(f"cc_map[{i}] action 'mouse_move' needs type 'cc', got {kind!r}")
            if axis not in _PAD_AXES:
                raise ValueError(f"cc_map[{i}] action 'mouse_move' needs an 'axis' in {_PAD_AXES}")
            if not _is_pad_scale(scale):
                raise ValueError(
                    f"cc_map[{i}] action 'mouse_move' scale must be a number in "
                    f"(0, {_PAD_MAX_SCALE}], got {scale!r}"
                )
            if not isinstance(invert, bool):
                raise ValueError(f"cc_map[{i}] action 'mouse_move' invert must be true or false")
        latching = entry.get("latching", False)
        if not isinstance(latching, bool):
            raise ValueError(f"cc_map[{i}].latching must be true or false, got {latching!r}")
        if latching and kind != "cc":
            raise ValueError(f"cc_map[{i}] latching = true needs type 'cc', got {kind!r}")
        if latching and not accepts_latching(action):
            raise ValueError(
                f"cc_map[{i}] action {action!r} does not take latching = true: it follows the "
                "cc's value, or lasts until a release that latching would discard"
            )
        out[(kind, number)] = _CCMapping(
            kind=kind,
            number=number,
            action=action,
            scene=scene,
            target=target,
            mode=mode,
            slot=slot,
            port=port,
            input=joystick_input,
            axis=axis,
            scale=float(scale),
            invert=invert,
            latching=latching,
        )
    if any(m.action == "joystick" and m.port == 1 for m in out.values()) and any(
        m.action.startswith("mouse_") for m in out.values()
    ):
        raise ValueError(
            "cc_map maps both a joystick on port 1 and the mouse, which the firmware "
            "drives on port 1 too"
        )
    return out


def _is_pad_scale(scale: object) -> bool:
    return (
        isinstance(scale, (int, float))
        and not isinstance(scale, bool)
        and 0 < scale <= _PAD_MAX_SCALE
    )


def _parse_mmc_sysex(data: tuple[int, ...]) -> int | None:
    """Parse an MMC transport SysEx frame. mido strips the F0/F7 framing, so
    a `F0 7F <dev> 06 <cmd> F7` message arrives as `msg.data == (0x7F, dev,
    0x06, cmd)`. The device byte is wildcarded (any value, including the
    0x7F "all devices" broadcast — the shipped-default assumption, since a
    performer's DAW/controller rarely knows or cares about our device ID).
    Returns the command byte, or None if `data` isn't a recognized MMC
    transport frame."""
    if len(data) != 4 or data[0] != 0x7F or data[2] != 0x06:
        return None
    cmd = data[3]
    return cmd if cmd in _MMC_COMMANDS else None


def classify_message(msg: Any) -> tuple[str, int, int, bool] | None:
    """Normalize a mido message to ``(kind, number, value, pressed)``, or None
    when it isn't a mappable message (pitchwheel, clock, an unrecognized SysEx).

    - ``kind`` is one of ``_CC_TYPES`` (cc/note/pc/mmc);
    - ``number`` is the CC/note/PC number, or the MMC command byte;
    - ``value`` is the CC value / note velocity / PC program (127 for MMC);
    - ``pressed`` is False only for a note release (note_off or note_on vel 0).
      A CC is always True here: whether its value is a button state or a knob
      position is the mapping's to say (:func:`_is_press`).

    Shared by :meth:`MidiControlListener._dispatch` and the ``--midi-setup``
    learn loop (:mod:`c64cast.control.midi_setup`) so the two read a controller
    identically — a learned mapping can't disagree with how the listener will
    later interpret the same message."""
    if msg.type == "sysex":
        cmd = _parse_mmc_sysex(tuple(msg.data))
        return ("mmc", cmd, 127, True) if cmd is not None else None
    if msg.type == "note_on" and msg.velocity > 0:
        return ("note", msg.note, msg.velocity, True)
    if msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
        return ("note", msg.note, 0, False)
    if msg.type == "control_change":
        return ("cc", msg.control, msg.value, True)
    if msg.type == "program_change":
        return ("pc", msg.program, msg.program, True)
    return None


def matching_profile_store(opened_port_name: str, profiles_dir: Path) -> Any:
    """Return the :class:`~c64cast.control.transport.ControllerProfileStore` whose learned
    port name matches the currently-opened MIDI port (case-insensitive substring,
    either direction — OS port names sometimes gain/lose an index suffix between
    runs). The file a save for this port writes wins outright, over any copy
    the user keeps beside it, then another holding the port's own name, then the
    most-specific match (longest stored port name); no match → None. Shared by the mapping and
    LED-feedback profile loaders and the web console, so all resolve the *same*
    profile for a port."""
    from .transport import ControllerProfileStore, controller_profile_path

    opened = opened_port_name.lower()
    own = ControllerProfileStore(controller_profile_path(opened_port_name, profiles_dir))
    if own.port().lower() == opened:
        return own
    best: tuple[int, Any] | None = None
    try:
        candidates = sorted(profiles_dir.glob("*.json"))
    except OSError:
        return None
    for f in candidates:
        store = ControllerProfileStore(f)
        port = store.port()
        if not port:
            continue
        pl = port.lower()
        if pl == opened:
            return store
        if (pl in opened or opened in pl) and (best is None or len(port) > best[0]):
            best = (len(port), store)
    return best[1] if best is not None else None


def _find_profile_for_port(opened_port_name: str, profiles_dir: Path) -> list[dict[str, Any]]:
    """The cc_map mappings contributed by the profile matching `opened_port_name`
    (see :func:`matching_profile_store`); ``[]`` when none matches."""
    store = matching_profile_store(opened_port_name, profiles_dir)
    return store.mappings() if store is not None else []


def _load_profile_feedback(
    controller_profile: str, opened_port_name: str | None, profiles_dir: Path | None = None
) -> dict[str, Any]:
    """Resolve the LED-feedback block a controller profile contributes (Phase 4),
    resolving `controller_profile` exactly like :func:`_load_profile_mappings`:
    ``"off"`` → none, ``"auto"`` → the profile matching the opened port,
    ``"<name>"`` → the ``<name>.json`` profile. Any lookup problem yields ``{}``
    (feedback then falls back to the shipped :class:`FeedbackMap` defaults)."""
    if controller_profile == "off":
        return {}
    from c64cast.app import paths

    from .transport import ControllerProfileStore

    base = profiles_dir if profiles_dir is not None else paths.controllers_dir()
    if controller_profile == "auto":
        if not opened_port_name:
            return {}
        store = matching_profile_store(opened_port_name, base)
    else:
        store = ControllerProfileStore(base / f"{controller_profile}.json")
    return store.feedback() if store is not None else {}


def _load_profile_mappings(
    controller_profile: str, opened_port_name: str | None, profiles_dir: Path | None
) -> list[dict[str, Any]]:
    """Resolve the cc_map-style mappings a controller profile contributes:
    ``"off"`` → none; ``"auto"`` → the profile matching the opened port (see
    :func:`_find_profile_for_port`); ``"<name>"`` → the ``<name>.json`` profile.
    Any lookup problem (no port yet, missing file, corrupt JSON) yields ``[]``."""
    if controller_profile == "off":
        return []
    from c64cast.app import paths

    from .transport import ControllerProfileStore

    base = profiles_dir if profiles_dir is not None else paths.controllers_dir()
    if controller_profile == "auto":
        if not opened_port_name:
            return []
        return _find_profile_for_port(opened_port_name, base)
    return ControllerProfileStore(base / f"{controller_profile}.json").mappings()


def resolve_effective_cc_map(
    base_cc_map: list[dict[str, Any]],
    cc_map_is_default: bool,
    controller_profile: str,
    opened_port_name: str | None,
    *,
    profiles_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Layer a controller profile under/over the config's cc_map, in the
    precedence order **shipped-defaults < profile < explicit cc_map**, and return
    the concatenated list to feed :func:`_parse_cc_map` (later ``(kind, number)``
    wins, so concatenation order *is* precedence).

    - ``cc_map_is_default`` (the user authored no cc_map, so ``base_cc_map`` is
      the shipped defaults): ``defaults + profile`` — the profile layers over the
      defaults and can reclaim their note/CC numbers.
    - explicit cc_map (the user wrote one, including ``[]``): ``profile + user`` —
      the user's entries win over the profile, and the shipped defaults are *not*
      re-injected (``[]`` still disables everything the profile doesn't map)."""
    profile = _load_profile_mappings(controller_profile, opened_port_name, profiles_dir)
    if cc_map_is_default:
        return [*base_cc_map, *profile]
    return [*profile, *base_cc_map]


# A grid controller (Launchpad / APC / KeyLab pads) lights a pad by sending it a
# note-on to the pad's own note number, with the VELOCITY selecting a color.
# That velocity->color convention is a property of the *controller*, so it lives
# in the learned controller profile's `feedback` block rather than the config;
# the shipped defaults below are Launchpad-X programmer-mode palette indices.
# `[performance].midi_feedback` enables the output and
# `[performance].feedback_port` (or the profile's own `port`) picks the device.
#
# The "armed / counting-in" blink is done host-side by the feedback thread
# alternating the pad between the `armed` color and `off`, so it needs no
# controller-specific pulse/flash channel and works on any grid.

# Feedback poll cadence (20 Hz) and the armed-pad blink half-period: cheap
# in-memory reads plus a handful of note-ons per second, never a DMA touch.
_LED_POLL_INTERVAL_S = 0.05
_LED_BLINK_HALF_PERIOD_S = 0.25

# The velocity fields of a FeedbackMap / a profile `feedback` block (excludes
# `port`, which is a device name, not a velocity).
_FEEDBACK_KEYS: tuple[str, ...] = ("channel", "off", "loaded", "armed", "active", "fx_on")
_MIDI_CHANNEL_MAX = 15
_MIDI_DATA_MAX = 127


@dataclass(frozen=True)
class FeedbackMap:
    """Per-controller LED velocity convention: the note velocity that lights a
    pad in each performance state, and the 0-based MIDI channel the LED note-ons
    go out on. Defaults are Launchpad-X programmer-mode palette indices (off /
    dim-gray / yellow / green / blue); a learned controller profile overrides
    them via :func:`from_dict`."""

    channel: int = 0
    off: int = 0  # extinguish a pad
    loaded: int = 1  # a clip slot bound to a pad, idle (dim)
    armed: int = 13  # armed + building, blinked on/off (yellow)
    active: int = 21  # the live clip (green)
    fx_on: int = 45  # an enabled (not bypassed) effect layer (blue)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> FeedbackMap:
        """Build from a profile's `feedback` block, tolerantly: a non-int / bool /
        out-of-range value for any field falls back to that field's default, and
        unknown keys (including `port`) are ignored. A missing/empty block yields
        all defaults — a malformed profile can never break feedback."""
        if not raw:
            return cls()
        default = cls()
        vals: dict[str, int] = {}
        for k in _FEEDBACK_KEYS:
            v = raw.get(k)
            vals[k] = v if cls.accepts(v, field=k) else getattr(default, k)
        return cls(**vals)

    @staticmethod
    def accepts(value: Any, *, field: str) -> TypeGuard[int]:
        """Whether `value` is usable for `field`: an int (not a bool) in the
        range mido accepts for it — a channel, or a velocity."""
        top = _MIDI_CHANNEL_MAX if field == "channel" else _MIDI_DATA_MAX
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= top

    @classmethod
    def settings(cls) -> list[tuple[str, int, int]]:
        """Every field as ``(name, highest value, default)``."""
        return [
            (k, _MIDI_CHANNEL_MAX if k == "channel" else _MIDI_DATA_MAX, getattr(cls(), k))
            for k in _FEEDBACK_KEYS
        ]

    def to_dict(self) -> dict[str, int]:
        return {k: getattr(self, k) for k in _FEEDBACK_KEYS}


def compute_pad_leds(
    clip_pads: list[tuple[int, int]],
    fx_pads: list[tuple[int, int]],
    active_slots: set[int],
    armed_slots: set[int],
    fx_enabled: set[int],
    fmap: FeedbackMap,
    *,
    blink_on: bool,
) -> dict[int, int]:
    """The desired ``note -> velocity`` LED map for one feedback poll.

    A clip pad (``(note, slot)``) is lit `active` (bright) when its slot is the
    live clip, `armed` (blinked — the `armed` color on the on-phase, `off` on the
    off-phase, so any controller blinks with no special flash channel) when it is
    arming, else `loaded` (dim). An fx pad (``(note, layer)``) is `fx_on` when its
    layer is enabled (i.e. not bypassed), else `off`. When one note is claimed by
    more than one role the brighter velocity wins (pads are normally unique, so
    this only matters for a deliberately overlapped mapping)."""
    out: dict[int, int] = {}

    def _set(note: int, vel: int) -> None:
        out[note] = max(out.get(note, 0), vel)

    for note, slot in clip_pads:
        if slot in active_slots:
            _set(note, fmap.active)
        elif slot in armed_slots:
            _set(note, fmap.armed if blink_on else fmap.off)
        else:
            _set(note, fmap.loaded)
    for note, layer in fx_pads:
        _set(note, fmap.fx_on if layer in fx_enabled else fmap.off)
    return out


class MidiControlListener:
    """Opens its own MIDI input port and dispatches mapped messages to one
    or more :class:`~c64cast.app.playlist.Playlist` instances. Construct via
    :func:`build_midi_control_listener`; call :meth:`start` / :meth:`stop`
    to run the reader thread for the life of the process."""

    def __init__(
        self,
        playlists: Mapping[str, Playlist],
        cc_map: list[dict[str, Any]],
        *,
        port: str | None = None,
        broadcast_channel: int = 16,
        jump_transition: str = "cut",
        cc_map_is_default: bool = True,
        controller_profile: str = "off",
        profiles_dir: Path | None = None,
        clock_port: str | None = None,
        feedback_enabled: bool = False,
        feedback_port: str | None = None,
    ) -> None:
        if not playlists:
            raise ValueError("midi_control needs at least one playlist")
        self._playlists = dict(playlists)
        self._all = list(self._playlists.values())
        self.port_name = port
        self.broadcast_channel = broadcast_channel
        self.jump_transition = jump_transition
        # Kept raw so start() can layer the controller profile on *after* the
        # port opens (the "auto" match needs the resolved port name). Parsed up
        # front too, so a listener built but never started still has a usable
        # mapping.
        self._base_cc_map = cc_map
        self._cc_map_is_default = cc_map_is_default
        self._controller_profile = controller_profile
        self._profiles_dir = profiles_dir
        self._mapping = _parse_cc_map(cc_map)
        self._midi_port: Any = None
        self._opened_port_name: str | None = None
        # Optional dedicated MIDI clock port: when the external clock arrives on
        # a different port than the control surface, this second input gets its
        # own reader thread that only feeds the tempo grid. None = clock rides
        # the control port.
        self.clock_port_name = clock_port
        self._clock_port: Any = None
        self._clock_port_match = ""
        # One PollThread per reader; the clock/feedback ones only start when
        # their port opens. Each loop watches its own stop event (manual mode).
        self._reader_poll = PollThread(
            self._reader, name="midi-control-reader", manual=True, join_timeout=1.0
        )
        self._clock_poll = PollThread(
            self._clock_reader, name="midi-clock-reader", manual=True, join_timeout=1.0
        )
        self._feedback_poll = PollThread(
            self._feedback_reader, name="midi-led-feedback", manual=True, join_timeout=1.0
        )
        self._port_watch = PortWatch(
            lambda: self._opened_port_name,
            self._release_held_inputs,
            label="midi_control",
            releases="held controls",
            logger=log,
            name="midi-port-watch",
        )
        self._clock_port_watch = PortWatch(
            lambda: self._clock_port_match,
            lambda: None,
            label="midi_control",
            releases="nothing; the beat grid holds until the clock resumes",
            logger=log,
            name="midi-clock-port-watch",
        )
        # (id(playlist), what holds it, which one) -> the call that releases it
        self._held_inputs: dict[tuple[int, int | str, int | str], Callable[[], None]] = {}
        self._held_inputs_lock = threading.Lock()
        self._borrower: Callable[[Any], None] | None = None
        # Held across a dispatch, so a press already under way is noted as held
        # before `lend` releases what is.
        self._borrower_lock = threading.Lock()
        # Reader thread only, so unlocked.
        self._pad_axes: dict[tuple[int, int], _PadAxis] = {}
        self._warned_channels: set[int] = set()
        # A dispatch/clock-feed failure is per *message*, and the message comes
        # off the wire: a controller sending something this build mishandles
        # would buy a full traceback per message, on the thread a performer's
        # next pad press waits behind. One throttle per reader, so a jammed dispatch cannot
        # swallow the clock port's first report.
        self._dispatch_errors = LogThrottle(log)
        self._clock_feed_errors = LogThrottle(log)
        # `_apply` raising is per *message* too, and a held pad or a swept CC
        # repeats it at the controller's rate. One throttle for the site, not
        # one per (action, system).
        self._action_errors = LogThrottle(log)
        # Per-playlist last-tap time for the osd.position double-tap detection.
        self._osd_last_tap: dict[str, float] = {}
        # Opens a MIDI OUTPUT port (this module is otherwise input-only) and a
        # poll thread that lights pads for loaded/armed/active clips + enabled
        # effect layers; a no-op unless `feedback_enabled`. The velocity
        # convention (`_fmap`) comes from the matched controller profile,
        # falling back to the shipped Launchpad defaults.
        self._feedback_enabled = feedback_enabled
        self._feedback_port = feedback_port
        self._feedback_profile_port: str | None = None
        self._out_port: Any = None
        self._out_port_name = ""
        self._fmap = FeedbackMap()
        # note -> last velocity sent (feedback thread only; the diff cache).
        self._led_state: dict[int, int] = {}
        self._led_clip_pads: list[tuple[int, int]] = []  # (note, clip slot)
        self._led_fx_pads: list[tuple[int, int]] = []  # (note, effect layer)

    @property
    def opened_port(self) -> str | None:
        """The input port the control surface was opened on; None before
        :meth:`start`."""
        return self._opened_port_name

    def lend(self, borrower: Callable[[Any], None]) -> None:
        """Hand `borrower` every message but the clock until :meth:`reclaim`.
        What is held down is released, since its release now goes elsewhere."""
        with self._borrower_lock:
            self._borrower = borrower
        self._release_held_inputs()

    def reclaim(self) -> None:
        with self._borrower_lock:
            self._borrower = None

    def _open_port(self) -> None:
        self._midi_port, self._opened_port_name = open_input_port(
            self.port_name, label="midi_control"
        )

    def start(self) -> None:
        if mido is None:
            raise RuntimeError("midi_control requires mido: uv tool install --force 'c64cast[all]'")
        self._open_port()
        # Now the port name is known, layer the controller profile onto the
        # config's cc_map (shipped-defaults < profile < explicit — see
        # resolve_effective_cc_map) and re-parse.
        try:
            effective = resolve_effective_cc_map(
                self._base_cc_map,
                self._cc_map_is_default,
                self._controller_profile,
                self._opened_port_name,
                profiles_dir=self._profiles_dir,
            )
            self._mapping = _parse_cc_map(effective)
            n_profile = len(self._mapping) - len(_parse_cc_map(self._base_cc_map))
            if self._controller_profile != "off":
                log.info(
                    "midi_control: controller_profile=%r contributed %d net mapping(s)",
                    self._controller_profile,
                    max(0, n_profile),
                )
        except ValueError:
            # A malformed profile file must never take down the listener — keep
            # the already-parsed base mapping and warn.
            log.warning(
                "midi_control: controller profile %r is malformed — ignoring it",
                self._controller_profile,
                exc_info=True,
            )
        self._add_clip_pad_mappings()
        self._open_clock_port()
        # LED feedback needs the final effective mapping (for fx pads) and the
        # clip pad folds already done above, so set it up here.
        if self._feedback_enabled:
            self._setup_feedback()
        self._reader_poll.start()
        self._port_watch.start()
        if self._clock_port is not None:
            self._clock_poll.start()
            self._clock_port_watch.start()
        if self._out_port is not None:
            self._feedback_poll.start()
        log.info(
            "midi_control: listening (%d mapping(s), %d target(s)%s)",
            len(self._mapping),
            len(self._all),
            ", LED feedback" if self._out_port is not None else "",
        )

    def _add_clip_pad_mappings(self) -> None:
        """Fold each clip's own ``pad``/``pad_type`` (from [[performance.clips]])
        into the effective mapping as a ``clip_launch`` entry, so a clip fires
        from its declared note/PC with no separate cc_map line. An explicit
        cc_map/profile entry on the same (kind, number) wins (we never overwrite
        one already present). Clip pads carry no channel, so a pad shared across
        ensemble systems maps once (first system's slot wins by (kind, number) —
        write an explicit per-channel cc_map to diverge)."""
        for pl in self._all:
            for kind, number, slot in pl.performance.clip_pad_mappings():
                key = (kind, number)
                if key in self._mapping:
                    continue
                self._mapping[key] = _CCMapping(
                    kind=kind, number=number, action="clip_launch", slot=slot
                )

    def _open_clock_port(self) -> None:
        """Open a dedicated MIDI clock input when `clock_port_name` is set and
        resolves to a DIFFERENT port than the already-opened control port (mido
        opens are exclusive, so re-opening the control port would fail — and is
        pointless, since the clock already rides that port's reader). A missing /
        unmatched clock port is a warning, not fatal: control still works and an
        internal-tempo grid is unaffected."""
        if not self.clock_port_name:
            return
        assert mido is not None
        names = mido.get_input_names()
        match = next((n for n in names if self.clock_port_name.lower() in n.lower()), None)
        if match is None:
            log.warning(
                "midi_control: clock_port %r matches no MIDI input (available: %s) — "
                "clock will only be read on the control port",
                self.clock_port_name,
                names,
            )
            return
        if match == self._opened_port_name:
            log.info(
                "midi_control: clock_port %r is the control port — clock read there, "
                "no second port opened",
                match,
            )
            return
        try:
            self._clock_port = mido.open_input(match)
        except Exception:
            log.warning(
                "midi_control: could not open clock_port %r — clock read on the control port only",
                match,
                exc_info=True,
            )
            return
        self._clock_port_match = match
        log.info("midi_control: opened dedicated MIDI clock port %r", match)

    def _setup_feedback(self) -> None:
        """Resolve the controller profile's LED velocity convention, build the
        managed-pad lists from the effective mapping, and open the MIDI OUT port.
        Called from start() after the mapping + clip-pad folds are final."""
        raw = _load_profile_feedback(
            self._controller_profile, self._opened_port_name, self._profiles_dir
        )
        self._fmap = FeedbackMap.from_dict(raw)
        port = raw.get("port") if isinstance(raw, dict) else None
        self._feedback_profile_port = port if isinstance(port, str) and port else None
        self._build_led_pad_lists()
        self._open_output_port()

    def _build_led_pad_lists(self) -> None:
        """Collect the note pads this listener lights: each clip's note `pad`
        (from every playlist's clip grid; first-wins by note, matching
        `_add_clip_pad_mappings`) and every `fx_toggle` note mapping. PC/CC/MMC
        pads can't be lit (no note-on to send), so only `note` kinds are managed."""
        clip_pads: dict[int, int] = {}
        for pl in self._all:
            perf = getattr(pl, "performance", None)
            if perf is None:
                continue
            for pad_type, number, slot in perf.clip_pad_mappings():
                if pad_type == "note" and number not in clip_pads:
                    clip_pads[number] = slot
        self._led_clip_pads = list(clip_pads.items())
        self._led_fx_pads = [
            (number, m.slot or 0)
            for (kind, number), m in self._mapping.items()
            if m.action == "fx_toggle" and kind == "note"
        ]

    def _open_output_port(self) -> None:
        """Open the MIDI OUT port for LED feedback. Port selection order:
        `feedback_port` (config) → the profile's own `port` → the already-opened
        INPUT port name (same physical controller) → the first available output.
        A missing/unopenable output disables feedback (warned, never fatal)."""
        assert mido is not None
        try:
            names = mido.get_output_names()
        except Exception:
            names = []
        if not names:
            log.warning("midi_control: LED feedback enabled but no MIDI output ports available")
            return
        want = self._feedback_port or self._feedback_profile_port or self._opened_port_name
        match = next((n for n in names if want.lower() in n.lower()), None) if want else None
        if match is None:
            match = names[0]
        try:
            self._out_port = mido.open_output(match)
        except Exception:
            log.warning(
                "midi_control: could not open MIDI output %r for LED feedback", match, exc_info=True
            )
            return
        self._out_port_name = match
        log.info("midi_control: LED feedback on MIDI output %r", match)

    def _feedback_reader(self, stop: threading.Event) -> None:
        """Poll performance/effect state and push LED diffs to the grid. Emits
        only on change (a static state is silent after the first paint); the armed
        blink flips on `_LED_BLINK_HALF_PERIOD_S`. Extinguishes every managed pad
        on exit so the controller doesn't strand lit pads after shutdown."""
        if self._out_port is None:
            return
        reopen = self._port_watch.reopener(output=self._out_port_name)
        try:
            while not stop.is_set():
                self._out_port = reopen(self._out_port)
                blink_on = int(time.monotonic() / _LED_BLINK_HALF_PERIOD_S) % 2 == 0
                self._emit_led_diff(self._compute_led_map(blink_on))
                time.sleep(_LED_POLL_INTERVAL_S)
        except Exception:
            log.exception("midi_control feedback reader crashed")
        finally:
            self._extinguish_all()

    def _compute_led_map(self, blink_on: bool) -> dict[int, int]:
        """Snapshot the active/armed clip slots and enabled effect layers across
        every playlist, then resolve the desired pad velocities. Reads are
        GIL-atomic ref/attr reads (no lock needed) — the same cheap-read rule the
        rest of this thread follows."""
        active: set[int] = set()
        armed: set[int] = set()
        fx_enabled: set[int] = set()
        for pl in self._all:
            perf = getattr(pl, "performance", None)
            if perf is not None:
                a = perf.active_slot
                if a is not None:
                    active.add(a)
                r = perf.armed_slot
                if r is not None:
                    armed.add(r)
            effects = getattr(getattr(pl, "current", None), "effects", None)
            if effects:
                for idx, eff in enumerate(effects):
                    if getattr(eff, "enabled", True):
                        fx_enabled.add(idx)
        return compute_pad_leds(
            self._led_clip_pads,
            self._led_fx_pads,
            active,
            armed,
            fx_enabled,
            self._fmap,
            blink_on=blink_on,
        )

    def _emit_led_diff(self, desired: dict[int, int]) -> None:
        for note, vel in desired.items():
            if self._led_state.get(note) == vel:
                continue
            if self._send_led(note, vel):
                self._led_state[note] = vel

    def _send_led(self, note: int, velocity: int) -> bool:
        port = self._out_port
        if port is None:
            return False
        try:
            port.send(
                mido.Message("note_on", channel=self._fmap.channel, note=note, velocity=velocity)
            )
            return True
        except Exception:
            log.debug("midi_control: LED send failed", exc_info=True)
            return False

    def _extinguish_all(self) -> None:
        """Send `off` to every managed pad (and anything we ever lit) and clear
        the diff cache. Best-effort — a dead port just no-ops."""
        notes = (
            {n for n, _ in self._led_clip_pads}
            | {n for n, _ in self._led_fx_pads}
            | set(self._led_state)
        )
        for note in notes:
            self._send_led(note, self._fmap.off)
        self._led_state.clear()

    def stop(self) -> None:
        # Signal every loop before joining any, so they wind down in
        # parallel (matching the old shared stop event) rather than serially.
        polls = (
            self._reader_poll,
            self._clock_poll,
            self._feedback_poll,
            self._port_watch,
            self._clock_port_watch,
        )
        for poll in polls:
            poll.stop_event.set()
        for poll in polls:
            poll.stop()
        for attr in ("_midi_port", "_clock_port", "_out_port"):
            port = getattr(self, attr)
            if port is not None:
                try:
                    port.close()
                except Exception:
                    log.debug("midi_control: port close failed", exc_info=True)
                setattr(self, attr, None)

    def _reader(self, stop: threading.Event) -> None:
        port = self._midi_port
        if port is None:
            return
        reopen = self._port_watch.reopener()
        try:
            while not stop.is_set():
                port = self._midi_port = reopen(port)
                for msg in poll_pending(port, stop) if port is not None else ():
                    try:
                        self._dispatch(msg)
                    except Exception:
                        self._dispatch_errors.exception("midi_control: dispatch failed for %r", msg)
                time.sleep(_POLL_INTERVAL_S)
        except Exception:
            log.exception("midi_control reader crashed")

    def _clock_reader(self, stop: threading.Event) -> None:
        """Reader for the dedicated clock port (opened only when clock_port names
        a distinct device). Feeds the tempo grid and nothing else — clock
        messages carry no channel and map to no action."""
        port = self._clock_port
        if port is None:
            return
        reopen = self._clock_port_watch.reopener()
        try:
            while not stop.is_set():
                port = self._clock_port = reopen(port)
                for msg in poll_pending(port, stop) if port is not None else ():
                    try:
                        self._feed_tempo(msg)
                    except Exception:
                        self._clock_feed_errors.exception(
                            "midi_control: clock feed failed for %r", msg
                        )
                time.sleep(_POLL_INTERVAL_S)
        except Exception:
            log.exception("midi_control clock reader crashed")

    def _note_held(
        self,
        pl: Playlist,
        holder: int | str,
        name: int | str,
        pressed: bool,
        release: Callable[[], None],
    ) -> None:
        key = (id(pl), holder, name)
        with self._held_inputs_lock:
            if pressed:
                self._held_inputs[key] = release
            else:
                self._held_inputs.pop(key, None)

    def _release_held_inputs(self) -> None:
        with self._held_inputs_lock:
            held = self._held_inputs
            self._held_inputs = {}
        for release in held.values():
            release()

    @staticmethod
    def _release_on_scene(pl: Playlist, scene: Any, release: Callable[[], None]) -> None:
        if pl.current is scene:
            release()

    def _targets(self, msg: Any) -> list[Playlist]:
        """channel == broadcast_channel-1 -> every playlist; other channel N
        (0-based) -> the Nth playlist in ensemble order if in range, else no
        target (logged once at debug, not per-message — a performer's
        controller idly sending on unrelated channels shouldn't spam logs).
        A message with no channel (an MMC SysEx) goes to every playlist, as the
        clock does. Single-playlist mode ignores channel entirely."""
        if len(self._all) <= 1:
            return self._all
        channel = getattr(msg, "channel", None)
        if channel is None or channel == self.broadcast_channel - 1:
            return self._all
        if 0 <= channel < len(self._all):
            return [self._all[channel]]
        if channel not in self._warned_channels:
            self._warned_channels.add(channel)
            log.debug(
                "midi_control: channel %d has no target system (channels 1..%d "
                "address a system; %d is the broadcast channel)",
                channel + 1,
                len(self._all),
                self.broadcast_channel,
            )
        return []

    def _feed_tempo(self, msg: Any) -> bool:
        """Fast path for MIDI real-time clock / transport / song-position
        messages: update every playlist's :class:`~c64cast.control.tempo.TempoClock`.
        Returns True when the message was a clock message (so `_dispatch` skips
        the normal mapping lookup — these carry no channel and aren't mappable
        actions). In-memory GIL-cheap writes only, never DMA — the same rule the
        rest of this reader thread follows. Clock messages have no channel, so
        they feed all systems (an ensemble stays phase-locked to one DAW)."""
        mt = getattr(msg, "type", None)
        if mt not in ("clock", "start", "continue", "stop", "songpos"):
            return False
        now = time.monotonic()
        for pl in self._all:
            pl.tempo.feed_message(msg, now)
        return True

    def _dispatch(self, msg: Any) -> None:
        if self._feed_tempo(msg):
            return
        with self._borrower_lock:
            if self._borrower is not None:
                self._borrower(msg)
            else:
                self._act_on(msg)

    def _act_on(self, msg: Any) -> None:
        classified = classify_message(msg)
        if classified is None:
            return  # pitchwheel, non-MMC sysex, unmapped real-time, etc.
        kind, number, value, pressed = classified
        mapping = self._mapping.get((kind, number))
        if mapping is None:
            return
        pressed = _is_press(mapping, value, pressed)
        if not pressed and mapping.action not in _RELEASE_AWARE_ACTIONS:
            return
        for pl in self._targets(msg):
            try:
                self._apply(pl, mapping, value, pressed)
            except Exception:
                self._action_errors.exception(
                    "midi_control: action %r failed on system %r", mapping.action, pl.name
                )

    def _apply(self, pl: Playlist, mapping: _CCMapping, value: int, pressed: bool = True) -> None:
        action = mapping.action
        if action == "pause":
            pl.pause_event.set()
        elif action == "resume":
            pl.resume_event.set()
        elif action == "toggle_pause":
            (pl.resume_event if pl.pause_event.is_set() else pl.pause_event).set()
        elif action == "skip":
            pl.skip_event.set()
        elif action == "cycle_style":
            pl.cycle_event.set()
        elif action == "jump":
            if mapping.scene is not None and 0 <= mapping.scene < len(pl.scenes):
                pl.request_jump(mapping.scene, skip_interstitial=self.jump_transition == "cut")
        elif action == "param":
            self._apply_param(pl, mapping.target, value, mapping.kind)
        elif action == "osd.position":
            # A tap toggles the OSD corner; a second tap within
            # _OSD_DOUBLE_TAP_S hides it; a tap while hidden re-enables it.
            # Timing is tracked per target playlist.
            now = time.monotonic()
            last = self._osd_last_tap.get(pl.name, 0.0)
            self._osd_last_tap[pl.name] = now
            pl.cycle_osd(double_tap=(now - last) < _OSD_DOUBLE_TAP_S)
        elif action == "tempo_tap":
            # Feeds the internal beat grid's tap-tempo averager. TempoClock.tap
            # is self-locked, so it runs directly on the reader thread.
            pl.tempo.tap(time.monotonic())
        elif action == "clip_launch":
            # The launch engine drains this on the playlist thread (arm →
            # background build → quantized swap). Release delivered for
            # gate/toggle.
            from .performance import ClipEvent

            slot = mapping.slot or 0
            pl.performance.enqueue(
                ClipEvent(slot=slot, pressed=pressed, no_release=_never_releases(mapping))
            )
            self._note_held(
                pl,
                "clip",
                slot,
                pressed,
                partial(pl.performance.enqueue, ClipEvent(slot=slot, pressed=False)),
            )
        elif action == "fx_toggle":
            # A plain bool write (GIL-atomic), so it runs directly on the reader
            # thread. Latched: only presses act; an out-of-range slot or a scene
            # with no such layer is a silent no-op.
            self._toggle_effect_layer(pl, mapping.slot or 0)
        elif action in ("look_save", "look_recall"):
            # The snapshot/recall runs on the playlist thread in
            # PerformanceSession.service, which is where the scene is read and
            # written.
            pl.performance.enqueue_look(mapping.slot or 1, save=action == "look_save")
        elif action == "joystick":
            # Only a launcher scene has a program to drive. It queues the
            # event for its own sender thread, so no REST runs here.
            inject = getattr(pl.current, "inject_joystick", None)
            if inject is not None and mapping.input is not None:
                joystick_port = mapping.port or 2
                inject(joystick_port, mapping.input, pressed)
                self._note_held(
                    pl,
                    joystick_port,
                    mapping.input,
                    pressed,
                    partial(
                        self._release_on_scene,
                        pl,
                        pl.current,
                        partial(inject, joystick_port, mapping.input, False),
                    ),
                )
        elif action == "mouse_button":
            press = getattr(pl.current, "inject_mouse_button", None)
            if press is not None and mapping.input is not None:
                press(mapping.input, pressed)
                self._note_held(
                    pl,
                    "mouse",
                    mapping.input,
                    pressed,
                    partial(
                        self._release_on_scene,
                        pl,
                        pl.current,
                        partial(press, mapping.input, False),
                    ),
                )
        elif action == "mouse_move":
            self._move_mouse(pl, mapping, value)
        elif action == "loop_slot":
            # Enqueue only — same rule as the transport.* branch below.
            pl.transport.enqueue(
                TransportEvent(
                    action="loop_slot",
                    pressed=pressed,
                    value=value,
                    slot=mapping.slot or 0,
                )
            )
        elif action.startswith("transport."):
            # Applied on the playlist thread inside TransportSession.tick.
            verb = action.removeprefix("transport.")
            pl.transport.enqueue(
                TransportEvent(
                    action=verb,
                    pressed=pressed,
                    value=value,
                    mode=mapping.mode or "rel",
                    no_release=verb in HOLD_ACTIONS and _never_releases(mapping),
                )
            )
            if action in _RELEASE_AWARE_ACTIONS:
                self._note_held(
                    pl,
                    "transport",
                    verb,
                    pressed,
                    partial(pl.transport.enqueue, TransportEvent(action=verb, pressed=False)),
                )

    def _move_mouse(self, pl: Playlist, mapping: _CCMapping, value: int) -> None:
        """Feed `value` to the pad axis `mapping` reads and move the launcher's
        mouse pointer by what it moved. The axis is tracked in every scene, so
        a launcher starts from where the finger already is. A pad's y grows
        upward and the mouse's downward."""
        axis = self._pad_axes.setdefault((id(pl), mapping.number), _PadAxis())
        step = axis.step(value, time.monotonic())
        move = getattr(pl.current, "inject_mouse_motion", None)
        if not step or move is None:
            return
        counts = step * mapping.scale * (-1 if mapping.invert else 1)
        if mapping.axis == "x":
            move(counts, 0.0)
        else:
            move(0.0, -counts)

    @staticmethod
    def _toggle_effect_layer(pl: Playlist, slot: int) -> None:
        """Flip the bypass (`enabled`) of effect-chain layer `slot` on the
        current scene. Out-of-range slot or a scene with no chain is a silent
        no-op. The `enabled` write is a GIL-atomic bool, safe on the reader
        thread; the render loop reads it next frame (Phase 3)."""
        scene = pl.current
        if scene is None:
            return
        effects = getattr(scene, "effects", None)
        if not effects or not 0 <= slot < len(effects):
            return
        eff = effects[slot]
        eff.enabled = not getattr(eff, "enabled", True)
        pl.post_osd(f"fx{slot} {'on' if eff.enabled else 'bypass'}")

    @staticmethod
    def _apply_param(pl: Playlist, target: str | None, value_0_127: int, kind: str = "cc") -> None:
        """Turn a mapped `param` knob. Target resolution, range mapping, the OSD
        line and the live-tune save-back all live in :mod:`live_tune`, shared
        with the WLED bridge and the web console; what is MIDI's own is the
        scale (0..127) and the meaning of the message kind — a CC is a position,
        so it selects across a choice list, while a note or program change is a
        momentary trigger with no position and so steps to the next choice."""
        if target is None:
            return
        live_tune.apply(
            pl,
            target,
            live_tune.Move(position=value_0_127, full_scale=127.0, cycle=kind != "cc"),
        )


def build_midi_control_listener(
    playlists: Mapping[str, Playlist],
    cfg: MidiControlCfg,
    *,
    clock_port: str | None = None,
    feedback_enabled: bool = False,
    feedback_port: str | None = None,
) -> MidiControlListener:
    """The one entry point cli.py calls (mirrors
    control_plane.start_control_server's shape, minus the auto-start — call
    .start() on the result). Raises RuntimeError when the `midi` extra isn't
    installed, same pattern MidiScene.__init__ already uses.

    `clock_port` (from [performance].clock_port) opens a dedicated MIDI clock
    input when the external tempo clock arrives on a different port than the
    control surface; None reads clock on the control port.

    `feedback_enabled` / `feedback_port` (from [performance].midi_feedback /
    .feedback_port) open a MIDI OUTPUT port and run the grid-controller LED
    feedback loop (Phase 4); the velocity->color convention comes from the matched
    controller profile's `feedback` block."""
    if not MIDI_AVAILABLE:
        raise RuntimeError("midi_control requires mido: uv tool install --force 'c64cast[all]'")
    return MidiControlListener(
        playlists,
        cfg.cc_map,
        port=cfg.port,
        broadcast_channel=cfg.broadcast_channel,
        jump_transition=cfg.jump_transition,
        cc_map_is_default=cfg.cc_map_is_default,
        controller_profile=cfg.controller_profile,
        clock_port=clock_port,
        feedback_enabled=feedback_enabled,
        feedback_port=feedback_port,
    )
