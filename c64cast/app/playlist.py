"""Playlist state machine. Walks scenes, inserts an interstitial scene
between them, paces the main render loop to the target frame rate, prints
periodic health heartbeats, and tolerates per-scene crashes by advancing
the playlist.

The interstitial is built via an injected ``interstitial_factory(name) ->
Scene`` so callers can swap in custom designs (e.g. the colorful
InterstitialScene) or stub it out for tests."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from c64cast.control.transport import LiveTuneTracker, TransportSession
from c64cast.hw import hardware_palette
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.hw.irq_unhook import release_leaked_raster_irq
from c64cast.scenes.scenes import Scene

from .playlist_support import (
    EnsembleCoordinator,
    MachineRestartWatch,
    PlaylistMenu,
    SceneFades,
)
from .profiler import FrameProfiler, NullProfiler

if TYPE_CHECKING:
    from c64cast.scenes.modulation import MusicModulation

    from .config import SceneCfg
    from .ensemble import Ensemble

InterstitialFactory = Callable[[str], Scene]
FollowerSceneFactory = Callable[["SceneCfg"], Scene]

# A deadline snap-forward dropping at least this many seconds of frames is a
# "large" disturbance (seek catch-up, stream rebuffer) the audio streamer is
# told about, so its adaptive NMI-rate loop re-arms its warm-up gate instead of
# chasing the abnormal bus load. Routine 1-3 frame drops stay below it.
_AUDIO_DISTURBANCE_DROP_S = 0.5

# How often a render-path link outage that is still going repeats its WARNING.
LINK_OUTAGE_REPORT_S = 10.0

# How often a scene setup the link failed asks the link whether it answers.
SETUP_RETRY_S = 0.5
# Setups in a row that may lose writes while the link still answers before the
# scene is kept as the last one left it; an outage waits without a bound.
SETUP_LOSSY_TRIES = 3

# How many files of a one-scene show to try before giving up on starting it.
SINGLE_SCENE_START_TRIES = 8

# How soon a held pause sees a resume, a skip or a stop.
PAUSE_POLL_S = 0.05


class RenderLinkOutage:
    """Log for a render-path link outage: a WARNING when frames start failing
    on a `LinkError`, another every `LINK_OUTAGE_REPORT_S` while they still
    fail, and an INFO line once a frame raises nothing and the backend has
    landed a write since the last failure.

    Recovery is judged against the write count at the last failure rather
    than a single frame's own writes, because a frame can send nothing (a
    video tick between source frames, a static scene whose regions all hit
    the dirty cache), and the write that proves the link may land outside a
    frame altogether: the next scene's `setup()` runs in `_advance`.

    Skipping is silent otherwise, so a link that never comes back (a
    rejected password, say) keeps saying so instead of going quiet after
    one line.

    The clock and the skipped-frame count run from the start of the failing
    work, not from its raise: the first write to a machine that has gone
    away blocks for the whole connect timeout before it raises, and that is
    the longest frozen stretch of a short outage."""

    def __init__(self, log: logging.Logger, clock: Callable[[], float] = time.monotonic) -> None:
        self._log = log
        self._clock = clock
        self._since: float | None = None
        self._last_report = 0.0
        self._writes_at_failure = 0
        self.skipped = 0

    @property
    def active(self) -> bool:
        return self._since is not None

    def now(self) -> float:
        """This log's clock, for a caller timing the work it reports."""
        return self._clock()

    def failed(
        self,
        where: str,
        error: LinkError,
        writes: int,
        *,
        started: float | None = None,
        frame_time: float = 0.0,
    ) -> None:
        """Count the frames the failed work cost. `writes` is the backend's
        successful-write count once it is over; `started` is when it began on
        `now()`'s clock (default: now), and the work is charged one frame per
        `frame_time` it held, at least one. An outage it opens is timed from
        `started`."""
        now = self._clock()
        started = now if started is None else min(started, now)
        self._writes_at_failure = writes
        self.skipped += max(1, round((now - started) / frame_time)) if frame_time > 0 else 1
        if self._since is None:
            self._since = self._last_report = started
            self._log.warning(
                "%s: the link to the machine failed (%s); skipping frames until it answers",
                where,
                error,
            )
        elif now - self._last_report >= LINK_OUTAGE_REPORT_S:
            self._last_report = now
            self._log.warning(
                "link still down after %.0f s, %d frame(s) skipped (%s)",
                now - self._since,
                self.skipped,
                error,
            )

    def frame_ok(self, writes: int) -> None:
        """A frame raised nothing; the outage ends if the backend's
        successful-write count has moved since the last failure."""
        if self._since is None or writes <= self._writes_at_failure:
            return
        self._log.info(
            "link back after %.1f s; %d frame(s) skipped",
            self._clock() - self._since,
            self.skipped,
        )
        self._since = None
        self.skipped = 0


