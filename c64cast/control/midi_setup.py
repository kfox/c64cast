"""``--midi-setup`` — the MIDI-learn wizard that writes a controller profile.

Watches the controller while you press or twist each control when prompted, and
writes a reusable
:class:`~c64cast.control.transport.ControllerProfileStore` profile so a plain
``c64cast --config …`` run (with ``[midi_control].controller_profile = "auto"``,
the default) picks the mappings up with no TOML edits.

Mirrors :mod:`c64cast.app.wizard`'s split: **pure helpers** (``detect_encoder``,
``dominant_control``, ``build_*`` — all testable with scripted fake-mido
messages) plus a **thin questionary shell** (:func:`run_setup`). Runs *instead
of* playback, like ``--init``. Needs the ``midi`` + ``wizard`` extras.

The learn loop reads a controller through
:func:`c64cast.control.midi_control.classify_message`, so a learned mapping
cannot disagree with how the listener will later interpret the same message;
the target picker is driven by :func:`c64cast.app.introspect.live_targets`.

See docs/architecture/control.md#midi_setuppy--the---midi-setup-midi-learn-wizard-phase-5.
"""

from __future__ import annotations

import math
import time
from collections import Counter
from typing import Any, NamedTuple

from c64cast._midi import MIDI_AVAILABLE, mido
from c64cast.app import introspect

from .midi_control import CC_PRESS_MIN, FeedbackMap, accepts_latching, classify_message
from .transport import make_controller_profile_store

# The transport / OSD buttons the wizard offers to learn, in prompt order.
# (label, action). An action that a button emits as MMC SysEx is auto-recognized
# (classify_message returns kind "mmc") — no separate MMC step needed.
_TRANSPORT_BUTTONS: tuple[tuple[str, str], ...] = (
    ("Play / Pause", "transport.play_pause"),
    ("Stop", "transport.stop"),
    ("Record (arms an A/B loop)", "transport.record"),
    ("Rewind (hold to scrub)", "transport.rw"),
    ("Fast-forward (hold to scrub)", "transport.ff"),
    ("Loop toggle (mark A / B)", "transport.loop_toggle"),
    ("OSD toggle (tap corner, double-tap hide)", "osd.position"),
)

# A learned knob detected as a relative encoder can drive the jog/scrub instead
# of sweeping a param — offered as an extra target for encoders.
_JOG_TARGET_LABEL = "transport.jog (DJ scrub — relative encoder)"

# How long to wait for a release still in flight once the user says the button
# is up.
_LATE_RELEASE_S = 0.3


class LearnedButton(NamedTuple):
    kind: str
    number: int
    latching: bool | None  # None for a kind other than "cc", which has no such setting


def detect_encoder(values: list[int]) -> bool:
    """Heuristic: does this CC's value stream look like a *relative* (endless)
    encoder rather than an absolute knob/fader?

    Relative encoders emit small two's-complement deltas — values clustering
    near 0 (1,2,3 = clockwise) and near 127 (127,126,125 = counter-clockwise) —
    and never traverse the mid-range, whereas a swept absolute knob passes
    through the middle. Requires a few samples so a single stray value can't
    trip it; the review step lets the user override either way."""
    if len(values) < 3:
        return False
    mids = [v for v in values if 8 <= v <= 119]
    extremes = [v for v in values if v <= 7 or v >= 120]
    return not mids and len(extremes) >= 3


def dominant_control(events: list[tuple[str, int, int, bool]]) -> tuple[str, int] | None:
    """Pick the ``(kind, number)`` a learn burst most likely intended: the most
    frequent one among *pressed* events (a button/pad may repeat; a knob emits
    many CCs). Returns None when the burst held no pressed, mappable event."""
    counts: Counter[tuple[str, int]] = Counter(
        (kind, number) for kind, number, _value, pressed in events if pressed
    )
    if not counts:
        return None
    # most_common ties break by insertion order (first-seen wins) — deterministic.
    return counts.most_common(1)[0][0]


def values_for(events: list[tuple[str, int, int, bool]], kind: str, number: int) -> list[int]:
    """The value stream for one ``(kind, number)`` in a learn burst (for
    :func:`detect_encoder`)."""
    return [v for k, n, v, _p in events if k == kind and n == number]


