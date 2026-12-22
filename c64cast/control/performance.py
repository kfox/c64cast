"""Clip-launch grid — the "video sampler" core of the Live DJ/VJ arc.

:class:`PerformanceSession` turns a bank of ``[[performance.clips]]`` slots into
pad-fired scenes, quantized to the process-wide
:class:`~c64cast.control.tempo.TempoClock` beat grid. One per
:class:`~c64cast.app.playlist.Playlist`.

**All scene mutation happens on the playlist thread**: the MIDI reader thread
only ever :meth:`enqueue`\\s a :class:`ClipEvent`, and the playlist thread drains
it in :meth:`service`, called at the top of ``Playlist._advance`` once per
frame. A pad press arms a slot and builds its scene on a background thread, so
the setup cost hides under the count-in; the swap lands on the next ``quantize``
boundary. ``trigger`` plays through or loops, ``gate`` plays while the pad is
held, ``toggle`` latches.

There is **no on-screen feedback** here — the C64 output is audience-facing, so
armed/active state goes to controller LEDs and the web console, never
``post_osd``.

Kept import-light (stdlib only; ``Playlist``/``Scene`` under ``TYPE_CHECKING``,
``build_performance_scene`` injected by cli.py) so playlist.py can pull it in
without a cycle — the same rule transport.py follows.

See docs/architecture/control.md#performancepy--clip-launch-grid-live-djvj-phase-2.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .transport import JsonSlotStore

if TYPE_CHECKING:
    from c64cast.app.playlist import Playlist
    from c64cast.scenes.scenes import Scene

log = logging.getLogger(__name__)

#: Nothing drains the deferred calls while the playlist is paused, and a control
#: surface keeps sending meanwhile; past this many the oldest are dropped, since
#: a later move to the same knob supersedes an earlier one.
MAX_DEFERRED_CALLS = 64

#: Pad and look events held for the playlist thread, which drains none while it
#: is paused; past this many the oldest are dropped, so what survives is the
#: newest stretch of presses and releases, in order.
MAX_QUEUED_EVENTS = 64

#: Clip builds left running at once. A superseded build cannot be stopped (it may
#: be inside a URL resolve), so presses faster than builds finish would otherwise
#: add a thread each; past this many, the newest arm waits for one to end.
MAX_CLIP_BUILDS = 4


@dataclass(frozen=True)
class ClipEvent:
    """One pad press/release for a clip slot, queued by the MIDI reader thread
    (:mod:`midi_control`'s ``clip_launch`` action) and drained on the playlist
    thread by :meth:`PerformanceSession.service`. ``pressed`` is False for a
    note release — the signal a ``gate`` clip returns on; ``trigger`` and
    ``toggle`` act on the press alone. ``no_release`` marks a press from a
    control that never sends one (MMC, program change, a latching cc button): on
    a ``gate`` clip that is playing or queued, it stands in for the release."""

    slot: int
    pressed: bool = True
    no_release: bool = False


@dataclass(frozen=True)
class LookEvent:
    """A "look" snapshot/recall pad press (Live DJ/VJ Phase 6), queued by a
    control thread (:mod:`midi_control`'s ``look_save``/``look_recall`` actions,
    or the web console) and drained on the playlist thread by
    :meth:`PerformanceSession.service`. A *look* is the current active clip plus
    the on-screen scene's effect-chain state (per-layer bypass + params +
    choices); ``save`` captures it to slot ``slot``, else recalls it."""

    slot: int
    save: bool = False


def _snapshot_effects(scene: Any) -> list[dict[str, Any]]:
    """Capture the effect-chain state of ``scene`` — one dict per layer with its
    name, bypass (``enabled``), ``mod_source``, LIVE_PARAMS values, and any
    LIVE_CHOICES selection. Pure reads (GIL-atomic attribute/param reads), so
    it's safe on the playlist thread. Empty list when the scene has no chain."""
    effects = getattr(scene, "effects", None) or []
    out: list[dict[str, Any]] = []
    for eff in effects:
        cls = type(eff)
        params = {
            k: float(getattr(eff, k))
            for k in getattr(cls, "LIVE_PARAMS", {})
            if isinstance(getattr(eff, k, None), (int, float))
        }
        choices: dict[str, Any] = {}
        get_choice = getattr(eff, "get_live_choice", None)
        if get_choice is not None:
            for k in getattr(cls, "LIVE_CHOICES", {}):
                v = get_choice(k)
                if v is not None:
                    choices[k] = v
        out.append(
            {
                "name": getattr(eff, "name", "?"),
                "enabled": bool(getattr(eff, "enabled", True)),
                "mod_source": getattr(eff, "mod_source", "audio"),
                "params": params,
                "choices": choices,
            }
        )
    return out


