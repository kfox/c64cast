"""Reading and saving controller profiles for the web console.

The files are the ones ``--midi-setup`` writes and ``[midi_control]`` loads
(:class:`~c64cast.control.transport.ControllerProfileStore`), and an entry is
judged by the check a config's own ``cc_map`` gets.

See docs/architecture/control.md#midi_learnpy--midi_profilespy--mapping-a-controller-from-the-web-console.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from c64cast._midi import MIDI_AVAILABLE, mido
from c64cast.app import paths, scene_factory
from c64cast.app.config import ConfigError, MidiControlCfg

from .midi_control import FeedbackMap, matching_profile_store
from .midi_learn import MISSING_EXTRA, PORT_ERRORS, ShowState
from .midi_setup import dedupe_mappings
from .transport import ControllerProfileStore, make_controller_profile_store

log = logging.getLogger(__name__)

MAX_PORT_NAME = 256
#: More than there are messages to map: 128 each of cc, note and pc, and MMC.
MAX_MAPPINGS = 512

PAD_LIGHT_HELP = {
    "channel": "MIDI channel the lights listen on, counting from 0",
    "off": "Nothing to show",
    "loaded": "A clip that is loaded",
    "armed": "A clip about to start (blinks)",
    "active": "The clip that is playing",
    "fx_on": "An effect layer that is on",
}


class ProfileRejected(ValueError):
    """A profile that will not be saved, and why."""


def overview(show: ShowState) -> dict[str, Any]:
    """The host's MIDI ports, and the profile each controller has or would get."""
    inputs, problem = _port_names("get_input_names")
    outputs, _ = _port_names("get_output_names")
    return {
        "available": MIDI_AVAILABLE,
        "problem": problem,
        "inputs": inputs,
        "outputs": outputs,
        "controllers": [
            *(_connected(port) for port in inputs),
            *(_describe(store, store.port()) for store in _unconnected_profiles(inputs)),
        ],
        "pad_lights": [
            {"name": name, "help": PAD_LIGHT_HELP[name], "hi": hi, "default": default}
            for name, hi, default in FeedbackMap.settings()
        ],
        "held_port": show.held_port,
    }


def _port_names(lister: str) -> tuple[list[str], str | None]:
    if not MIDI_AVAILABLE:
        return [], MISSING_EXTRA
    names: Callable[[], list[str]] = getattr(mido, lister)
    try:
        return list(dict.fromkeys(names())), None
    except PORT_ERRORS as e:
        log.warning("the MIDI system did not answer: %s", e)
        return [], "the host's MIDI system did not answer; the host's log has the reason"


def _unconnected_profiles(inputs: list[str]) -> list[ControllerProfileStore]:
    """One profile for each controller that is not connected, the one a show
    would load where the user keeps copies."""
    listed = {port.lower() for port in inputs}
    out = []
    for f in sorted(paths.controllers_dir().glob("*.json")):
        port = ControllerProfileStore(f).port()
        if port and _is_json(port) and port.lower() not in listed:
            listed.add(port.lower())
            out.append(_starting_point(make_controller_profile_store(port), port))
    return out


def _connected(port: str) -> dict[str, Any]:
    own = make_controller_profile_store(port)
    if own.path.exists() and not own.port():
        out = _describe(own, port)
        out["problem"] = "its saved profile cannot be read, and saving will replace it"
        return out
    return _describe(_starting_point(own, port), port)


def _starting_point(own: ControllerProfileStore, port: str) -> ControllerProfileStore:
    """The profile a show would load for `port`: its own, else the closest."""
    if own.port():
        return own
    return matching_profile_store(port, paths.controllers_dir()) or own


def _describe(store: ControllerProfileStore, port: str) -> dict[str, Any]:
    mappings, feedback = store.mappings(), store.feedback()
    problem = _why_unusable(mappings)
    if not _is_json([mappings, feedback, store.port()]):
        mappings, feedback = [], {}
        problem = "its saved profile holds a value that is not JSON, and saving will replace it"
    stored_port = store.port() if _is_json(store.port()) else ""
    return {
        "port": port,
        "profile": store.path.stem if store.path.exists() else None,
        "learned_as": stored_port if stored_port.lower() != port.lower() else "",
        "mappings": mappings if problem else dedupe_mappings(mappings),
        "feedback": feedback or None,
        "problem": problem,
    }


def _is_json(value: object) -> bool:
    """Whether a response can carry `value`: ``json`` reads NaN and an escaped
    lone surrogate, and an HTTP answer can hold neither."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError:
        return False
    return True


def _why_unusable(mappings: list[Any]) -> str | None:
    try:
        scene_factory.validate_midi_control_cfg(MidiControlCfg(enabled=True, cc_map=mappings))
    except ConfigError as e:
        return str(e)
    return None


def save(port: object, mappings: object, feedback: object = None) -> str:
    """Save `port`'s profile and return its name. Pad lights the caller does
    not mention stay as they are."""
    if not isinstance(port, str) or not port.strip() or len(port) > MAX_PORT_NAME:
        raise ProfileRejected("a profile needs the name of a MIDI port")
    if not isinstance(mappings, list) or len(mappings) > MAX_MAPPINGS:
        raise ProfileRejected(f"a profile needs a list of at most {MAX_MAPPINGS} mappings")
    if not _is_json([port, mappings, feedback]):
        raise ProfileRejected("a profile holds only text, numbers, true and false")
    problem = _why_unusable(mappings)
    if problem is not None:
        raise ProfileRejected(problem)
    own = make_controller_profile_store(port)
    existing = _starting_point(own, port).feedback()
    own.save(
        port,
        dedupe_mappings(mappings),
        feedback=_checked_feedback(existing if _is_json(existing) else {}, feedback),
    )
    return own.path.stem


def _checked_feedback(existing: dict[str, Any], changes: object) -> dict[str, Any]:
    if changes is None:
        return existing
    if not isinstance(changes, dict):
        raise ProfileRejected("pad lights need a table of values")
    output = changes.get("port", "")
    if not isinstance(output, str) or len(output) > MAX_PORT_NAME:
        raise ProfileRejected("the pad-light output needs the name of a MIDI port")
    states = {k: v for k, v in changes.items() if k != "port"}
    for name, value in states.items():
        if name not in FeedbackMap().to_dict() or not FeedbackMap.accepts(value, field=name):
            raise ProfileRejected(f"pad light {name!r} cannot be {value!r}")
    merged = {**existing, **changes}
    if merged.get("port") == "":
        del merged["port"]
    return merged