class Playlist:
    def __init__(
        self,
        scenes: list[Scene],
        api: C64Backend,
        target_fps: float,
        heartbeat_interval: float = 10.0,
        stop_event: threading.Event | None = None,
        interstitial_factory: InterstitialFactory | None = None,
        key_poller: Any = None,
        vision_controller: Any = None,
        profiler: FrameProfiler | NullProfiler | None = None,
        name: str = "system",
        loop: bool = True,
        fade_duration_s: float = 0.4,
        audio: Any = None,
        audio_calibration: dict[str, float] | None = None,
        menu_cfg: Any = None,
        config: Any = None,
        config_path: str | None = None,
        performance: Any = None,
    ) -> None:
        if not scenes:
            raise ValueError("Playlist needs at least one scene")
        # Per-instance so an ensemble run attributes each line to a system; a
        # child of `c64cast.app.playlist`, so `assertLogs` on the parent still
        # captures it.
        self.name = name
        self.log = logging.getLogger(f"c64cast.app.playlist.{name}")
        self.scenes = scenes
        # Single-scene mode skips the interstitial cycle, loops the one scene by
        # teardown+setup on is_done, and takes a CTRL skip as a move to another
        # of the scene's files.
        self.single_scene = len(scenes) == 1
        # False exits the streamer cleanly after one pass: `_advance`'s end-of-list
        # branch sets stop_event instead of looping back.
        self.loop = loop
        # fade_duration_s <= 0 disables (hard cuts). Fade-in overlaps the opening
        # live frames as the display mode's `fade_alpha` ramps 0→1; fade-out
        # freezes the last composed frame and dims it before teardown on a NORMAL
        # end. A CTRL skip cancels the fade-in and cuts to black.
        self.fades = SceneFades(self, duration_s=fade_duration_s)
        self.api = api
        self.link_outage = RenderLinkOutage(self.log)
        self.restart_watch = MachineRestartWatch(api, self.log)
        # Puts back what a machine restart lost before the scene sets up again:
        # the run's live+volatile config and the idle BASIC loop. The session
        # wires it, because only it holds the config those came from.
        self.on_machine_restart: Callable[[], None] | None = None
        # Whether the last frame raised no link error and landed a write.
        self._frame_landed = False
        # Whether the last frame's scene had nothing left to play, even while
        # a busy overlay holds its `is_done` back.
        self._content_done = False
        # Whether the last frame ended the only scene to play another of its
        # files, which `loop = False` does not stop.
        self._next_file_due = False
        # A restart found on the frame a scene ended: `safe_teardown` restores.
        self._restore_after_teardown = False
        # A scene was torn down since the last setup, so a raster IRQ its
        # teardown failed to unhook may still be on $0314: `safe_setup` runs
        # `_release_leaked_irq` before the next scene that is not the card.
        self._irq_release_owed = False
        # The scene whose last setup raised, so that it renders nothing and ends.
        self._failed_setup: Scene | None = None
        # ids of the listed scenes that failed to start since one last started.
        self._unstartable: set[int] = set()
        self.audio = audio  # Optional AudioStreamer for pitch retune
        # {display_mode_name: playback-rate multiplier} for servo pitch.
        self.audio_calibration = audio_calibration
        self.default_target_fps = target_fps
        self.frame_time = 1.0 / target_fps
        self.heartbeat_interval = heartbeat_interval
        self.stop_event = stop_event or threading.Event()
        self.interstitial_factory = interstitial_factory or self._default_interstitial_factory()
        self.key_poller = key_poller
        if key_poller is not None:
            self.restart_watch.attach_poller(key_poller)
        # A second, camera-driven control surface setting the same
        # pause/resume/skip/cycle events as the keyboard poller, started and
        # stopped alongside it. None unless [vision].enabled.
        self.vision_controller = vision_controller
        # NullProfiler keeps the hot path branch-free. `cli.py` also calls
        # `set_profiler()`, so `scenes._render_with_overlays`' sub-stages land in
        # this same instance.
        self.profiler: FrameProfiler | NullProfiler = profiler or NullProfiler()
        # The poller sets `pause_event` on SPACE where that does not open the
        # menu, `resume_event` on SPACE while paused (or on C= while
        # `pause_idled` says that the pause tore its scene down), `skip_event` on
        # CTRL (as does the control plane's POST /skip), `cycle_event` on SHIFT
        # and `display_event` on C=. The run loop forces `is_done` on a skip,
        # calls `display_mode.cycle_style()` on a cycle and moves the scene to
        # its next display mode on a display event.
        self.pause_event = threading.Event()
        self.resume_event = threading.Event()
        self.skip_event = threading.Event()
        self.cycle_event = threading.Event()
        self.display_event = threading.Event()
        self.pause_idled = threading.Event()
        # A jump reuses `skip_event` to force the current scene done at the next
        # clean frame boundary; `_advance()` then consumes `_jump_target` instead
        # of advancing. Locked because the requesting thread is not the run loop.
        # Last-write-wins, which is what a performer mashing pads wants.
        self._jump_target: int | None = None
        self._jump_skip_interstitial = True
        self._jump_lock = threading.Lock()
        # The poller toggles `menu_event` on SPACE; the run loop holds
        # `menu_active` set while the MenuOverlay is injected, which flips the
        # poller into nav mode (pause/skip/cycle suspended, key edges onto
        # `nav_queue`). Gated on [menu].enabled plus a read-capable backend.
        self.menu_event = threading.Event()
        self.menu_active = threading.Event()
        # Whether the current scene can show the menu. SPACE pauses where it
        # cannot.
        self.menu_eligible = threading.Event()
        self.nav_queue: deque[int] = deque(maxlen=8)
        # Set from before a HANDS_OVER_MACHINE scene sets up until the next
        # scene does: the program it launches writes $028D for its own ends.
        self.program_owns_keyboard = threading.Event()
        self.menu_cfg = menu_cfg
        self.config = config
        self.config_path = config_path
        # A process-wide UDP sender that multicasts the active scene's music
        # features as WLED Audio Sync packets. Built only when [wled].broadcast is
        # on; started and stopped around the run loop.
        self._wled: Any = None
        # With [wled].broadcast_tempo_fallback on, a scene with no SID features
        # feeds the broadcaster off the beat grid instead. Read once here;
        # consulted in `_active_features`.
        self._wled_tempo_fallback: bool = bool(
            getattr(getattr(config, "wled", None), "broadcast_tempo_fallback", False)
        )
        if config is not None:
            from .scene_factory import resolve_wled_broadcast

            broadcast_on, broadcast_host, broadcast_port = resolve_wled_broadcast(config)
            if broadcast_on:
                from c64cast.wled.wled_sync import WledAudioSyncBroadcaster

                self._wled = WledAudioSyncBroadcaster(
                    self._active_features,
                    host=broadcast_host,
                    port=broadcast_port,
                    rate_hz=config.wled.rate_hz,
                )
        self.menu = PlaylistMenu(self)

        self.index = 0
        self.current: Scene | None = None
        self.failed_to_start = False
        # The WLED `bri` slider, 0 < user_dim <= 1.0. Owned here rather than on
        # the display mode, whose instance is per-scene, so it survives an
        # auto-advance: `safe_setup` re-stamps it onto each fresh scene.
        self.user_dim: float = 1.0
        # The C64 output is in front of an audience, so nothing may draw an OSD
        # line over it. Owned here for the same reason `user_dim` is — an
        # `OsdState` is per-scene — and re-stamped by `safe_setup`.
        #
        # This is the *runtime* control; `[midi_control].osd = "off"` is the static
        # one, applied per scene by `scene_factory.build_scene`. Config sets the
        # baseline, performance mode forces silence regardless, and turning
        # performance mode off restores the config's answer rather than "on".
        self.performance_mode: bool = False
        # The live-tune controls record each applied param change here and
        # `cli.main` reads it after teardown. `config` lets it route a
        # [color]-homed knob into a scene's own [scenes.color] block when that
        # scene overrides the field.
        self.live_tracker = LiveTuneTracker(config)
        # DJ-style transport control (seek/pause/loop) driven by
        # [midi_control]'s transport.* actions. Always present, so callers need no
        # guard; the queue just stays empty with no transport CC mappings.
        self.transport = TransportSession()
        # Process-wide musical beat grid, from [performance] or a 120-BPM 4/4
        # internal default, fed by the MIDI listener's reader thread and tap-tempo
        # pads. Always present, like `transport`. In-memory only — that reader
        # thread never touches DMA to update it.
        from c64cast.control.tempo import ClockModulationSource, build_tempo_clock

        self.tempo = build_tempo_clock(performance)
        # With tempo_source = "audio", each frame forwards the current scene's
        # analyzer BPM into `self.tempo`, so the detected beat drives the grid.
        self._tempo_audio_drive: bool = (
            performance is not None and getattr(performance, "tempo_source", "") == "audio"
        )
        # Lock-transition state, so the run loop can announce a locked or lost
        # beat without a per-frame record.
        self._tempo_audio_locked = False
        self._tempo_audio_log_t = 0.0
        # Wraps `self.tempo` as a MusicModulation source, so an effect layer with
        # `mod_source = "clock"` locks to the tempo grid the way an audio-reactive
        # layer locks to the SID feature stream. Stamped onto each scene in
        # `safe_setup`; read in `scenes._render_with_overlays`.
        self._clock_modulation = ClockModulationSource(self.tempo)
        # Fires scenes from pads quantized to `tempo`, empty when
        # [[performance.clips]] is. All scene mutation happens on the playlist
        # thread inside `service` (called from `_advance`), never on the MIDI
        # reader thread. `build_performance_scene` is the injected factory that
        # turns a clip dict into a Scene — None until wired, leaving the grid inert.
        from c64cast.control.performance import PerformanceSession, default_look_store

        self.performance = PerformanceSession(
            getattr(performance, "clips", None) if performance is not None else None,
            look_store=default_look_store(name),
        )
        self.build_performance_scene: Callable[[dict[str, Any]], Scene] | None = None
        self.transitioning = False
        self._card: Scene | None = None
        self._last_heartbeat = 0.0
        self._last_stats = {"writes": 0, "skipped": 0, "errors": 0, "bytes": 0}
        # Set on SIGHUP; the run loop finishes the current frame, then swaps in
        # the new playlist at the next advance boundary.
        self.reload_event = threading.Event()
        self._pending_scenes: list[Scene] | None = None
        self._pending_interstitial: InterstitialFactory | None = None
        self._reload_lock = threading.Lock()
        # None in single-system mode. When `_broadcast_interrupt` fires, the run
        # loop tears down the current scene, runs a follower scene driven by
        # `ensemble.active_orchestrator`, and resumes the saved index.
        # `build_follower_scene` closes over the audio/source/cfg the playlist
        # itself cannot reach.
        self.ensemble: Ensemble | None = None
        self.ensemble_coord = EnsembleCoordinator(self)
        self.broadcast_interrupt: threading.Event | None = None
        self.broadcast_resume: threading.Event | None = None
        self.build_follower_scene: FollowerSceneFactory | None = None

    def request_reload(
        self, new_scenes: list[Scene], new_interstitial: InterstitialFactory | None = None
    ) -> None:
        """Queue a playlist swap. The run loop applies it at the next
        natural advance boundary (after the current scene finishes, or
        immediately if the current scene is an interstitial). Pass None
        for `new_interstitial` to keep the existing factory."""
        with self._reload_lock:
            self._pending_scenes = list(new_scenes)
            self._pending_interstitial = new_interstitial
            self.reload_event.set()

    def bind_ensemble(
        self,
        ensemble: Ensemble,
        *,
        interrupt: threading.Event,
        resume: threading.Event,
        build_follower_scene: FollowerSceneFactory,
    ) -> None:
        """Wire this playlist into a multi-system ensemble: the shared
        Ensemble, its per-system broadcast interrupt/resume events, and the
        follower-scene factory (which closes over the stack's
        api/audio/source/cfg — the playlist can't build follower scenes
        itself). Called once by cli after Ensemble construction; see
        EnsembleCoordinator for what consumes each piece."""
        self.ensemble = ensemble
        self.broadcast_interrupt = interrupt
        self.broadcast_resume = resume
        self.build_follower_scene = build_follower_scene

    def post_osd(self, text: str, duration_s: float = 2.5) -> None:
        """Show a brief on-screen message on the current scene (live-tune
        feedback). Routed to the scene's OsdState, which the render loop reads;
        a no-op when no scene is live or the scene's OSD is disabled. Called from
        the MIDI reader / WLED server threads — OsdState.post is thread-safe."""
        scene = self.current
        if scene is not None:
            scene.osd.post(text, duration_s)

    def set_performance_mode(self, on: bool) -> bool:
        """Turn performance mode on or off, returning the new state.

        Performance mode means the C64 output is in front of an audience, so
        no OSD line may draw over it — every poster (live-tune, effect bypass,
        the transport engine's own `PAUSED`/`SEEK`/`LOOP`) goes silent through
        the one `OsdState.suppressed` gate. Off again restores whatever
        `[midi_control].osd` asked for, because `enabled` was never touched.

        **Turning it off posts nothing.** A `PERF OFF` flash would be the one
        thing this change set took off the audience screen everywhere else:
        confirmation that a control was pressed, rather than state the picture
        is in. The console already shows the mode — `performance_mode` rides
        every pushed state frame — and the next real poster is itself the
        proof the OSD is back.

        Applied to the current scene *and* stored on the playlist, mirroring
        how the WLED bridge sets `user_dim`: the write gives an instant
        effect, the field makes it outlast this scene (`safe_setup`
        re-stamps). This is the one place the mode is set — the `osd.position`
        pad's hide comes through here too (see :meth:`cycle_osd`) rather than
        keeping a second, scene-local hide of its own.

        Safe from any control thread — a bool write the render loop reads next
        frame, same rationale as post_osd."""
        self.performance_mode = on
        scene = self.current
        if scene is not None:
            scene.osd.suppressed = on
        self.log.info("performance mode: %s", "on (audience screen clean)" if on else "off")
        return on

    def cycle_osd(self, *, double_tap: bool) -> None:
        """The osd.position MIDI action (Phase 5). A normal tap toggles the
        current scene's OSD corner top/bottom, or brings the OSD back if it is
        hidden however it got that way; a double_tap hides it. No-op when no
        scene is live. Called from the MIDI reader thread — OsdState attrs are
        simple thread-safe writes, same rationale as post_osd.

        **The hide is performance mode**, not a second mechanism. It used to
        write `enabled`, which reached only the live scene and was lost on the
        next auto-advance — so a pad the performer hit to clear the audience
        screen quietly un-hid itself one scene later. Two controls hiding the
        same thing to two different depths is also the kind of split that
        drifts: a fix to one would keep missing the other.

        Re-pointing it at `suppressed` alone would have cost the pad something
        it has always been able to do — bring up an OSD that
        `[midi_control].osd = "off"` had disabled. The re-show branch asks
        `osd.visible` rather than either gate, and opens whichever one is
        shut, so nothing is lost: a config-disabled OSD still comes up, and a
        run-level hide is lifted at the same time (which is also how the
        console's PERF button gets turned off from a pad).

        The post here is the *pad's* feedback — it names the corner, which is
        only meaningful to whoever just pressed it — and is why
        :meth:`set_performance_mode` posting nothing is not contradicted."""
        scene = self.current
        if scene is None:
            return
        osd = scene.osd
        if double_tap:
            self.set_performance_mode(True)
            return
        if not osd.visible:
            if self.performance_mode:
                self.set_performance_mode(False)
            osd.suppressed = False
            osd.enabled = True
            osd.post(f"OSD {osd.position}")
            return
        osd.position = "top" if osd.position == "bottom" else "bottom"
        osd.post(f"OSD {osd.position}")

    def toggle_effect_layer(self, slot: int) -> bool | None:
        """Flip the bypass (`enabled`) of effect-chain layer `slot` on the current
        scene, returning the new state (or None for an out-of-range slot / a scene
        with no chain). A GIL-atomic bool write the render loop reads next frame
        (Live DJ/VJ Phase 3), so it's safe to call from any control thread — the
        MIDI reader (`fx_toggle`), the web console, and the vision controller
        (Phase 6) all land here. No OSD (the C64 stays audience-facing)."""
        scene = self.current
        if scene is None:
            return None
        effects = getattr(scene, "effects", None)
        if not effects or not 0 <= slot < len(effects):
            return None
        eff = effects[slot]
        new_state = not getattr(eff, "enabled", True)
        eff.enabled = new_state
        return new_state

    def request_jump(self, index: int, *, skip_interstitial: bool = True) -> None:
        """Cut to scenes[index] at the next clean frame boundary (reuses
        skip_event to force the current scene or "UP NEXT" card done — see
        _advance's end-of-scene and end-of-card branches, which consume
        _jump_target in place of the usual next scene). No-op in
        single-scene mode (nowhere to jump to).

        skip_interstitial=True (the default, and what a live-performance
        control surface should always pass) bypasses the "UP NEXT" card
        entirely for a hard cut, still gated on the ensemble audio claim
        for the target scene like single-scene looping is. False routes
        through the normal transitioning/interstitial path instead, for
        callers that still want the card."""
        # Checked under the lock `_apply_reload` swaps the scene list under, so
        # a reload cannot land between the bounds check and the write.
        with self._jump_lock:
            if self.single_scene:
                self.log.debug("jump to %d ignored — single-scene mode", index)
                return
            if not 0 <= index < len(self.scenes):
                raise ValueError(f"jump index {index} out of range (0..{len(self.scenes) - 1})")
            self._jump_target = index
            self._jump_skip_interstitial = skip_interstitial
        self.skip_event.set()

    def _apply_reload(self) -> None:
        """Swap in the queued scenes + interstitial factory. The current
        scene is torn down so its overlays release threads/network state
        cleanly; the new scenes start from index 0."""
        with self._reload_lock:
            new_scenes = self._pending_scenes
            new_interstitial = self._pending_interstitial
            self._pending_scenes = None
            self._pending_interstitial = None
            self.reload_event.clear()
        if not new_scenes:
            return
        self.log.info("playlist: reloading (%d → %d scenes)", len(self.scenes), len(new_scenes))
        self.drop_current()
        with self._jump_lock:
            self._jump_target = None
            self._unstartable.clear()
            self.scenes = new_scenes
            self.single_scene = len(new_scenes) == 1
        if new_interstitial is not None:
            self.interstitial_factory = new_interstitial
        self.index = 0
        self.transitioning = False

    @property
    def on_card(self) -> bool:
        """True while the "UP NEXT" card is the current scene. `transitioning`
        cannot answer this: `perf_swap_scene` replaces the card with a clip and
        leaves the flag set."""
        return self.current is not None and self.current is self._card

    def perf_swap_scene(self, new_scene: Scene) -> bool:
        """Single-scene hot-swap for the clip-launch engine (Phase 2): tear down
        the current scene and set up `new_scene` in its place, returning True on
        success. Generalizes `_apply_reload`'s teardown+setup seam to one scene
        with no scene-list/index mutation. Honors the ensemble audio claim like
        single-scene looping does (a no-op returning True in single-system mode);
        a lost claim / stop leaves `current` torn down and returns False. Runs on
        the playlist thread only (from PerformanceSession.service)."""
        self.drop_current()
        if not self.ensemble_coord.wait_for_audio_claim(new_scene):
            return False
        self.safe_setup(new_scene)
        self.current = new_scene
        return True

    def _default_interstitial_factory(self) -> InterstitialFactory:
        # Late, so a test supplying its own factory need not pull in backgrounds.
        from c64cast.scenes.interstitial import InterstitialScene

        api = self.api
        return lambda name: InterstitialScene(api, name)

    def frame_time_for(self, scene: Scene) -> float:
        """Resolve the scene's per-frame budget.

        Precedence:
          1. scene.target_fps (explicit, set in WaveformScene's __init__ etc.)
          2. display_mode.default_target_fps (None for bitmap → falls through)
          3. self.default_target_fps (the Playlist's system-level fps)

        Returns seconds per frame."""
        scene_fps: float | None = getattr(scene, "target_fps", None)
        if scene_fps is not None and scene_fps > 0:
            return 1.0 / float(scene_fps)
        dm = getattr(scene, "display_mode", None)
        mode_fps: float | None = getattr(dm, "default_target_fps", None) if dm else None
        if mode_fps is not None and mode_fps > 0:
            return 1.0 / float(mode_fps)
        return 1.0 / self.default_target_fps

    def _advance(self) -> None:
        # First refusal each frame: it drains pad events, services background clip
        # builds, performs the quantized swap, and manages clip looping. A True
        # means an active clip owns the program and the playlist advance is
        # suspended for this iteration.
        if self.performance.service(self):
            return
        if self.single_scene:
            self._advance_single_scene()
            return
        if self.current is None:
            self._resolve_and_announce()
        elif self.on_card and self.current.is_done:
            jump = self._take_jump()
            if jump is not None:
                self.drop_current()
                self._jump_to(*jump)
                return
            self.fades.fade_out(self.current)
            self.safe_teardown(self.current)
            upcoming = self.scenes[self.index]
            if self.ensemble_coord.claim_lapsed(upcoming):
                # The card's setup gave the slot up for a link outage and left
                # it to be resolved again, which may skip a scene another
                # system now holds the slot for. Resolved here, not on the next
                # call: the run loop ends the run when `_advance` leaves no
                # current scene.
                self.log.info(
                    "the slot for %r was released during its card; resolving again", upcoming.name
                )
                self.transitioning = False
                self._resolve_and_announce()
                return
            self.current = upcoming
            self.log.info("scene %d/%d → %r", self.index + 1, len(self.scenes), self.current.name)
            self._set_up_listed_scene(self.current)
            self.transitioning = False
        elif not self.on_card and self.current.is_done:
            self._advance_after_scene()

    def _advance_single_scene(self) -> None:
        """Single-scene mode: first setup, then loop the one scene back-to-back
        via teardown + setup on is_done (works for every scene type — webcam
        re-reads source, video re-opens the file, waveform restarts the SID) —
        or stop cleanly when loop=False."""
        if self.current is None:
            scene = self.scenes[0]
            if not self.ensemble_coord.wait_for_audio_claim(scene):
                return
            self.current = scene
            self.log.info(
                "scene %r (single-scene mode, %s)",
                self.current.name,
                "looping" if self.loop else "once-through",
            )
            self._set_up_single_scene(scene)
        elif self.current.is_done:
            if self.setup_failed(self.current):
                self._stop_on_failed_start(self.current)
                return
            if not self.loop and not self._next_file_due:
                self.log.info("scene %r finished and loop=False — stopping", self.current.name)
                self.fades.fade_out(self.current)
                self.safe_teardown(self.current)
                self.current = None
                self.stop_event.set()
                return
            scene = self.current
            self.fades.fade_out(scene)
            self.safe_teardown(scene)
            if not self.ensemble_coord.wait_for_audio_claim(scene):
                self.current = None
                return
            if self._set_up_single_scene(scene):
                scene.is_done = False

    def _set_up_single_scene(self, scene: Scene) -> bool:
        """Set up the one scene. A setup that raises, or leaves the scene
        already done, failed to start it: try up to `SINGLE_SCENE_START_TRIES`
        of its files, then stop the run, as there is no other scene to play.
        False when nothing started."""
        for tries_left in reversed(range(SINGLE_SCENE_START_TRIES)):
            self.safe_setup(scene)
            raised = self.setup_failed(scene)
            if self.stop_event.is_set() or not (raised or scene.is_done):
                return True
            if not raised:
                self._log_failed_start(scene)
            if not (tries_left and scene.play_next_file()):
                break
            self.log.info("trying another file of the only scene")
            self.safe_teardown(scene)
            if not self.ensemble_coord.wait_for_audio_claim(scene):
                self.current = None
                return False
        self._stop_on_failed_start(scene)
        return False

    def _set_up_listed_scene(self, scene: Scene) -> None:
        """Set up a scene of a multi-scene playlist. One that fails to start
        is skipped, unless every scene has failed since one last started:
        then there is nothing to play, and the run stops."""
        self.safe_setup(scene)
        if self.stop_event.is_set():
            return
        if not (self.setup_failed(scene) or scene.is_done):
            self._unstartable.clear()
            return
        self._unstartable.add(id(scene))
        if len(self._unstartable) < len(self.scenes):
            return
        self.log.error("none of the %d scenes could start; stopping", len(self.scenes))
        self.failed_to_start = True
        self.stop_event.set()

    def _log_failed_start(self, scene: Scene, exc: Exception | None = None) -> None:
        cause = (
            f"{type(exc).__name__}: {exc}"
            if exc is not None
            else getattr(scene, "setup_failure", None) or "its setup ended it"
        )
        self.log.error("scene %r could not start (%s)", scene.name, cause, exc_info=exc)

    def _stop_on_failed_start(self, scene: Scene) -> None:
        self.log.info("%r is the only scene; stopping", scene.name)
        self.failed_to_start = True
        self.stop_event.set()

    def _advance_after_scene(self) -> None:
        """A non-transition scene finished: fade + tear it down, then honor a
        pending jump request (hard cut or via the interstitial), or walk to
        the next index — stopping at end-of-list when loop=False."""
        assert self.current is not None
        self.fades.fade_out(self.current)
        self.safe_teardown(self.current)
        jump = self._take_jump()
        if jump is not None:
            self._jump_to(*jump)
            return
        next_index = self.index + 1
        if next_index >= len(self.scenes):
            if not self.loop:
                self.log.info("playlist finished and loop=False — stopping")
                self.current = None
                self.stop_event.set()
                return
            next_index = 0
        self.index = next_index
        self._resolve_and_announce()

    def _take_jump(self) -> tuple[int, bool] | None:
        """Consume the pending `request_jump`: its target and whether it
        skips the card, or None."""
        with self._jump_lock:
            target = self._jump_target
            self._jump_target = None
            return None if target is None else (target, self._jump_skip_interstitial)

    def _jump_to(self, target: int, skip_interstitial: bool) -> None:
        """With no scene current, cut to `scenes[target]`, or announce it
        through the card."""
        self.index = target
        if not skip_interstitial:
            self._resolve_and_announce()
            return
        scene = self.scenes[target]
        if not self.ensemble_coord.wait_for_audio_claim(scene):
            self.current = None
            return
        self.log.info("scene %d/%d → %r (jump)", target + 1, len(self.scenes), scene.name)
        self.current = scene
        self._set_up_listed_scene(scene)
        self.transitioning = False

    def _resolve_and_announce(self) -> None:
        """Resolve the scene to play from `self.index` and show its "UP
        NEXT" card. `current` is left None only when `stop_event` fired
        during the gate wait."""
        resolved = self.ensemble_coord.resolve_next_index()
        if resolved is None:
            self.current = None
            return
        self.index = resolved
        self._enter_interstitial()

    def _enter_interstitial(self) -> None:
        """Set up the interstitial "UP NEXT" card for the scene at
        `self.index` (which must already point at the resolved upcoming
        scene) and flip `transitioning` on. Shared by both interstitial-
        entry paths in `_advance` (first scene + scene-to-scene)."""
        nxt = self.scenes[self.index]
        # Before `nxt.name` is read, so a randomized scene has picked its file and
        # the "UP NEXT" card names the real upcoming content.
        self._safe_prepare_next(nxt)
        self.log.info("interstitial → %r (scene %d/%d)", nxt.name, self.index + 1, len(self.scenes))
        self.current = self._card = self.interstitial_factory(nxt.name)
        self.safe_setup(self.current, announcing=nxt)
        self.transitioning = True

    def _release_leaked_irq_if_owed(self) -> None:
        # Still owed when the release lost any write: a teardown leaks a
        # handler by losing writes, and the link that lost them can lose these
        # too. With the restore landed, a lost bank 0 pin still leaves a static
        # scene reading its matrix from bank 2. The card's release runs inside
        # its setup's loss mark and is held to the same rule.
        if self._irq_release_owed:
            mark = self.api.write_loss_mark()
            landed = self._release_leaked_irq()
            self._irq_release_owed = not landed or self.api.writes_lost_since(mark)

    def _release_leaked_irq(self) -> bool:
        """What the "UP NEXT" card's setup does for a handler the last
        teardown left on $0314, for whatever follows a teardown with no card
        between: a cut (`request_jump(skip_interstitial=True)`), a clip
        launch, a broadcast follower, a single-scene lap, reload or resume,
        and a pause, whose idle on the TeensyROM keeps the machine running
        and needs the keyboard scan for the press that resumes. Without it a
        teardown that left CIA #1 masked keeps the keyboard dead through
        every scene that never hooks an IRQ of its own.
        No drain, because a clip launch is quantized to the beat: a
        double-buffer setup drains before it clears its banks, but a leaked
        copy still in flight can land on a static scene that follows.
        Returns whether the `$0314` restore and the CIA #1 unmask landed."""
        try:
            return release_leaked_raster_irq(self.api, self.log, "scene change")
        except Exception:
            self.log.exception("releasing a leaked raster IRQ failed")
            return False

    def _safe_prepare_next(self, scene: Scene) -> None:
        """Invoke a scene's prepare_next() hook defensively. A failure here
        must not strand the transition — the scene's own setup() re-picks
        (and flips is_done on a hard failure), so we just log and fall
        through to the interstitial."""
        try:
            scene.prepare_next()
        except Exception:
            self.log.exception(
                "prepare_next failed on %r — interstitial will show a stale name", scene.name
            )

    def safe_setup(
        self, scene: Scene, *, announcing: Scene | None = None, after_restart: bool = False
    ) -> None:
        """Set `scene` up for its first frame. `announcing` is the upcoming
        scene when `scene` is its "UP NEXT" card: the ensemble audio slot
        claimed for that scene is the one a link outage in this setup
        releases and claims back. `after_restart`: a machine restart under
        `scene` called for this setup (`MachineRestartWatch.arm`)."""
        # The card's own setup runs the release, with its REU drain, and a
        # restart has already put the machine's vectors back.
        if scene is self._card or after_restart:
            self._irq_release_owed = False
        self.ensemble_coord.maybe_install_conductor(scene)
        # Before the scene renders a frame, for any `mod_source = "clock"` layer.
        scene.clock_modulation = self._clock_modulation
        if getattr(scene, "HANDS_OVER_MACHINE", False):
            self.program_owns_keyboard.set()
        else:
            self.program_owns_keyboard.clear()
        if not self._setup_through_outage(scene, announcing):
            return
        if getattr(scene, "HANDS_OVER_MACHINE", False):
            self.restart_watch.suspend()
        else:
            self.restart_watch.arm(after_restart=after_restart)
        # Mode instances are per-scene, so a dim set on the previous scene's mode
        # would not otherwise carry.
        if self.user_dim < 1.0:
            dm = getattr(scene, "display_mode", None)
            if dm is not None:
                dm.user_dim = self.user_dim
        # Same re-stamp, same reason. Written every lap and not only when the mode
        # is on: `suppressed` is the run's gate (the config owns `enabled`), so a
        # scene that was live while the mode was on has to have it *cleared* when
        # it comes round again. Turning the mode off reaches only the current scene.
        scene.osd.suppressed = self.performance_mode
        scene.fade_duration_s = self.fades.duration_s
        # The display mode starts black and ramps up over the opening live frames,
        # driven by `_advance_fade_in`.
        self.fades.begin_fade_in(scene)
        self._set_nmi_rate_for(scene)
        # A C= pressed while the last scene went or this one set up was not
        # meant for this one.
        self.display_event.clear()
        for ov in getattr(scene, "overlays", ()):
            # Cleared per activation: a raise that disabled the overlay on an
            # earlier lap (a link drop in its setup) would otherwise keep it
            # dark for the rest of the run while its setup still ran.
            ov.disabled = False
            try:
                ov.setup(self.api, scene)
            except Exception:
                self.log.exception("overlay %r setup failed on %r — disabling", ov.name, scene.name)
                ov.disabled = True  # checked in process_frame loop
        self._log_scene_recording_metadata(scene)

    def _set_nmi_rate_for(self, scene: Scene) -> None:
        """Restore the pitch the scene's display mode costs under the host-DMA
        servo: its DMA bus-halts take ticks from the NMI consumer, whose rate
        goes up by as much."""
        if self.audio is None or self.audio_calibration is None:
            return
        mode_name = getattr(getattr(scene, "display_mode", None), "name", None)
        if mode_name:
            self.audio.set_nmi_latch_for_mode(mode_name, self.audio_calibration)

    def setup_failed(self, scene: Scene) -> bool:
        """Whether `scene`'s last setup raised, leaving it not set up."""
        return scene is self._failed_setup

    def follower_frame_rendered(self) -> bool:
        """Called after each frame of a broadcast follower scene, which the
        run loop does not drive. A machine restart under it puts the run's
        machine state back and sets the follower up again, and the interlude
        goes on: its lifetime belongs to the orchestrator, so ending it was
        rejected, and playing on against a machine that lost the follower's
        setup was the defect. The follower never held the ensemble audio
        slot (nothing claims one for it), so it does not wait to claim it.
        True when it did."""
        if not self.restart_watch.after_frame(self._frame_landed, counted=True):
            return False
        self._set_up_again_after_restart(claim_audio=False)
        return True

    def _set_up_again_after_restart(self, *, claim_audio: bool = True) -> None:
        """The machine restarted under the current scene, so what its setup
        put there is gone. Tear the scene down, put back the run's machine
        state, and set the scene up again, keeping its pick, the way
        single-scene looping does. Ending the scene instead was rejected:
        with `loop = false` a one-scene show would stop on a power blip.
        The restore waits for the teardown because, as at startup, nothing
        of the scene's (its audio streamer, its mode's IRQ) should be
        writing while the machine is provisioned and reset. `claim_audio`
        False skips waiting to claim the ensemble audio slot back, for a
        scene that never held it."""
        scene = self.current
        if scene is None:
            return
        # Before the teardown, whose own failures on the reset machine would
        # otherwise reach the log ahead of their cause.
        self.log.warning(
            "the machine restarted during %r, losing what its setup put there; setting it up again",
            scene.name,
        )
        self._set_up_again(scene, claim_audio=claim_audio, after_restart=True)

    def _set_up_again(self, scene: Scene, *, claim_audio: bool, after_restart: bool) -> None:
        """Tear the current scene down and set it up from its start with the
        file it had. Leaves no current scene when a stop comes first."""
        # The card's slot is held for the scene it announces, which a link
        # outage in this setup has to release.
        announcing = self._announced_by(scene)
        scene.keep_pick_for_resetup()
        self.safe_teardown(scene)
        if after_restart:
            self._restore_machine()
        # The scene is already torn down, so leaving it current would have the
        # run loop's exit tear it down a second time.
        if self.stop_event.is_set() or (
            claim_audio and not self.ensemble_coord.wait_for_audio_claim(scene)
        ):
            self.current = None
            return
        self.safe_setup(scene, announcing=announcing, after_restart=after_restart)
        scene.is_done = False

    def _end_scene_if_machine_crashed(self, scene: Scene) -> None:
        """End `scene` when the audio stall watchdog found the C64 crashed
        under it, and put the run's machine state back once it is torn
        down, as for a restart on the frame a scene ends. Rendering on was
        rejected: it streams into a machine no longer running the program,
        and the screen shows whatever the crash left. The fade-out is
        one black frame, as for a skip: there is no picture left to dim."""
        if self.audio is None or not self.audio.take_machine_crash():
            return
        self.log.warning(
            "ending %r: the C64 crashed under it; putting its state back once it is torn down",
            scene.name,
        )
        scene.is_done = True
        self.fades.cancel_fade_in(scene)
        self.fades.ended_via_skip = True
        self._restore_after_teardown = True

    def _put_machine_back(self, message: str, scene_name: str) -> None:
        """Log the restart, then put back the run's machine state through
        `on_machine_restart`; a failure there is logged and the scene sets
        up regardless."""
        self.log.warning(message, scene_name)
        self._restore_machine()

    def _restore_machine(self) -> None:
        """Run `on_machine_restart`, then drain it with a round trip: a
        scene usually sets up next, and a write the restore lost that
        surfaced only at that setup's flush would be charged to the setup."""
        if self.on_machine_restart is not None:
            try:
                self.on_machine_restart()
            except Exception:
                self.log.exception("restoring the machine's state after its restart failed")
            # A link error here is the setup's to meet.
            with contextlib.suppress(LinkError):
                self.api.flush()

    def _setup_through_outage(self, scene: Scene, announcing: Scene | None = None) -> bool:
        """Set `scene` up, and again once the link answers when the link
        cost the setup a write. False when the scene is not set up: its
        setup raised anything but a `LinkError`, which ends the scene
        (`_failed_setup`) and leaves the rest of the playlist to play, or
        `stop_event` fired while waiting. A stop while waiting for the link
        leaves the scene as its last setup left it, and a stop while waiting
        to claim the ensemble audio slot back leaves it already torn down.
        Either way the caller's teardown still runs on it.

        A setup lost a write when it raised a `LinkError`, when by the end
        of a `flush()` after it the backend's `write_loss_mark()` for this
        thread had moved, or when the leaked-IRQ release run ahead of it
        lost a write or did not land its `$0314` restore and CIA #1 unmask.
        Only this thread's writes count: another thread's failed write (the
        audio worker's, a poll thread's) is that thread's to repeat, and
        must not make a setup that landed run again. Most
        setup steps swallow a dead link rather than raise it (`_emit`,
        `write_confirmed`, a scene that ends itself when its SID player
        cannot start), so a raise alone would let a setup that never
        reached the machine play as if it had: a silent clip, an IRQ that
        was never installed, a skipped scene.

        While the link does not answer the setup waits, and the time counts
        as skipped frames in `link_outage`, without a bound, like a frame
        the render path skips. A setup that lost writes on a link that
        answers again at once is retried `SETUP_RETRY_S` later, up to
        `SETUP_LOSSY_TRIES` setups in all, then kept, so a link that drops
        writes without going down cannot hold the playlist. Every retry
        keeps the file the scene picked (`keep_pick_for_resetup`), which
        the "UP NEXT" card has already named."""
        where = f"setup of {scene.name!r}"
        self._failed_setup = None
        lossy_tries = 0
        while True:
            claimant: Scene | None = None
            # Before the attempt: a restart the last scene outlived on a dead
            # link left no landed frame to notice it, and a SID scene's setup
            # resets the machine itself, which would hide it afterwards. Before
            # the mark is taken, too, and drained by a round trip, so a write
            # the restore loses is not charged to the setup.
            if self.restart_watch.restarted_before_setup():
                # The restart put $0314 and CIA #1 back, as after `after_restart`.
                self._irq_release_owed = False
                self._put_machine_back(
                    "the machine restarted before %r set up; putting its state back first",
                    scene.name,
                )
            # Inside the retry loop, where the card's own release runs: a link
            # outage that cost this release its writes retries it with the setup.
            self._release_leaked_irq_if_owed()
            started = self.link_outage.now()
            mark = self.api.write_loss_mark()
            error: LinkError | None = None
            try:
                hardware_palette.settle_for(self.api, scene)
                scene.setup()
                # Until a round trip drains them, the setup's last writes can
                # still be lost to a reset that has not reached the epoch.
                self.api.flush()
            except LinkError as e:
                error = e
            except Exception as e:
                self._log_failed_start(scene, e)
                self._failed_setup = scene
                self.fades.ended_via_skip = True
                return False
            # A release still owed lost a write ahead of the mark, and keeping
            # this setup could leave the leaked handler hooked, the bank on 2 or
            # the keyboard dead through the scene.
            if (
                error is None
                and not self.api.writes_lost_since(mark)
                and not self._irq_release_owed
            ):
                self.link_outage.frame_ok(self.api.stats["writes"])
                return True
            if error is None:
                error = LinkError("a write during setup may not have reached the machine")
            frame_time = self.frame_time_for(scene)
            self.link_outage.failed(
                where, error, self.api.stats["writes"], started=started, frame_time=frame_time
            )
            if self.api.link_answers():
                lossy_tries += 1
                if lossy_tries >= SETUP_LOSSY_TRIES:
                    self.log.warning(
                        "%s lost writes %d times on a link that answers; keeping it as set up",
                        where,
                        lossy_tries,
                    )
                    # The card's own release may be among the lost writes, and
                    # its teardown marks nothing owed for the scene behind it.
                    if scene is self._card:
                        self._irq_release_owed = True
                    return True
                if self.stop_event.wait(SETUP_RETRY_S):
                    return False
            else:
                claimant = self._release_audio_for_wait(scene, announcing, where)
                if not self._wait_for_link(where, error, frame_time):
                    return False
            scene.keep_pick_for_resetup()
            try:
                scene.teardown()
            except Exception:
                self.log.exception("teardown of %r before its setup retry failed", scene.name)
            # As `safe_teardown` marks it, on the link that cost the setup its writes.
            if scene is not self._card:
                self._irq_release_owed = True
            # Not before the teardown: a half-set-up scene the link reaches
            # again can sound (a MIDI scene's reader drives the SID) while
            # another system holds the slot. A card does not claim it back for
            # the scene it announces: waiting here would hold the card's setup
            # on a slot that scene may never get, so the playlist resolves the
            # announced scene again when the card ends (`claim_lapsed`).
            if (
                claimant is not None
                and claimant is scene
                and not self.ensemble_coord.wait_for_audio_claim(claimant)
            ):
                return False

    def _release_audio_for_wait(
        self, scene: Scene, announcing: Scene | None, where: str
    ) -> Scene | None:
        """Release the ensemble audio slot held for `scene`, or for the
        scene it is `announcing` as an interstitial (`audio_claimant`), and
        return the scene to claim it back for. The wait for the link has no
        bound, and holding the slot through it would skip another system's
        audio-bearing scenes, or hold a single-scene one, for as long as
        this machine is unplugged. Claiming it back for `scene` itself can
        wait on the system that took it meanwhile, in line behind any
        system already waiting; for an announced scene it is left to the
        run loop (`claim_lapsed`)."""
        claimant = self.ensemble_coord.audio_claimant(scene, announcing)
        if claimant is None or not self.ensemble_coord.release_audio_claim(claimant):
            return None
        self.log.info("%s: releasing the ensemble audio slot until the link answers", where)
        return claimant

    def _wait_for_link(self, where: str, error: LinkError, frame_time: float) -> bool:
        """Ask the link every `SETUP_RETRY_S` until it answers (True) or
        `stop_event` fires (False), charging the wait to `link_outage`."""
        while True:
            waited_from = self.link_outage.now()
            if self.stop_event.wait(SETUP_RETRY_S):
                return False
            if self.api.link_answers():
                return True
            self.link_outage.failed(
                where,
                error,
                self.api.stats["writes"],
                started=waited_from,
                frame_time=frame_time,
            )

    def _log_scene_recording_metadata(self, scene: Scene) -> None:
        """Log a SCENE_CONFIG_JSON snapshot of this scene's coalesced
        settings, once per activation — the source for
        scripts/scene_config_to_description.py. No-op without a Config
        (self.config is only unset in tests that build a Playlist directly)."""
        if self.config is None:
            return
        from .recording_metadata import log_scene_recording_metadata

        log_scene_recording_metadata(scene, self.config, self.name)

    def _announced_by(self, scene: Scene) -> Scene | None:
        """The scene `scene` announces when it is the "UP NEXT" card still
        on screen, whose ensemble audio slot the card holds for it."""
        return self.scenes[self.index] if self.on_card and scene is self._card else None

    def drop_current(self) -> None:
        """Tear the current scene down and leave none, for a pause, a reload,
        a launched clip, a broadcast or the end of the run. A card dropped
        here never hands on to the scene it announces, so the audio slot
        claimed for that scene is released with it: nothing else releases it
        before that scene is set up and torn down."""
        scene = self.current
        if scene is None:
            return
        announced = self._announced_by(scene)
        self.safe_teardown(scene)
        self.current = None
        if announced is not None:
            self.ensemble_coord.release_audio_claim(announced)

    def safe_teardown(self, scene: Scene) -> None:
        self.transport.end_toggled_holds()
        self.menu.close_over(scene)
        # A disabled overlay is torn down too: disabling stops its per-frame
        # work, but what its setup hooked or started (a raster IRQ, a poll
        # thread) is still live until its teardown undoes it.
        for ov in getattr(scene, "overlays", ()):
            try:
                ov.teardown(self.api, scene)
            except Exception:
                self.log.exception("overlay %r teardown failed", ov.name)
        try:
            scene.teardown()
        except Exception:
            self.log.exception("teardown of %r failed", scene.name)
        self.fades.forget_picture(scene)
        # The card hooks nothing, and its setup already ran the release.
        if scene is not self._card:
            self._irq_release_owed = True
        # Runs even when teardown raised, so a crashing scene cannot strand the
        # conductor slot or the ensemble audio lock.
        self.ensemble_coord.release_scene(scene)
        if self._restore_after_teardown:
            self._restore_after_teardown = False
            self._irq_release_owed = False
            self._restore_machine()

    def _maybe_heartbeat(self, now: float) -> None:
        if self.heartbeat_interval <= 0:
            return
        if now - self._last_heartbeat < self.heartbeat_interval:
            return
        # The first call only establishes the baseline; a 0-second window is not
        # worth emitting.
        if self._last_heartbeat == 0.0:
            self._last_heartbeat = now
            self._last_stats = self.api.stats
            return
        s = self.api.stats
        dt = max(now - self._last_heartbeat, 1e-6)
        d_w = s["writes"] - self._last_stats["writes"]
        d_e = s["errors"] - self._last_stats["errors"]
        d_sk = s["skipped"] - self._last_stats["skipped"]
        d_by = s["bytes"] - self._last_stats["bytes"]
        name = self.current.name if self.current else "(none)"
        msg = (
            f"[{name}] writes={d_w / dt:.0f}/s errors={d_e / dt:.2f}/s "
            f"skipped={d_sk / dt:.0f}/s "
            f"bytes={d_by / dt / 1024.0:.0f}KiB/s"
        )
        # WARNING while errors are flowing, so a failing link stands out from
        # the routine heartbeat.
        if d_e / dt > 1.0:
            self.log.warning(msg)
        else:
            self.log.info(msg)
        self._last_stats = s
        self._last_heartbeat = now

    def _idle_pace(self, scene: Scene, next_deadline: float) -> float:
        """Pace one frame WITHOUT rendering — holds the current (frozen) frame
        while the menu is open and idle. VIC RAM retains the last
        scene+panel, so skipping the re-render keeps the panel rock-steady;
        events (nav keys, close, pause/skip) are still serviced each loop. The
        deadline advances by one frame_time so cadence resumes cleanly when the
        menu closes or an interaction forces a re-render."""
        frame_time = self.frame_time_for(scene)
        now = time.time()
        if now < next_deadline:
            self.stop_event.wait(timeout=next_deadline - now)
        return max(next_deadline + frame_time, time.time())

    def run_one_frame(self, scene: Scene, next_deadline: float) -> float:
        """Render one frame of `scene`. Returns the new next_deadline.

        Extracted from the inner loop of run() so the broadcast-interrupt
        path can drive a follower scene through the same render +
        overlay + heartbeat + frame-drop machinery without duplicating
        any of it. Skip/cycle events are honored against this scene
        (consistent with `self.current` being the active scene).

        A scene whose setup raised renders nothing: it ends here, after one
        frame's wait, so the playlist moves on at the usual pace."""
        if self.setup_failed(scene):
            scene.is_done = True
            self._frame_landed = False
            return self._idle_pace(scene, next_deadline)
        frame_time = self.frame_time_for(scene)
        with self.profiler.frame(scene.name):
            t0 = time.time()
            # A slow DMA push can put t0 past the deadline; natural pacing absorbs
            # that, and the catch-up below absorbs the rest.
            if t0 < next_deadline:
                with self.profiler.stage("wait"):
                    self.stop_event.wait(timeout=next_deadline - t0)
                t0 = time.time()

            # A copy: a backend may hand back its live dict.
            stats_before = dict(self.api.stats)

            # Before the scene composes, so the opening frames render
            # progressively brighter over live playback.
            self.fades.advance_fade_in(scene)
            # Before the scene renders, so a seek issued this tick is reflected in
            # the frame about to be composed.
            self.transport.tick(self, t0)
            if self._tempo_audio_drive:
                self._drive_tempo_from_audio(scene, t0)

            render_start = self.link_outage.now()
            still_active, link_failure = self._render_scene_frame(scene, t0)

            stats_after = self.api.stats
            self._frame_landed = (
                link_failure is None and stats_after["writes"] > stats_before["writes"]
            )
            if link_failure is not None:
                self.link_outage.failed(
                    *link_failure,
                    stats_after["writes"],
                    started=render_start,
                    frame_time=frame_time,
                )
            else:
                self.link_outage.frame_ok(stats_after["writes"])
            self.profiler.record_counts(
                writes=stats_after["writes"] - stats_before["writes"],
                bytes_=stats_after["bytes"] - stats_before["bytes"],
            )

            self._apply_frame_events(scene, still_active)

            self._maybe_heartbeat(t0)
            if self.profiler.emit_if_due(t0, self.log):
                # Same cadence as the profiler, so per-DMA-write latency says
                # whether `cpu_render` is CPU work or a producer blocked on the
                # network.
                latency_line = self.api.format_write_latency()
                if latency_line is not None:
                    self.log.info(latency_line)

        return self._advance_deadline(scene, next_deadline, frame_time)

    def _render_scene_frame(
        self, scene: Scene, t0: float
    ) -> tuple[bool, tuple[str, LinkError] | None]:
        """Render one frame of `scene` plus its direct-write overlays, under
        the cpu_render profiler stage. Returns the scene's still-active flag
        (False also when process_frame raised — a crashing scene advances)
        and the frame's first link failure, if any.

        A `LinkError` is the exception: the link to the machine is down, not
        the scene, so the frame is skipped and the scene stays active, and the
        next frame tries the link again. An overlay that raises one is skipped
        for this frame rather than disabled. `run_one_frame` hands the failure
        to `RenderLinkOutage`, which ends the outage only once a frame raises
        nothing and a write has landed since the last failure: a frame that
        sent nothing says nothing about the link, and an `_emit` failure is
        swallowed rather than raised.

        Overlays with PAINTS_INTO_BUFFERS are skipped here: they were already
        composed into the scene's screen+color buffers during
        scene.process_frame — calling process_frame again would race the
        scene write."""
        with self.profiler.stage("cpu_render"):
            link_failure: tuple[str, LinkError] | None = None
            try:
                still_active = scene.process_frame(t0)
            except LinkError as e:
                link_failure = f"scene {scene.name!r}", e
                still_active = True
            except Exception:
                self.log.exception("scene %r raised; advancing", scene.name)
                still_active = False
            for ov in getattr(scene, "overlays", ()):
                if getattr(ov, "disabled", False):
                    continue
                if getattr(ov, "PAINTS_INTO_BUFFERS", False):
                    continue
                try:
                    ov.process_frame(self.api, scene, t0)
                except LinkError as e:
                    if link_failure is None:
                        link_failure = f"overlay {ov.name!r} on {scene.name!r}", e
                except Exception:
                    self.log.exception("overlay %r raised on %r — disabling", ov.name, scene.name)
                    ov.disabled = True
        return still_active, link_failure

    def _apply_frame_events(self, scene: Scene, still_active: bool) -> None:
        """Resolve the scene's is_done for this frame, then honor the skip,
        display and cycle events against it. A failed display change can leave
        no current scene (`_change_display`).

        is_done defers while any overlay reports busy (e.g. BigText with an
        unfinished scroll-off) — but a CTRL skip still wins, forcing is_done
        regardless (see `_apply_skip` for a playlist of one scene). The skip
        apply is race-free because it runs *after* the
        is_done = not still_active assignment. Cycle is ignored during an
        interstitial transition — cycling the interstitial mid-flight would be
        confusing and it doesn't implement cycle_style anyway."""
        scene.is_done = not still_active
        self._content_done = not still_active
        self._next_file_due = False
        if scene.is_done and any(
            not getattr(ov, "disabled", False) and ov.is_busy()
            for ov in getattr(scene, "overlays", ())
        ):
            scene.is_done = False
        if self.skip_event.is_set():
            self._apply_skip(scene)
            self.skip_event.clear()
        if self.display_event.is_set():
            self.display_event.clear()
            if still_active and not scene.is_done:
                self._change_display(scene)
        if self.cycle_event.is_set():
            if not self.on_card:
                self._handle_cycle()
            self.cycle_event.clear()

    def _change_display(self, scene: Scene) -> bool:
        """Show the rest of `scene` in the next display mode it can use here,
        with its sound playing on, or held where a pause holds it. One that
        cannot stays in the mode it has.

        False when the scene did not come through: a link that took both the
        new mode's setup and the old one's sets it up from its start, once it
        answers, and any other error ends it, as one from its `process_frame`
        does."""
        try:
            switch = scene.display_switch
            mode = switch.next_mode(scene) if switch is not None else None
            if switch is None or mode is None:
                self.log.debug("display change ignored: %r has no other mode here", scene.name)
                return True
            self.menu.close_over(scene)
            if not scene.move_to_display(mode):
                return True
        except LinkError as e:
            self.log.warning(
                "the link failed while %r changed display mode (%s); setting it up again",
                scene.name,
                e,
            )
            held_slot = scene.__dict__.get("_audio_lock_held", False)
            self._set_up_again(scene, claim_audio=held_slot, after_restart=False)
            return False
        except Exception:
            self.log.exception("changing the display mode of %r failed; ending it", scene.name)
            scene.is_done = True
            return False
        self.fades.cancel_fade_in(scene)
        scene.target_fps = switch.target_fps(mode)
        if scene.held_at is None:
            self._set_nmi_rate_for(scene)
        self.log.info("display: %r → %s", scene.name, mode.name)
        self.post_osd(mode.name)
        self._log_scene_recording_metadata(scene)
        return True

    def _apply_skip(self, scene: Scene) -> None:
        if not self.single_scene:
            self.log.info("skip requested — advancing past %r", scene.name)
            scene.is_done = True
        elif scene is self.scenes[0] and scene.play_next_file():
            self.log.info("skip requested — playing another file after %r", scene.name)
            self._next_file_due = scene.is_done
        else:
            self.log.info("skip ignored — the only scene has no other file to play")
            return
        if scene.is_done:
            # A skip means "next now": abort the fade-in, end on one black frame.
            self.fades.cancel_fade_in(scene)
            self.fades.ended_via_skip = True

    def _advance_deadline(self, scene: Scene, next_deadline: float, frame_time: float) -> float:
        """Advance the pace deadline one frame; if we fell more than 2 frames
        behind, snap it forward (drop frames) so we don't burst to catch up.
        A large snap (seek catch-up / stream rebuffer) abnormally loads the
        bus, so the audio loop is told to hold its NMI rate steady through it
        instead of chasing the transient and gliding the pitch."""
        next_deadline += frame_time
        now = time.time()
        if now > next_deadline + 2 * frame_time:
            dropped = int((now - next_deadline) / frame_time)
            if dropped > 0:
                next_deadline += dropped * frame_time
                self.log.debug(
                    "[%s] dropped %d frame(s); behind by %.0fms",
                    scene.name,
                    dropped,
                    (now - next_deadline + frame_time) * 1000,
                )
                if self.audio is not None and dropped * frame_time >= _AUDIO_DISTURBANCE_DROP_S:
                    self.audio.note_playback_disturbance()
        return next_deadline

    def _drive_tempo_from_audio(self, scene: Scene, now: float) -> None:
        """Forward the current scene's analyzer BPM into the process-wide beat
        grid (`tempo_source = "audio"`). The live-input analyzer already runs a
        full TempoEstimator over its onsets, so we mirror that BPM into
        `self.tempo`; the grid integrates its own phase from it (see
        TempoClock.audio_drive). A scene with no feature stream (or an unlocked
        analyzer, bpm == 0) freezes the grid — no phantom tempo on a non-audio
        scene. Called every frame on the playlist thread; cheap in-memory work."""
        feats = scene.features()
        # Not `now`: that is the frame's wall clock, and the grid's taps and
        # MIDI bytes are stamped on the monotonic clock audio_drive defaults to.
        self.tempo.audio_drive(feats.bpm if feats is not None else 0.0)
        # Lock/loss transitions at INFO, the live BPM at DEBUG every ~2 s while
        # locked, so -v shows the grid tracking the beat.
        locked = self.tempo.running
        if locked != self._tempo_audio_locked:
            self._tempo_audio_locked = locked
            if locked:
                self.log.info("tempo: audio beat locked — %.1f BPM", self.tempo.bpm)
            else:
                self.log.info("tempo: audio beat lost — grid idle")
            self._tempo_audio_log_t = now
        elif locked and now - self._tempo_audio_log_t >= 2.0:
            self.log.debug(
                "tempo: audio beat %.1f BPM, phase %.2f", self.tempo.bpm, self.tempo.beat_phase
            )
            self._tempo_audio_log_t = now

    def _active_features(self) -> MusicModulation | None:
        """The currently-playing scene's live music features (None when there's
        no scene, or the scene has no music source). The WLED broadcaster polls
        this from its own thread — Scene.features() reads are self-synchronized
        (SID scenes take their own lock), so no extra locking is needed here.

        With `[wled].broadcast_tempo_fallback` on, a scene that reports no
        features (video/webcam/slideshow) falls back to the beat grid's
        `ClockModulationSource` while the tempo clock is running, so WLED keeps
        pulsing to the MIDI/tap tempo on non-SID scenes (Live DJ/VJ Phase 6). A
        SID-driven scene always wins — the fallback only fills a `None`."""
        scene = self.current
        feats = scene.features() if scene is not None else None
        if feats is None and self._wled_tempo_fallback and self.tempo.running:
            return self._clock_modulation.features()
        return feats

    def run(self) -> None:
        self._last_heartbeat = 0.0
        self.log.info(
            "playlist: starting (%d scene(s), default %.1f fps, heartbeat %.0fs)",
            len(self.scenes),
            self.default_target_fps,
            self.heartbeat_interval,
        )
        menu_enabled = self.menu_cfg is not None and getattr(self.menu_cfg, "enabled", False)
        for controller in (self.key_poller, self.vision_controller):
            if controller is not None:
                controller.start(
                    self.pause_event,
                    self.resume_event,
                    skip_event=self.skip_event,
                    cycle_event=self.cycle_event,
                    display_event=self.display_event,
                    pause_idled=self.pause_idled,
                    # The extra buffer read only happens when the menu is enabled.
                    menu_event=self.menu_event if menu_enabled else None,
                    menu_active=self.menu_active if menu_enabled else None,
                    menu_eligible=self.menu_eligible if menu_enabled else None,
                    nav_queue=self.nav_queue if menu_enabled else None,
                    program_owns_keyboard=self.program_owns_keyboard,
                )
        # Deadline-based pacing: each frame advances the deadline by one
        # `frame_time`, and a wall clock far behind it snaps the deadline forward,
        # dropping the missed frames rather than compounding lag.
        if self._wled is not None:
            self._wled.start()
        next_deadline = time.time()
        try:
            while not self.stop_event.is_set():
                if self.pause_event.is_set():
                    self._handle_pause()
                    next_deadline = time.time()
                    if self.stop_event.is_set():
                        break
                else:
                    # A resume asked for while playing would end the next pause
                    # as it began.
                    self.resume_event.clear()
                if self.reload_event.is_set():
                    self._apply_reload()
                    next_deadline = time.time()
                if self.broadcast_interrupt is not None and self.broadcast_interrupt.is_set():
                    self.ensemble_coord.handle_broadcast_interrupt()
                    next_deadline = time.time()
                    if self.stop_event.is_set():
                        break

                try:
                    self._advance()
                except Exception:
                    self.log.exception("playlist advance failed; aborting")
                    break
                # loop=False end-of-playlist: `_advance` has torn down the last
                # scene, cleared `current` and set `stop_event`. A stop while a
                # setup waited on the link leaves a scene that never finished
                # setting up, which must not render.
                if self.current is None or self.stop_event.is_set():
                    break

                self.menu.service()
                # Holding the last frame stops the post-render panel flickering
                # against a scene that redraws every tick; a changed value sets
                # `menu.repaint`, so the live preview still updates.
                if self.menu_active.is_set() and not self.menu.repaint:
                    self.menu.draw_panel()
                    next_deadline = self._idle_pace(self.current, next_deadline)
                    continue
                self.menu.repaint = self.menu.repaint_panel = False
                next_deadline = self.run_one_frame(self.current, next_deadline)
                if self.current is None:
                    break
                self._end_scene_if_machine_crashed(self.current)
                # A restart on the frame the scene ends sets nothing up again,
                # so it cannot loop and does not count toward the limit.
                ended = self.current.is_done or self._content_done
                if self.restart_watch.after_frame(self._frame_landed, counted=not ended):
                    if ended:
                        # The scene ended (or was skipped) on this frame, so
                        # the advance that follows sets the next one up; the
                        # restore waits for its teardown, as a re-setup's does.
                        # An overlay still scrolling off was lost with the
                        # machine, so it no longer holds the scene.
                        self.current.is_done = True
                        self.log.warning(
                            "the machine restarted as %r ended; putting its state back "
                            "once it is torn down",
                            self.current.name,
                        )
                        self._restore_after_teardown = True
                    else:
                        try:
                            self._set_up_again_after_restart()
                        except Exception:
                            self.log.exception(
                                "setting the scene up again after the machine restarted "
                                "failed; aborting"
                            )
                            break
                    next_deadline = time.time()
        except KeyboardInterrupt:
            self.log.info("interrupted")
        finally:
            if self._wled is not None:
                self._wled.stop()
            for controller in (self.key_poller, self.vision_controller):
                if controller is not None:
                    controller.stop()
            if self.current is not None:
                self.fades.cut_to_black(self.current)
            self.drop_current()

    def _handle_cycle(self) -> None:
        """Broadcast a style cycle to the current scene, its display mode,
        and every overlay attached to it.

        Three opt-in surfaces respond to SHIFT:
          * scene.cycle_style(api) — for scenes without a display_mode that
            still want their own SHIFT behavior (e.g. WaveformScene cycles
            the SID subtune).
          * scene.display_mode.cycle_style(api) — the usual path used by
            PETSCII style packs and the MCM/MHires palette modes.
          * each overlay.cycle_style(api, scene).

        Default cycle_style implementations return None, so opt-in
        modes/overlays are the only ones that actually rotate; the rest
        just ignore the request. Failures are logged but don't tear down
        the scene — a broken style cycle is way better than killing the
        playlist mid-stream."""
        if self.current is None:
            return
        labels: list[str] = []
        scene_cycle = getattr(self.current, "cycle_style", None)
        if callable(scene_cycle):
            try:
                new_style = scene_cycle(self.api)
            except Exception:
                self.log.exception(
                    "cycle_style failed on scene %r — leaving as-is", self.current.name
                )
                new_style = None
            if new_style is not None:
                labels.append(f"scene={new_style}")
        dm = getattr(self.current, "display_mode", None)
        if dm is not None:
            try:
                new_style = dm.cycle_style(self.api)
            except Exception:
                self.log.exception(
                    "cycle_style failed on %r display mode — leaving style as-is", self.current.name
                )
                new_style = None
            if new_style is not None:
                labels.append(f"display={new_style}")
        for ov in getattr(self.current, "overlays", ()):
            if getattr(ov, "disabled", False):
                continue
            try:
                ov_style = ov.cycle_style(self.api, self.current)
            except Exception:
                self.log.exception(
                    "cycle_style failed on overlay %r — leaving style as-is",
                    getattr(ov, "name", ov),
                )
                continue
            if ov_style is not None:
                labels.append(f"{ov.name}={ov_style}")
        if labels:
            self.log.info("cycle: %r → %s", self.current.name, ", ".join(labels))
        else:
            self.log.debug("cycle ignored: %r has no cyclable styles", self.current.name)

    def _handle_pause(self) -> None:
        """Hold the current scene in place until the pause ends, or, for a
        scene that cannot be held, tear it down and idle the machine."""
        # The web console can pause while the menu's own pause still waits for a
        # frame, and that one would then follow the resume.
        self.menu.pause_due = False
        scene = self.current
        paused_at = time.time()
        if scene is not None and self._freeze(scene):
            self._hold_frozen(scene, paused_at)
        else:
            self._pause_torn_down()

    def _freeze(self, scene: Scene) -> bool:
        """Whether `scene` is held. One whose freeze raised is: the pause was
        asked for, and `unfreeze` puts back whatever part of it took."""
        try:
            return scene.freeze()
        except Exception:
            self.log.exception("freezing %r failed; holding it as it is", scene.name)
            return True

    def _pause_ended(self) -> bool:
        """A skip, a jump (which sets the skip event), a reload and a broadcast
        all end a pause, besides a resume and a stop."""
        interrupt = self.broadcast_interrupt
        return (
            self.stop_event.is_set()
            or self.resume_event.is_set()
            or self.skip_event.is_set()
            or self.reload_event.is_set()
            or (interrupt is not None and interrupt.is_set())
        )

    def _hold_frozen(self, scene: Scene, paused_at: float) -> None:
        self.log.info("paused %r", scene.name)
        self.transport.end_toggled_holds()
        mode_paused_in = scene.display_mode
        scene.held_at = paused_at
        try:
            came_through = self._show_while_held(scene)
        finally:
            scene.held_at = None
        if came_through:
            self._let_go(scene, paused_at, new_mode=scene.display_mode is not mode_paused_in)
        self.pause_event.clear()
        self.resume_event.clear()

    def _show_while_held(self, scene: Scene) -> bool:
        """Wait for the pause to end, and show the held picture in the next
        display mode for each C= pressed meanwhile. False when the scene did
        not come through that (`_change_display`), which ends the pause."""
        redrawing = False
        while not self._pause_ended():
            if self.display_event.is_set():
                self.display_event.clear()
                if not self._change_display(scene):
                    return False
                redrawing = redrawing or scene.redraw_due
            if redrawing and not self._redraw_held(scene):
                return False
            self.stop_event.wait(timeout=PAUSE_POLL_S)
        return True

    def _redraw_held(self, scene: Scene) -> bool:
        """False when drawing the held picture failed, which ends the scene as
        a frame's error does. A link that is down is tried again on the next
        call."""
        try:
            scene.redraw_held()
        except LinkError as e:
            self.log.debug("the held picture of %r waits for the link: %s", scene.name, e)
        except Exception:
            self.log.exception("drawing the held picture of %r failed; ending it", scene.name)
            scene.is_done = True
            return False
        return True

    def _let_go(self, scene: Scene, paused_at: float, *, new_mode: bool) -> None:
        interrupt = self.broadcast_interrupt
        dropped_next = (
            self.stop_event.is_set()
            or self.reload_event.is_set()
            or (interrupt is not None and interrupt.is_set())
        )
        if dropped_next:
            return
        self.log.info("resuming %r", scene.name)
        try:
            if new_mode:
                # Not when C= changed it: the adaptive rate loop's wait for the
                # new mode's load to settle would run out during the pause.
                self._set_nmi_rate_for(scene)
            held_s = time.time() - paused_at
            for overlay in getattr(scene, "overlays", ()):
                overlay.unfreeze(held_s)
            scene.unfreeze(held_s)
        except Exception:
            self.log.exception("unfreezing %r failed; ending it", scene.name)
            scene.is_done = True

    def _pause_torn_down(self) -> None:
        """Tear down the current scene, idle the machine, and wait until either
        the resume signal fires or stop fires.

        We do NOT advance self.index — the same scene picks back up after
        the next `_advance()` call when we leave this method."""
        self.log.info("paused — press the Commodore key to resume")
        self.pause_idled.set()
        try:
            self._idle_until_resumed()
        finally:
            self.pause_idled.clear()

    def _idle_until_resumed(self) -> None:
        self.drop_current()
        self._release_leaked_irq_if_owed()
        try:
            # Leaves the kernal keyboard scan alive so $028D keeps updating for the
            # press that resumes. Backend-specific: the Ultimate resets to the
            # BASIC READY banner; the TeensyROM clears the screen but keeps the
            # display ON, since a bare reset lands at the TR menu and freezes $028D,
            # and blanking wedges the DMA on TR firmware before v0.9.
            self.api.pause_idle()
        except Exception:
            self.log.exception("pause_idle failed")

        # `stop_event.wait`, so SIGTERM can shortcut the pause.
        while not self.stop_event.is_set() and not self.resume_event.is_set():
            self.stop_event.wait(timeout=0.1)
        if self.stop_event.is_set():
            return

        self.log.info("resuming — reset + run clear loop")
        try:
            self.api.reset()
            self.stop_event.wait(1.0)
            self.api.run_basic_clear_loop()
            self.api.disable_case_switch()
        except Exception:
            self.log.exception("reset/clear during resume failed")
        self.pause_event.clear()
        self.resume_event.clear()