def _apply_effects_state(scene: Any, states: list[dict[str, Any]]) -> None:
    """Re-apply a captured effect-chain state (from :func:`_snapshot_effects`) to
    ``scene``'s chain, matching by layer index (extra states past the chain
    length are ignored). Only touches per-layer live knobs — ``enabled``,
    ``mod_source``, declared LIVE_PARAMS (clamped to range) and LIVE_CHOICES — so
    it never rebuilds the chain; a look recalled onto a scene with a different
    chain simply skips the layers/params it doesn't have. All GIL-atomic writes
    the render loop reads next frame; runs on the playlist thread."""
    effects = getattr(scene, "effects", None) or []
    for idx, st in enumerate(states):
        if idx >= len(effects) or not isinstance(st, dict):
            continue
        eff = effects[idx]
        if "enabled" in st:
            eff.enabled = bool(st["enabled"])
        ms = st.get("mod_source")
        if isinstance(ms, str):
            eff.mod_source = ms
        live_params: dict[str, tuple[float, float]] = getattr(type(eff), "LIVE_PARAMS", {}) or {}
        for k, v in (st.get("params") or {}).items():
            if k in live_params and isinstance(v, (int, float)) and not isinstance(v, bool):
                lo, hi = live_params[k]
                setattr(eff, k, max(lo, min(hi, float(v))))
        set_choice = getattr(eff, "set_live_choice", None)
        if set_choice is not None:
            for k, v in (st.get("choices") or {}).items():
                try:
                    set_choice(None, k, v)
                except Exception:  # noqa: BLE001 — a bad stored choice must not abort recall
                    log.debug("performance: look choice %r=%r rejected", k, v, exc_info=True)


def _taken[T](pending: deque[T]) -> list[T]:
    """What ``pending`` held when this frame started, removed from it. Taken
    before any of it runs, so a surface still sending cannot hold the frame."""
    return [pending.popleft() for _ in range(len(pending))]