def sends_a_release(values: list[int]) -> bool:
    """Whether one press-and-let-go of a CC button sent both a pressed and a
    released value. In either order: a button wired the other way round sends 0
    going down and 127 coming up, and is momentary all the same."""
    return any(v >= CC_PRESS_MIN for v in values) and any(v < CC_PRESS_MIN for v in values)


def _with_latching(entry: dict[str, Any], latching: bool | None) -> dict[str, Any]:
    if latching is None or not accepts_latching(entry["action"]):
        return entry
    return {**entry, "latching": latching}


def build_transport_entry(
    action: str, kind: str, number: int, latching: bool | None = None
) -> dict[str, Any]:
    """A cc_map entry for a learned transport/OSD button. An MMC button records
    ``type: "mmc"`` with the command byte; otherwise the raw kind/number.
    `latching` is left out for a hold (rw/ff), where a latching button switches
    the scrub on and off without it."""
    return _with_latching({"type": kind, "number": number, "action": action}, latching)


def build_param_entry(number: int, target: str, *, kind: str = "cc") -> dict[str, Any]:
    return {"type": kind, "number": number, "action": "param", "target": target}


def build_jog_entry(number: int) -> dict[str, Any]:
    return {"type": "cc", "number": number, "action": "transport.jog", "mode": "rel"}


def build_jump_entry(
    kind: str, number: int, scene: int, latching: bool | None = None
) -> dict[str, Any]:
    entry = {"type": kind, "number": number, "action": "jump", "scene": scene}
    return _with_latching(entry, latching)


def build_feedback_block(
    *, port: str | None = None, overrides: dict[str, int] | None = None
) -> dict[str, Any]:
    """Assemble a profile `feedback` block (Live DJ/VJ Phase 4): the LED
    velocity->color convention (Launchpad-X defaults via :class:`FeedbackMap`,
    with any `overrides` applied) plus an optional MIDI-OUT `port` name. What
    :meth:`c64cast.control.midi_control.FeedbackMap.from_dict` reads back at runtime."""
    block: dict[str, Any] = dict(FeedbackMap().to_dict())
    for k, v in (overrides or {}).items():
        if k in block and FeedbackMap.accepts(v, field=k):
            block[k] = v
    if port:
        block["port"] = port
    return block