def _slugify_name(name: str) -> str:
    """Filesystem-safe slug for a system name (the look-preset filename)."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")
    return slug or "c64cast"


class LookStore(JsonSlotStore):
    """Persist performance "looks" to a JSON file, one map per system.

    A look is ``{"clip": <slot|null>, "effects": [<layer state>, ...]}`` keyed
    by a 1-based pad slot. The tolerant-load / atomic-write contract is the
    shared :class:`~c64cast.control.transport.JsonSlotStore` one."""

    def get(self, slot: int) -> dict[str, Any] | None:
        return self.load().get(str(int(slot)))


def default_look_store(name: str) -> LookStore:
    """The :class:`LookStore` for a system, under ``paths.presets_dir()`` (one
    ``looks-<slug>.json`` per system name, alongside the WLED presets). Resolved
    at call time so it honors ``$C64CAST_DATA_DIR`` like every other data file."""
    from c64cast.app import paths

    from .transport import warn_if_legacy_presets_orphaned

    warn_if_legacy_presets_orphaned()
    return LookStore(paths.presets_dir() / f"looks-{_slugify_name(name)}.json")


# A "program" to return to when an overlaid clip ends: a declared playlist scene
# (by index) or a prior clip (by its built Scene). Either way the Scene object is
# reused, so restoring is a re-setup on the playlist thread, never a build. One
# level only: a restored clip returns to the playlist base.
@dataclass
class _Return:
    kind: str  # "playlist" | "clip"
    index: int = 0  # for "playlist"
    clip: dict[str, Any] | None = None  # for "clip"
    scene: Scene | None = None  # for "clip"


@dataclass
class _Armed:
    """A slot armed and building on a background thread, awaiting its quantize
    boundary. ``scene`` is set by the build thread once construction finishes;
    ``built`` gates the read on the playlist thread (a simple ref hand-off, so an
    Event is all the synchronization needed)."""

    slot: int
    clip: dict[str, Any]
    launch: str
    quantize: str
    loop: bool
    arm_beat: float
    arm_bar: float
    built: threading.Event = field(default_factory=threading.Event)
    scene: Scene | None = None
    error: bool = False
    building: bool = False


@dataclass
class _Active:
    """The clip currently on screen (performance owns ``pl.current``)."""

    slot: int
    clip: dict[str, Any]
    scene: Scene
    launch: str
    loop: bool

    @property
    def momentary(self) -> bool:
        return self.launch == "gate"


class PerformanceSession:
    """Owns the clip-launch grid for one playlist. See the module docstring.

    Construct with the ``[[performance.clips]]`` list (raw dicts, already
    validated by :func:`config._validate_clips`). :meth:`enqueue` is called from
    the MIDI reader thread; :meth:`service` from the playlist thread only. Both
    are cheap in-memory work — the only network/DMA touch is inside the
    playlist-thread ``safe_setup``/``safe_teardown`` a swap triggers."""

    def __init__(
        self, clips: list[dict[str, Any]] | None = None, look_store: LookStore | None = None
    ) -> None:
        self._queue: deque[ClipEvent] = deque(maxlen=MAX_QUEUED_EVENTS)
        # A separate queue so a save/recall doesn't interleave with the
        # clip-event stream; both drain on the playlist thread in `service`.
        self._look_queue: deque[LookEvent] = deque(maxlen=MAX_QUEUED_EVENTS)
        self._look_store = look_store
        # Effect state a pending look recall will apply once its clip activates
        # (set by a recall that also launches a clip; consumed in `_activate`).
        self._pending_look_effects: list[dict[str, Any]] | None = None
        self._deferred: deque[Callable[[Playlist], None]] = deque(maxlen=MAX_DEFERRED_CALLS)
        # slot -> clip dict, in declaration order.
        self._clips: dict[int, dict[str, Any]] = {}
        for clip in clips or []:
            slot = clip.get("slot")
            if isinstance(slot, int) and not isinstance(slot, bool):
                self._clips[slot] = dict(clip)
        self._armed: _Armed | None = None
        self._active: _Active | None = None
        self._return: _Return | None = None
        # Playlist index performance first took over from — the ultimate fallback
        # a restored-clip chain collapses back to.
        self._base_index: int = 0
        self._builds: list[threading.Thread] = []

    @property
    def has_clips(self) -> bool:
        return bool(self._clips)

    @property
    def active_slot(self) -> int | None:
        return self._active.slot if self._active is not None else None

    @property
    def armed_slot(self) -> int | None:
        return self._armed.slot if self._armed is not None else None

    @property
    def armed_detail(self) -> tuple[int, str, float, float] | None:
        """``(slot, quantize, arm_beat, arm_bar)`` for the pending arm, or None —
        the web console (Phase 5) reads it to render a count-in (beats remaining
        to the quantize boundary, computed against ``pl.tempo``). A GIL-atomic
        snapshot of the immutable fields of the ``_Armed`` record; ``None`` once
        the swap lands or the arm is canceled."""
        armed = self._armed
        if armed is None:
            return None
        return (armed.slot, armed.quantize, armed.arm_beat, armed.arm_bar)

    def clips_info(self) -> list[dict[str, Any]]:
        """The configured grid as a list of ``{slot, name, type, pad, pad_type,
        launch, quantize, loop}`` dicts in declaration order — the data the web
        console (Phase 5) and any other feedback surface renders the pad grid
        from. Read-only view of the validated clip specs; ``name`` falls back to
        ``"clip <slot>"`` when the spec declares none."""
        out: list[dict[str, Any]] = []
        for slot, clip in self._clips.items():
            out.append(
                {
                    "slot": slot,
                    "name": str(clip.get("name") or f"clip {slot}"),
                    "type": clip.get("type"),
                    "pad": clip.get("pad"),
                    "pad_type": clip.get("pad_type", "note"),
                    "launch": clip.get("launch", "trigger"),
                    "quantize": clip.get("quantize", "bar"),
                    "loop": bool(clip.get("loop", True)),
                }
            )
        return out

    def clip_pad_mappings(self) -> list[tuple[str, int, int]]:
        """``(pad_type, pad_number, slot)`` for every clip that declares a
        ``pad`` — the auto-mappings :mod:`midi_control` folds into its cc_map so a
        clip fires from its own note/PC with no separate mapping entry."""
        out: list[tuple[str, int, int]] = []
        for slot, clip in self._clips.items():
            pad = clip.get("pad")
            if isinstance(pad, int) and not isinstance(pad, bool):
                out.append((clip.get("pad_type", "note"), pad, slot))
        return out

    @property
    def has_looks(self) -> bool:
        """Whether a look store is wired (looks can be saved/recalled)."""
        return self._look_store is not None

    def saved_look_slots(self) -> list[int]:
        """Sorted slot ids that currently hold a saved look (for LED/web
        feedback). Reads the store from disk; empty when no store is wired."""
        if self._look_store is None:
            return []
        return sorted(int(k) for k in self._look_store.load())

    def enqueue(self, event: ClipEvent) -> None:
        self._queue.append(event)

    def enqueue_look(self, slot: int, *, save: bool) -> None:
        """Queue a look save (``save=True``) or recall for pad ``slot`` — drained
        on the playlist thread in :meth:`service`, so a control thread never
        reads/writes a scene or the store directly. A no-op stream when no look
        store is wired (the events drain to nothing)."""
        self._look_queue.append(LookEvent(slot=slot, save=save))

    def defer(self, call: Callable[[Playlist], None]) -> None:
        """Run ``call(pl)`` on the playlist thread at the top of its next frame —
        for a control-thread action that writes to the machine or touches the
        dirty cache, which the render loop owns."""
        self._deferred.append(call)

    def advance_clip(self) -> int | None:
        """Enqueue a launch of the clip slot *after* the currently active/armed
        one, cycling back to the first — the "next clip in a row" gesture the
        vision controller fires (Live DJ/VJ Phase 6). Returns the slot enqueued
        (or None when the grid is empty). Slots are taken in declaration order;
        with nothing playing yet it fires the first slot. Enqueue-only (a
        :class:`ClipEvent` drained on the playlist thread), so it's safe to call
        from any control thread, exactly like :meth:`enqueue`."""
        slots = list(self._clips.keys())
        if not slots:
            return None
        current = self.active_slot if self.active_slot is not None else self.armed_slot
        if current is None or current not in slots:
            nxt = slots[0]
        else:
            nxt = slots[(slots.index(current) + 1) % len(slots)]
        self._queue.append(ClipEvent(slot=nxt, pressed=True))
        return nxt

    def service(self, pl: Playlist) -> bool:
        """Drain queued pad events, progress any armed build, swap on the grid
        boundary, and manage the active clip's loop/end. Returns True iff
        performance currently owns ``pl.current`` (an active clip) — the caller
        (``Playlist._advance``) then skips the normal playlist advance for this
        frame. Never raises: a bug here must not abort the playlist loop."""
        try:
            self._reconcile(pl)
            self._run_deferred(pl)
            self._drain(pl)
            self._drain_looks(pl)
            self._start_build(pl)
            self._progress_armed(pl)
            self._progress_active(pl)
        except Exception:
            log.exception("performance: service failed")
        return self._active is not None

    def _reconcile(self, pl: Playlist) -> None:
        """Relinquish ownership if the active clip's scene was torn down or
        replaced out from under us — pause (`_handle_pause`), reload
        (`_apply_reload`), and the broadcast interrupt all tear down
        `pl.current` without going through the engine. Dropping `_active` (the
        scene is already gone) hands control back to the normal `_advance`, which
        re-enters the playlist; a pending arm is abandoned too (its captured
        return index is now stale)."""
        if self._active is not None and pl.current is not self._active.scene:
            self._active = None
            self._return = None
            self._armed = None
            self._pending_look_effects = None

    def _run_deferred(self, pl: Playlist) -> None:
        for call in _taken(self._deferred):
            # A live-tune choice or a WLED palette install can raise mid-DMA on
            # a dropped link; the calls taken after it, and this frame's pad
            # events, still have to run.
            try:
                call(pl)
            except Exception:
                log.exception("performance: deferred call failed")

    def _drain(self, pl: Playlist) -> None:
        for event in _taken(self._queue):
            self._handle_event(pl, event)

    def _handle_event(self, pl: Playlist, event: ClipEvent) -> None:
        if event.pressed:
            clip = self._clips.get(event.slot)
            if clip is None:
                log.debug("performance: no clip in slot %d", event.slot)
                return
            launch = clip.get("launch", "trigger")
            # A toggle press onto the already-latched slot turns it off.
            if (
                launch == "toggle"
                and self._active is not None
                and self._active.slot == event.slot
                and self._active.launch == "toggle"
            ):
                if self._armed is not None and self._armed.slot == event.slot:
                    self._cancel_arm()
                self._end_active(pl)
                return
            if event.no_release and self._let_go_of_gate(pl, event.slot):
                return
            self._arm(pl, event.slot, clip)
        # trigger/toggle ignore releases.
        elif not self._let_go_of_gate(pl, event.slot):
            self._forget_return_to_gate(event.slot)

    def _let_go_of_gate(self, pl: Playlist, slot: int) -> bool:
        """End slot's gate clip if it is playing, and cancel its launch if one is
        still queued. Returns whether there was either."""
        armed, active = self._armed, self._active
        queued = armed is not None and armed.slot == slot and armed.launch == "gate"
        playing = active is not None and active.slot == slot and active.momentary
        if queued:
            self._cancel_arm()
            self._forget_return_to_gate(slot)
        if playing:
            self._end_active(pl)
        return queued or playing

    def _forget_return_to_gate(self, slot: int) -> None:
        """Nothing holds slot's gate clip now, so it must not come back when the
        clip playing over it ends."""
        ret = self._return
        if (
            ret is not None
            and ret.kind == "clip"
            and ret.clip is not None
            and ret.clip.get("slot") == slot
            and ret.clip.get("launch") == "gate"
        ):
            self._return = _Return(kind="playlist", index=self._base_index)

    def _drain_looks(self, pl: Playlist) -> None:
        for event in _taken(self._look_queue):
            self._handle_look(pl, event)

    def _handle_look(self, pl: Playlist, event: LookEvent) -> None:
        if self._look_store is None:
            return
        if event.save:
            self._snapshot_look(pl, event.slot)
        else:
            self._recall_look(pl, event.slot)

    def _snapshot_look(self, pl: Playlist, slot: int) -> None:
        """Capture the active clip + the on-screen scene's effect chain to a look
        slot. Runs on the playlist thread, so the scene reads are consistent."""
        store = self._look_store
        assert store is not None
        if not store.SLOT_MIN <= slot <= store.SLOT_MAX:
            log.warning(
                "performance: look %d is outside slots %d-%d, not saved",
                slot,
                store.SLOT_MIN,
                store.SLOT_MAX,
            )
            return
        look = {
            "clip": self.active_slot,
            "effects": _snapshot_effects(pl.current),
        }
        store.save(slot, look)
        log.info(
            "performance: saved look %d (clip %s, %d fx layer(s))",
            slot,
            look["clip"],
            len(look["effects"]),
        )

    def _recall_look(self, pl: Playlist, slot: int) -> None:
        """Recall a saved look: (re)launch its captured clip if it's still a valid
        slot — applying the captured effect state once the clip activates — else
        apply the effect state to the current scene straight away."""
        assert self._look_store is not None
        look = self._look_store.get(slot)
        if not look:
            log.debug("performance: recall of empty look slot %d", slot)
            return
        effects_state = look.get("effects") or []
        clip_slot = look.get("clip")
        if (
            isinstance(clip_slot, int)
            and not isinstance(clip_slot, bool)
            and clip_slot in self._clips
        ):
            # Arm the captured clip; stash the effect state to apply after the
            # swap lands (set AFTER _arm, which clears any prior pending look).
            self._arm(pl, clip_slot, self._clips[clip_slot])
            self._pending_look_effects = list(effects_state)
            log.info("performance: recalled look %d → clip %d", slot, clip_slot)
        else:
            _apply_effects_state(pl.current, effects_state)
            log.info("performance: recalled look %d → effects on current scene", slot)

    def _arm(self, pl: Playlist, slot: int, clip: dict[str, Any]) -> None:
        """Arm a slot and capture the quantize anchor; :meth:`_start_build` kicks
        off its build once this frame's events are drained. Supersedes any
        pending arm (last press wins, like a performer re-choosing before the
        boundary)."""
        if pl.build_performance_scene is None:
            log.warning("performance: clip slot %d armed but no build factory wired", slot)
            return
        self._cancel_arm()
        armed = _Armed(
            slot=slot,
            clip=clip,
            launch=clip.get("launch", "trigger"),
            quantize=clip.get("quantize", "bar"),
            loop=bool(clip.get("loop", True)),
            arm_beat=pl.tempo.beat_phase,
            arm_bar=pl.tempo.bar_phase,
        )
        self._armed = armed

    def _start_build(self, pl: Playlist) -> None:
        armed = self._armed
        if armed is None or armed.building:
            return
        factory = pl.build_performance_scene
        assert factory is not None, "_arm refuses a slot when no factory is wired"
        self._builds = [t for t in self._builds if t.is_alive()]
        if len(self._builds) >= MAX_CLIP_BUILDS:
            return
        clip, slot = armed.clip, armed.slot

        def _build() -> None:
            try:
                scene = factory(clip)
            except Exception:
                log.exception("performance: clip slot %d build failed", slot)
                armed.error = True
            else:
                armed.scene = scene
            finally:
                armed.built.set()

        thread = threading.Thread(target=_build, name=f"clip-build-{slot}", daemon=True)
        armed.building = True
        self._builds.append(thread)
        thread.start()

    def _cancel_arm(self) -> None:
        """Drop the pending arm. A scene already built but never swapped in is
        dropped without a teardown: a scene's constructor opens nothing (its
        source, decoder and audio come up in ``setup``), and a teardown reaches
        what the scene on screen is using — the machine, the bank-swap IRQ at
        ``$0314`` and the audio streamer the two share."""
        self._armed = None
        # Any look-recall effect state was tied to this arm; drop it so an
        # unrelated later launch can't inherit it.
        self._pending_look_effects = None

    def _progress_armed(self, pl: Playlist) -> None:
        armed = self._armed
        if armed is None or not armed.built.is_set():
            return
        if armed.error:
            self._armed = None
            self._pending_look_effects = None
            return
        if not self._boundary_reached(pl, armed):
            return
        self._armed = None
        self._activate(pl, armed)

    def _boundary_reached(self, pl: Playlist, armed: _Armed) -> bool:
        """Has the armed clip's quantize boundary arrived? ``off`` (or a stopped
        clock, so a pad still fires) launches at once; ``beat``/``bar`` wait for
        the accumulator to cross into the next whole beat/bar past the arm."""
        if armed.quantize == "off" or not pl.tempo.running:
            return True
        beat, bar = pl.tempo.beat_phase, pl.tempo.bar_phase
        if beat < armed.arm_beat or bar < armed.arm_bar:
            # A MIDI Start or Song Position Pointer moved the grid back; the
            # boundary to wait for is the next one on the grid as it is now.
            armed.arm_beat, armed.arm_bar = beat, bar
            return False
        if armed.quantize == "beat":
            return math.floor(beat) > math.floor(armed.arm_beat)
        return math.floor(bar) > math.floor(armed.arm_bar)

    def _activate(self, pl: Playlist, armed: _Armed) -> None:
        """Swap the armed clip in as the current program, remembering what it
        interrupted so gate/toggle/one-shot can return there."""
        assert armed.scene is not None
        if self._active is None:
            self._base_index = pl.index
            self._return = _Return(kind="playlist", index=pl.index)
        elif self._active.slot != armed.slot:
            # A relaunched clip still returns to what its first launch
            # interrupted: returning to itself would take a second release to end.
            self._return = _Return(kind="clip", clip=self._active.clip, scene=self._active.scene)
        if not pl.perf_swap_scene(armed.scene):
            # Swap aborted (stop fired / audio claim lost) — drop ownership.
            self._active = None
            self._return = None
            return
        self._active = _Active(
            slot=armed.slot,
            clip=armed.clip,
            scene=armed.scene,
            launch=armed.launch,
            loop=armed.loop,
        )
        # A look recall that launched this clip stashed its effect state; apply it
        # now the scene is set up (its chain exists), then clear.
        if self._pending_look_effects is not None:
            _apply_effects_state(armed.scene, self._pending_look_effects)
            self._pending_look_effects = None
        log.info(
            "performance: launched clip slot %d (%s, %s)",
            armed.slot,
            armed.launch,
            "loop" if armed.loop else "one-shot",
        )

    def _progress_active(self, pl: Playlist) -> None:
        active = self._active
        if active is None:
            return
        # Only react once the scene actually reports done. Loop = re-setup the
        # same Scene object (works for every type: video re-opens the file,
        # waveform restarts the SID); one-shot = restore the interrupted program.
        if not active.scene.is_done:
            return
        # Setting it up again would fail again, on every frame.
        if (
            active.loop
            and not pl.setup_failed(active.scene)
            and (not pl.perf_swap_scene(active.scene) or not active.scene.is_done)
        ):
            return
        self._end_active(pl)

    def _end_active(self, pl: Playlist) -> None:
        """Tear down the active clip and restore the program it interrupted."""
        active = self._active
        ret = self._return
        self._active = None
        self._return = None
        if active is None:
            return
        if (
            ret is not None
            and ret.kind == "clip"
            and ret.clip is not None
            and ret.scene is not None
        ):
            self._restore_clip(pl, ret.clip, ret.scene)
            return
        index = ret.index if ret is not None else self._base_index
        self._restore_playlist(pl, index)

    def _restore_playlist(self, pl: Playlist, index: int) -> None:
        """Return to a declared playlist scene (its Scene object is reused, so
        this is a cheap re-setup, not a rebuild). Dropping ``_active`` first hands
        ownership back to the normal ``_advance`` state machine."""
        if not pl.scenes:
            return
        index = index % len(pl.scenes)
        pl.index = index
        pl.transitioning = False
        pl.perf_swap_scene(pl.scenes[index])

    def _restore_clip(self, pl: Playlist, clip: dict[str, Any], scene: Scene) -> None:
        """Return to a prior clip by setting its Scene up again, the way a loop
        restarts. Its own return target collapses to the playlist base, bounding
        the chain to one level."""
        if not pl.perf_swap_scene(scene):
            return
        self._active = _Active(
            slot=clip.get("slot", 0),
            clip=clip,
            scene=scene,
            launch=clip.get("launch", "trigger"),
            loop=bool(clip.get("loop", True)),
        )
        self._return = _Return(kind="playlist", index=self._base_index)