def dedupe_mappings(mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Last-wins dedupe by ``(type, number)`` — mirrors the runtime cc_map
    layering (:func:`c64cast.control.midi_control._parse_cc_map`), so what the wizard
    previews is what the listener will resolve."""
    out: dict[tuple[Any, Any], dict[str, Any]] = {}
    for m in mappings:
        out[(m.get("type"), m.get("number"))] = m
    return list(out.values())


def describe_mapping(m: dict[str, Any]) -> str:
    """One-line human summary of a cc_map entry for the review table."""
    head = f"{m.get('type')} {m.get('number')} → {m.get('action')}"
    for extra in ("target", "scene", "mode", "slot"):
        if extra in m and m[extra] is not None:
            head += f" {extra}={m[extra]}"
    if "latching" in m:
        head += " (latching)" if m["latching"] else " (momentary)"
    return head


def _drain(port: Any) -> None:
    """Discard any messages already queued (so a learn step starts clean)."""
    for _ in port.iter_pending():
        pass


def _read_burst(
    port: Any, *, settle_s: float = 0.6, timeout_s: float = 15.0, max_burst_s: float = 5.0
) -> list[tuple[str, int, int, bool]]:
    """Block until the first mappable message arrives (or `timeout_s` elapses),
    then keep collecting for `settle_s` after the last message so a knob sweep /
    a pad's note-on+off both land in one burst, for at most `max_burst_s` after
    the first. Returns the classified events."""
    events: list[tuple[str, int, int, bool]] = []
    deadline = time.monotonic() + timeout_s
    last_msg = 0.0
    burst_end = math.inf
    while True:
        got = False
        for msg in port.iter_pending():
            c = classify_message(msg)
            if c is not None:
                events.append(c)
                got = True
        now = time.monotonic()
        if got:
            burst_end = min(burst_end, now + max_burst_s)
            last_msg = now
        if events and ((now - last_msg) >= settle_s or now >= burst_end):
            break
        if not events and now >= deadline:
            break
        time.sleep(0.005)
    return events


def _wait_until_let_go(q: Any) -> None:
    # Defaults to no, so an Enter left over from the previous prompt asks again
    # instead of answering while the button is still down.
    question = "    Let go of the button. Is your finger off it?"
    while not _ask_or_cancel(q.confirm(question, default=False)):
        pass


def _read_press(q: Any, port: Any) -> list[tuple[str, int, int, bool]]:
    """One press of a control, through the user letting go of it. A CC burst
    with no release in it is either a latching button or a momentary one still
    held down, and only the user can say when that ended."""
    _drain(port)
    events = _read_burst(port)
    ctrl = dominant_control(events)
    if ctrl is None or ctrl[0] != "cc" or sends_a_release(values_for(events, *ctrl)):
        return events
    _wait_until_let_go(q)
    return events + _read_burst(port, timeout_s=_LATE_RELEASE_S)


def _learn_button(q: Any, port: Any) -> LearnedButton | None:
    events = _read_press(q, port)
    ctrl = dominant_control(events)
    if ctrl is None:
        return None
    kind, number = ctrl
    if kind != "cc":
        return LearnedButton(kind, number, None)
    values = values_for(events, kind, number)
    if max(values) < CC_PRESS_MIN:
        # A latching button switching off, or the release of a momentary one
        # that was already down before the prompt: the next press tells.
        print("  → press it once more…")
        values = values_for(_read_press(q, port), kind, number)
        if not values:
            return None
    return LearnedButton(kind, number, latching=not sends_a_release(values))


def _ensure_questionary():  # type: ignore[no-untyped-def]
    try:
        import questionary

        return questionary
    except ImportError:
        return None


def _ask_or_cancel(question: Any) -> Any:
    """questionary's ``ask()`` answers None on Ctrl-C, which reads as "no"."""
    answer = question.ask()
    if answer is None:
        raise KeyboardInterrupt
    return answer


def _pick_port(q: Any) -> str | None:
    names = mido.get_input_names()
    if not names:
        print(
            "No MIDI input ports found. Connect your controller (or open a "
            "virtual port) and try again."
        )
        return None
    if len(names) == 1:
        print(f"Using the only MIDI input port: {names[0]!r}")
        return str(names[0])
    return q.select("Which MIDI input port is your controller?", choices=list(names)).ask()


def _learn_transport(q: Any, port: Any) -> list[dict[str, Any]]:
    print(
        "\nTransport / OSD buttons. Answer y, then press the control; n skips "
        "it. A dedicated transport button that sends MMC is recognized "
        "automatically.\n"
        "(Tip: map Record/Stop to MIDI notes or momentary buttons — not MMC — if "
        "you want the loop-preset pad chords, which need a held button.)\n"
    )
    out: list[dict[str, Any]] = []
    for label, action in _TRANSPORT_BUTTONS:
        if not _ask_or_cancel(q.confirm(f"Learn '{label}'?", default=True)):
            continue
        print(f"  → press '{label}' now…")
        button = _learn_button(q, port)
        if button is None:
            print("    (nothing received — skipped)")
            continue
        entry = build_transport_entry(action, *button)
        out.append(entry)
        print(f"    learned {describe_mapping(entry)}")
    return out


def _learn_knobs(q: Any, port: Any) -> list[tuple[int, bool]]:
    """Learn CC knobs/faders one at a time. Returns (cc_number, is_encoder)
    pairs, deduped by CC number (last sweep wins the encoder verdict)."""
    print("\nKnobs / faders. Twist one fully when prompted; repeat for each.\n")
    learned: dict[int, bool] = {}
    while _ask_or_cancel(q.confirm("Learn a knob/fader?", default=not learned)):
        print("  → sweep the knob now…")
        _drain(port)
        events = _read_burst(port)
        ctrl = dominant_control(events)
        if ctrl is None or ctrl[0] != "cc":
            print("    (no CC received — skipped)")
            continue
        _kind, number = ctrl
        is_enc = detect_encoder(values_for(events, "cc", number))
        learned[number] = is_enc
        kind_label = "relative encoder" if is_enc else "absolute knob"
        print(f"    learned CC {number} ({kind_label})")
    return list(learned.items())


def _bind_knobs(q: Any, knobs: list[tuple[int, bool]]) -> list[dict[str, Any]]:
    if not knobs:
        return []
    targets = introspect.live_targets()
    label_to_target: dict[str, str] = {}
    choices_by_group: dict[str, list[str]] = {}
    for t in targets:
        rng = (
            f" [{t.lo:g}..{t.hi:g}]"
            if t.kind == "scalar" and t.lo is not None and t.hi is not None
            else f" {{{'/'.join(t.choices)}}}"
            if t.choices
            else ""
        )
        label = f"{t.target}{rng}"
        label_to_target[label] = t.target
        choices_by_group.setdefault(t.group, []).append(label)

    print("\nBind each learned knob to a live target.\n")
    out: list[dict[str, Any]] = []
    for number, is_enc in knobs:
        choices: list[str] = ["(skip)"]
        if is_enc:
            choices.append(_JOG_TARGET_LABEL)
        for group in ("Color pipeline", "Effect", "Generator", "Scope"):
            choices.extend(choices_by_group.get(group, []))
        pick = _ask_or_cancel(
            q.select(
                f"CC {number} ({'encoder' if is_enc else 'knob'}) →",
                choices=choices,
            )
        )
        if pick == "(skip)":
            continue
        if pick == _JOG_TARGET_LABEL:
            out.append(build_jog_entry(number))
        else:
            out.append(build_param_entry(number, label_to_target[pick]))
    return out


def _parse_index(raw: str) -> int | None:
    try:
        index = int(raw)
    except ValueError:
        return None
    return index if index >= 0 else None


def _learn_scene_jumps(q: Any, port: Any) -> list[dict[str, Any]]:
    if not _ask_or_cancel(q.confirm("Learn scene-jump pads?", default=False)):
        return []
    print(
        "\nScene-jump pads. Press a pad, then enter the scene index it should jump to (0-based).\n"
    )
    out: list[dict[str, Any]] = []
    while _ask_or_cancel(q.confirm("Learn a scene-jump pad?", default=True)):
        print("  → press the pad now…")
        button = _learn_button(q, port)
        if button is None:
            print("    (nothing received — skipped)")
            continue
        scene_raw = _ask_or_cancel(q.text("    jump to scene index (0-based)", default="0"))
        scene = _parse_index(scene_raw)
        if scene is None:
            print("    (not a scene index — skipped)")
            continue
        entry = build_jump_entry(button.kind, button.number, scene, button.latching)
        out.append(entry)
        print(f"    learned {describe_mapping(entry)}")
    return out


def _pick_output_port(q: Any) -> str | None:
    """Pick a MIDI OUTPUT port for LED feedback (distinct from the input port —
    many grids expose in/out under near-identical names). Returns the chosen full
    port name, or None to skip (feedback then auto-selects at runtime)."""
    try:
        names = mido.get_output_names()
    except Exception:
        names = []
    if not names:
        print("  (no MIDI output ports found — feedback will auto-select at run time)")
        return None
    choices = ["(auto — match the input device)"] + list(names)
    pick = _ask_or_cancel(q.select("Which MIDI OUTPUT port lights the pads?", choices=choices))
    if pick.startswith("(auto"):
        return None
    return str(pick)


def _learn_feedback(q: Any, existing: dict[str, Any] | None) -> dict[str, Any] | None:
    """Grid-controller LED-feedback pass (Phase 4). Offers to record the MIDI-OUT
    port + the per-controller velocity->color convention (accept the Launchpad-X
    defaults or hand-tune each state). Returns the `feedback` block to store, or
    None to leave feedback unset. `existing` (a re-run's current block) is the
    starting point so skipping keeps what's already there."""
    default_new = not existing
    if not _ask_or_cancel(
        q.confirm(
            "Set up grid-controller LED feedback (light pads for clips + effects)?",
            default=default_new,
        )
    ):
        return existing  # unchanged — preserve any prior block
    print(
        "\nLED feedback lights your controller's pads: loaded clips dim, the "
        "arming pad blinks, the live clip bright, lit effect layers on.\n"
    )
    port = _pick_output_port(q)
    overrides: dict[str, int] = {}
    if _ask_or_cancel(
        q.confirm(
            "Customize the pad colors? (velocity values — controller-specific)",
            default=False,
        )
    ):
        base = FeedbackMap().to_dict()
        prompts = {
            "loaded": "loaded clip (dim) velocity",
            "armed": "arming clip (blinks) velocity",
            "active": "live clip (bright) velocity",
            "fx_on": "enabled effect layer velocity",
            "channel": "LED MIDI channel (0-based)",
        }
        for key, label in prompts.items():
            raw = _ask_or_cancel(q.text(f"  {label}", default=str(base[key])))
            try:
                value = int(raw)
            except ValueError:
                print(f"    (not a number — keeping {base[key]})")
                continue
            if FeedbackMap.accepts(value, field=key):
                overrides[key] = value
            else:
                print(f"    (out of range — keeping {base[key]})")
    return build_feedback_block(port=port, overrides=overrides)


def _review(q: Any, mappings: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    while True:
        if not mappings:
            print("\nNo mappings learned.")
            return mappings
        print("\nLearned mappings:")
        for i, m in enumerate(mappings):
            print(f"  {i}: {describe_mapping(m)}")
        action = q.select("Review", choices=["Save these", "Remove one", "Discard all"]).ask()
        if action is None or action == "Discard all":
            return None
        if action == "Save these":
            return mappings
        idx = q.text("Remove which index?", default="0").ask()
        if idx is None:
            continue
        index = _parse_index(idx)
        if index is None or index >= len(mappings):
            print("  (bad index)")
            continue
        mappings.pop(index)


def run_setup() -> int:
    """Drive the MIDI-learn wizard. Returns an exit code: 0 on a saved profile,
    2 on cancel / nothing learned / a missing extra."""
    if not MIDI_AVAILABLE:
        print("--midi-setup needs the 'midi' extra:\n  uv tool install --force 'c64cast[all]'")
        return 2
    q = _ensure_questionary()
    if q is None:
        print("--midi-setup needs the 'wizard' extra:\n  uv tool install --force 'c64cast[all]'")
        return 2

    print(
        "c64cast MIDI controller setup.\n"
        "Learn your controller's transport buttons, knobs, and pads, then save a "
        "reusable profile. Press Enter to accept a [default]; Ctrl-C to cancel.\n"
    )

    port_name = _pick_port(q)
    if not port_name:
        return 2

    try:
        port = mido.open_input(port_name)
    except OSError as e:
        print(f"Could not open MIDI port {port_name!r}: {e}")
        return 2

    store = make_controller_profile_store(port_name)
    try:
        mappings: list[dict[str, Any]] = []
        mappings += _learn_transport(q, port)
        knobs = _learn_knobs(q, port)
        mappings += _bind_knobs(q, knobs)
        mappings += _learn_scene_jumps(q, port)
    except KeyboardInterrupt:
        print("\nCanceled.")
        return 2
    finally:
        port.close()

    mappings = dedupe_mappings(mappings)
    reviewed = _review(q, mappings)
    if not reviewed:
        print("Nothing saved.")
        return 2

    # After the input mappings, since the OUT port picker doesn't need the
    # learn port open. Preserves any existing block on skip (re-run friendly).
    try:
        feedback = _learn_feedback(q, store.feedback())
    except KeyboardInterrupt:
        feedback = store.feedback() or None

    store.save(port_name, reviewed, feedback=feedback or None)
    print(f"\nSaved {len(reviewed)} mapping(s) to {store.path}")
    if feedback:
        print(f"LED feedback: {feedback}")
    print(
        "Use it by enabling MIDI control in your config:\n"
        "  [midi_control]\n"
        "  enabled = true\n"
        '  controller_profile = "auto"   # the default — matches this port by name\n'
    )
    return 0
