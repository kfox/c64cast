"""The playlist session: build it, run it, tear it down.

Split out of :mod:`c64cast.app.cli` so a session's lifecycle is callable
independently of the one-shot CLI. ``cli`` composes these five steps in order
and maps their exceptions back to exit codes:

* :func:`validate_configs` — pure, hardware-free config checks.
* :func:`build_session` — open every system's hardware and build its stack.
* :func:`start_services` — the optional control plane / MIDI / WLED surfaces.
* :func:`run_foreground` — run the playlists to completion.
* :func:`teardown_session` — bring it all down, in the order teardown needs.

Signals are deliberately *not* installed here: ``signal.signal`` raises off
the main thread, so a caller that starts a session from a worker must install
its own handlers (see ``cli._run_session``) — but the handler *shape* they
install is shared via :func:`make_stop_signal_handler`.
"""

from __future__ import annotations

import argparse
import logging
import math
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from c64cast.audio import dac_curve_resolve
from c64cast.audio.audio import AUDIO_AVAILABLE, AudioStreamer
from c64cast.audio.audio_handlers import REU_AUDIO_BASE, REU_AUDIO_REGION_END
from c64cast.control.keyboard import CommodoreKeyPoller
from c64cast.control.vision import MediaPipeHandRecognizer, VisionController
from c64cast.hw import char_rom, hardware_palette, hw_provision
from c64cast.hw.api import InvalidPasswordError, RestAuthError, SocketDMAError
from c64cast.hw.backend import BackendSetupError, C64Backend, HardwareProfile, make_backend
from c64cast.hw.c64 import SCREEN, VIC
from c64cast.hw.teensyrom_dma import TRError
from c64cast.scenes.interstitial import default_factory as interstitial_factory
from c64cast.scenes.scenes import Scene
from c64cast.sid.sid_hw_config import restore_sid_config
from c64cast.video.modes_irq import reu_bytes_to_stage_bitmap, reu_stages_bitmap
from c64cast.video.palette import build_fade_lut
from c64cast.video.video import WebcamSource

from . import config as cfgmod
from . import paths, scene_factory
from .ensemble import Ensemble, SystemStack
from .fs_walk import claim_new_file
from .orchestrator import OrchestratorError
from .playlist import FollowerSceneFactory, Playlist
from .profiler import FrameProfiler, NullProfiler, set_profiler

if TYPE_CHECKING:
    from c64cast.video.framebuffer import Framebuffer
    from c64cast.video.preview import PreviewWindow, StreamRecorder

log = logging.getLogger("c64cast")


class StackBuildError(Exception):
    """Raised by build_stack when a per-system stack cannot be constructed.
    The user-facing diagnostic has already been logged; this just carries
    the exit code main() should return."""

    def __init__(self, exit_code: int):
        super().__init__(f"stack build failed (exit code {exit_code})")
        self.exit_code = exit_code


class SessionConfigError(Exception):
    """Raised by validate_configs when a config can't be run. Like
    StackBuildError it carries the exit code and its diagnostic is already
    logged — but it is raised before any hardware is touched, which is what
    lets a caller reject a config without disturbing a running session.

    ``detail`` is the same message validate_configs just logged, carried
    along so a caller with no access to the log (the web console) can still
    tell the user what was wrong."""

    def __init__(self, exit_code: int, detail: str = ""):
        super().__init__(detail or f"config validation failed (exit code {exit_code})")
        self.exit_code = exit_code
        self.detail = detail


class _Stoppable(Protocol):
    """The only thing teardown_session needs from the three optional
    process-wide surfaces (control plane, MIDI listener, WLED device).

    They are typed as this rather than ``Any`` because session.py is one of
    the modules ``mypy --strict`` covers: under ``Any`` a rename of ``stop()``
    on any of the three type-checks clean and fails at shutdown, which is the
    one moment where a failure costs the run its final reset."""

    def stop(self) -> None: ...


@dataclass
class Session:
    """One playlist session: every system's stack plus the process-wide
    surfaces that span them. Built by build_session, run by run_foreground,
    brought down by teardown_session."""

    args: argparse.Namespace
    loaded: cfgmod.LoadResult
    cfgs: list[cfgmod.Config]
    stacks: list[SystemStack]
    ensemble: Ensemble | None
    stop_event: threading.Event
    profiler: FrameProfiler | NullProfiler
    threads: list[threading.Thread] = field(default_factory=list)
    control_server: _Stoppable | None = None
    midi_control_listener: _Stoppable | None = None
    wled_device_server: _Stoppable | None = None
    # True for the one-shot CLI, False for a long-lived host that owns sessions.
    # Gates the surfaces assuming a terminal and a process to themselves: the
    # live-tune input() prompt, and the control plane whose port a host holds.
    interactive: bool = True
    # Monotonic across sessions in one process, so a log line or a state push can
    # say which run it belongs to.
    generation: int = 0


def _log_dma_setup_error(cfg: cfgmod.Config, e: SocketDMAError, *, role: str) -> None:
    """Emit a multi-line, user-actionable error covering both the
    'service disabled' and 'auth' cases. The role label disambiguates
    the render vs audio sockets in the log so the user knows which one
    failed if only one of them does."""
    log.error(
        "Could not open the U64 Socket DMA %s socket at %s:%d.",
        role,
        cfg.ultimate64.url,
        cfg.ultimate64.dma_port,
    )
    log.error("Underlying error: %s", e)
    log.error("Check, in order:")
    log.error(
        "  1. No other program is connected to the DMA service (another "
        "c64cast, a --serve daemon running a show); it answers one "
        "connection at a time"
    )
    log.error("  2. Menu -> F2 -> Network Settings -> Ultimate DMA Service -> Enabled")
    log.error("  3. Menu -> F2 -> Memory Configuration -> Command Interface -> Enabled")
    log.error(
        "     (both toggles must be on; the second one gates command "
        "dispatch even when the listening socket is open)"
    )
    log.error(
        "  4. If a network password is set on the U64, supply it via the "
        "C64CAST_DMA_PASSWORD env var or [ultimate64] dma_password."
    )
    log.error(
        "Save after changing either toggle; a service switched on starts "
        "within a few seconds, without a reboot."
    )


def _resolve_reu_available(cfg: cfgmod.Config, api: C64Backend) -> bool:
    """Decide whether [video].use_reu_staged = "auto" stages bitmap scenes
    through this system's REU: only when the setting is "auto" and the REU's
    size is known and holds the staging slots. The size comes from the
    TeensyROM's bring-up, or from `hw_provision.settle_reu` on an Ultimate,
    which --skip-probe skips. Logs the verdict so the chosen path is visible."""
    if cfg.video.use_reu_staged != "auto" or not api.profile.supports_reu:
        return False
    size = api.profile.reu_size_bytes
    if size is None:
        log.info(
            "[video].use_reu_staged = auto, but --skip-probe is set — "
            "keeping video on the host-DMA path (REU size unknown)."
        )
        return False
    if reu_stages_bitmap(api.profile):
        log.info(
            "[video].use_reu_staged = auto: %s REU (%d KiB) is running — "
            "double-buffering bitmap (hires/mhires) scenes via REU bank-swap; "
            "char modes stay on host-DMA.",
            api.profile.name,
            size >> 10,
        )
        return True
    log.info(
        "[video].use_reu_staged = auto: the %d KiB %s REU is smaller than the "
        "%d KiB the bitmap staging slots need — keeping video on the host-DMA path.",
        size >> 10,
        api.profile.name,
        reu_bytes_to_stage_bitmap(api.profile) >> 10,
    )
    return False


def _resolve_sampler_available(cfg: cfgmod.Config, api: C64Backend) -> bool:
    """Decide whether the U64 "Ultimate Audio" FPGA PCM sampler should back
    video-scene audio for this system, by asking the U64 whether it's exposed +
    routed (mirrors `_resolve_reu_available`).

    Returns False (→ the 4-bit DAC) unless [audio].backend is auto/sampler, or
    the machine cannot play the forced DAC in every display mode, AND
    the backend has the sampler (supports_sampler) AND a probe is allowed AND
    the firmware reports it available. `provision_sampler` runs BEFORE this in
    build_stack, so a box this run just enabled reads available. Any uncertainty
    (forced dac, --skip-probe, no-sampler backend, failed query, mapped-off)
    degrades to the DAC so audio is never silently silent."""
    if cfg.audio.backend == "dac" and api.profile.supports_dac_in_bitmap_modes:
        return False  # forced DAC ignores the probe entirely
    if not api.profile.supports_sampler:
        return False  # backend (e.g. TeensyROM) has no FPGA sampler
    if cfg.debug.skip_probe:
        log.info(
            "[audio].backend = %s, but --skip-probe is set — using the 4-bit "
            "DAC for video audio (sampler undetected).",
            cfg.audio.backend,
        )
        return False

    avail = hw_provision.sampler_is_available(api)
    if cfg.audio.backend == "dac":
        # Scene building warns, or refuses, where it matters: a config reload
        # or a performance clip can bring in the first such scene.
        return bool(avail)
    if avail:
        log.info(
            "[audio].backend = %s: Ultimate Audio sampler available — "
            "high-fidelity video audio (FPGA PCM, off the C64 bus).",
            cfg.audio.backend,
        )
        # Only an Ultimate II+ carries the emulated-SID mixer surface.
        if api.profile.supports_emusid_mixer and hw_provision.wants_sampler(cfg)[0]:
            log.warning(
                "video audio plays from the Ultimate II+'s own audio jack, not "
                'the C64\'s audio output; [audio].backend = "dac" plays it '
                "there instead, at 4 bits, in the petscii and mcm modes.",
            )
        return True
    if avail is None:
        log.warning(
            "[audio].backend = %s: could not read the Ultimate Audio sampler "
            "state — using the 4-bit DAC for video audio.",
            cfg.audio.backend,
        )
    else:
        log.info(
            "[audio].backend = %s: Ultimate Audio sampler not available "
            "(map disabled / mixer muted / firmware lacks it) — using the "
            "4-bit DAC for video audio.",
            cfg.audio.backend,
        )
    return False


def _coerce_reu_for_backend(cfg: cfgmod.Config, api: C64Backend) -> None:
    """Disable the REU-staged audio/video opt-ins the backend's REU can't run:
    `_coerce_reu_pump_for_backend` then `_coerce_reu_staged_for_backend`."""
    _coerce_reu_pump_for_backend(cfg, api)
    _coerce_reu_staged_for_backend(cfg, api)


def _describe_reu(profile: HardwareProfile) -> str:
    if profile.reu_size_bytes is None:
        return "is off or could not be read"
    return f"has {profile.reu_size_bytes >> 10} KiB"


def _coerce_reu_pump_for_backend(cfg: cfgmod.Config, api: C64Backend) -> None:
    """Turn `[audio].use_reu_pump` off (in place — config dataclasses are
    mutable) where the pump cannot run, for the host-DMA NMI DAC path instead:
    a REU whose registers the host cannot program (the pump's bring-up sets its
    first transfer up over host DMA, which the TeensyROM's REU emulation never
    sees), or one that is off or smaller than the region a track is preloaded
    into. Runs before the audio streamer is built, so it reads capabilities
    that do not wait on the bring-up."""
    if not cfg.audio.use_reu_pump:
        return
    if not api.profile.reu_host_rec:
        log.warning(
            "[audio].use_reu_pump needs REU registers the host can program; the "
            "%s backend's REU answers only the C64 — using the host-DMA NMI DAC "
            "path instead",
            cfg.hardware.backend,
        )
    elif not api.profile.reu_holds(REU_AUDIO_BASE, REU_AUDIO_REGION_END):
        log.warning(
            "[audio].use_reu_pump needs %d KiB of REU; the %s backend's REU %s — "
            "using the host-DMA NMI DAC path instead",
            api.profile.reu_bytes_needed(REU_AUDIO_BASE, REU_AUDIO_REGION_END) >> 10,
            cfg.hardware.backend,
            _describe_reu(api.profile),
        )
    else:
        return
    cfg.override_for_run("audio", "use_reu_pump", False)


def _coerce_reu_staged_for_backend(cfg: cfgmod.Config, api: C64Backend) -> None:
    """Fit an explicit `[video].use_reu_staged = true` to the backend's REU, in
    place. With no REU, or one too small for the bitmap staging slots, it
    falls back to the host-DMA video path. Where the host cannot program the
    REU's registers (the TeensyROM), the char modes' REU push cannot run, so
    it becomes "auto": bitmap modes stage, char modes stay on host DMA.
    `"auto"` already self-heals via `_resolve_reu_available`.

    The TeensyROM's REU is found by its bring-up, so `build_stack` runs this
    after `run_basic_clear_loop`."""
    if cfg.video.use_reu_staged is not True:
        return
    if not reu_stages_bitmap(api.profile):
        log.warning(
            "[video].use_reu_staged = true needs %d KiB of REU for its staging "
            "slots; the %s backend's REU %s — using the host-DMA video path instead",
            reu_bytes_to_stage_bitmap(api.profile) >> 10,
            cfg.hardware.backend,
            _describe_reu(api.profile),
        )
        cfg.override_for_run("video", "use_reu_staged", False)
    elif not api.profile.reu_host_rec:
        log.info(
            "[video].use_reu_staged = true: the %s backend's REU answers only the "
            "C64, so bitmap modes stage through it and char modes stay on host DMA",
            cfg.hardware.backend,
        )
        cfg.override_for_run("video", "use_reu_staged", "auto")


def _coerce_reu_for_transport(cfg: cfgmod.Config, midi_cfg: cfgmod.MidiControlCfg) -> None:
    """Disable [audio].use_reu_pump on `cfg` when `midi_cfg` has any
    transport.* action mapped (MIDI live-tune Phase 2 — DJ-style seek/pause/
    loop control of a playing video).

    `midi_cfg` is passed explicitly rather than read off `cfg.midi_control`
    because [midi_control] is process-wide, not per-system-cascaded (like
    [control] — see validate_midi_control_cfg's docstring): in ensemble mode
    the config that actually drives the listener is `loaded.master_midi_control`,
    not any per-system `cfg.midi_control`. The caller resolves the right one
    (mirrors the `loaded.master_midi_control if loaded.is_ensemble else
    cfgs[0].midi_control` pattern used to build the real listener).

    The REU-pump audio path pre-decodes a video's entire soundtrack up front
    and streams it from a C64-side ring on its own clock, independent of
    which video frame is currently displayed — it has no notion of "splice
    to a new position." The transport escape valve (VideoScene._touch_transport
    -> AVFileSource.set_muted) only reaches the host-DMA audio path (it drops
    packets AVFileSource would otherwise emit), so a REU-pumped soundtrack
    would keep playing on its own untouched timeline while the video jumps
    around on a seek/loop/pause. Coerce it off (in place) so the host-DMA NMI
    DAC path is used instead — same "force off + log" shape as
    _coerce_reu_for_backend, but for an incompatible *feature combination*
    rather than a missing capability.

    Must run before the shared AudioStreamer is constructed (see
    build_stack) — use_reu_pump is a constructor arg baked into that instance,
    not something a later per-scene build_scene call can retroactively
    change. [video].use_reu_staged (the REU bank-swap BITMAP push) is a
    separate, orthogonal mechanism — it only affects how the current frame
    reaches C64 memory, not which frame is current, so it's unaffected by
    transport and left as configured."""
    if not midi_cfg.enabled:
        return
    if not any(
        isinstance(entry, dict) and str(entry.get("action", "")).startswith("transport.")
        for entry in midi_cfg.cc_map
    ):
        return
    if cfg.audio.use_reu_pump:
        log.info(
            "[audio].use_reu_pump is incompatible with [midi_control] transport.* "
            "actions (no seek/splice support) — using the host-DMA NMI DAC "
            "path instead"
        )
        cfg.override_for_run("audio", "use_reu_pump", False)


def _open_backend(cfg: cfgmod.Config, name: str) -> C64Backend:
    """Connect the hardware backend and (unless --skip-probe) verify it is
    reachable. Raises StackBuildError with the exit code build_stack's caller
    expects. It releases only what it opened itself (the backend, when the
    probe or the sample-rate check against the resolved system fails); everything build_stack had already acquired comes down
    through build_stack's own unwind ladder."""
    try:
        api = make_backend(cfg)
    except SocketDMAError as e:
        _log_dma_setup_error(cfg, e, role="render")
        raise StackBuildError(4) from e
    except (InvalidPasswordError, BackendSetupError) as e:
        log.error("Could not connect to the C64 hardware (%s): %s", name, e)
        raise StackBuildError(4) from e
    except TRError as e:
        log.error(
            "TeensyROM connect failed (%s): %s. Check the cable / "
            "serial port (transport=serial) or 'Enable TCP Listener' "
            "+ host (transport=tcp).",
            name,
            e,
        )
        raise StackBuildError(4) from e

    if not cfg.debug.skip_probe:
        try:
            status = api.probe()
        except RestAuthError as e:
            log.error("Could not use the C64 hardware (%s): %s", name, e)
            api.close()
            raise StackBuildError(4) from e
        if status is None:
            log.error(
                "Could not reach the C64 hardware (%s backend) — check "
                "power, connection, and config. (use --skip-probe to "
                "bypass)",
                cfg.hardware.backend,
            )
            api.close()
            raise StackBuildError(2)
        log.info("%s reachable: %s", cfg.hardware.backend, status)
        if identity := api.describe_device(detailed=log.isEnabledFor(logging.DEBUG)):
            log.info("connected device: %s", identity)
        # One cheap REST call downgrades capability flags the family profile
        # claims optimistically (a U2+ has no multi-SID config surface). Under
        # --skip-probe they stay optimistic and per-call error handling absorbs it.
        api.refine_capabilities()
    hw_provision.resolve_system(cfg, api)
    # The load-time check could only assume NTSC for "auto", and PAL's ceiling is lower.
    try:
        scene_factory.validate_nmi_sample_rate(cfg)
    except cfgmod.ConfigError as e:
        log.error("%s", e)
        api.close()
        raise StackBuildError(5) from e
    # Before anything renders: every color decision is a distance against these 16.
    hw_provision.resolve_palette(cfg, api)
    return api


_STARTUP_FADE_STEPS = 8
_STARTUP_FADE_STEP_S = 0.04


def _fade_to_black(api: C64Backend) -> None:
    """Fade whatever the machine is showing to black, from its own colors. Only
    the border, background and color RAM fade, which is all of a text screen; on a
    link that can't read them back, the border and background go straight to
    black and the text keeps its colors."""
    border_and_background = text = None
    if api.profile.supports_read:
        border_and_background = api.read_memory(VIC.D020_BORDER, 2)
        text = api.read_memory(SCREEN.COLOR_RAM, SCREEN.N_CELLS)
    if border_and_background is None or text is None:
        api.write_regs(f"{VIC.D020_BORDER:04X}", 0, 0)
        api.flush()
        return
    for step in range(_STARTUP_FADE_STEPS - 1, -1, -1):
        lut = build_fade_lut(step / _STARTUP_FADE_STEPS)
        api.write_regs(
            f"{VIC.D020_BORDER:04X}", *(int(lut[c & 0x0F]) for c in border_and_background)
        )
        api.write_memory_file(f"{SCREEN.COLOR_RAM:04X}", bytes(int(lut[c & 0x0F]) for c in text))
        api.flush()
        time.sleep(_STARTUP_FADE_STEP_S)


def _warn_if_menu_open(api: C64Backend) -> None:
    """Warn once, after the bring-up reset, when the Ultimate menu is still
    open. That reset closes a Freeze-style menu but not an HDMI overlay, which
    takes the keyboard and covers part of the picture."""
    if api.profile.supports_menu_screen and api.read_menu_screen() is not None:
        log.warning(
            "the Ultimate menu is open on the machine: it takes the keyboard and "
            "covers part of the picture until you close it (RUN/STOP or the menu button)"
        )


def _build_audio(
    cfg: cfgmod.Config, api: C64Backend, dac_curve: dac_curve_resolve.DacCurve
) -> AudioStreamer:
    """The shared $D418 DAC streamer for a run with audio enabled, playing
    through ``dac_curve`` — the system-aware [audio].dac_curve
    ("auto"/"calibrated") already resolved for this backend + any per-unit
    calibration."""
    if dac_curve.label != cfg.audio.dac_curve:
        log.info("audio: dac_curve %s → %s", cfg.audio.dac_curve, dac_curve.label)
    return AudioStreamer(
        api,
        cfg.audio.sample_rate,
        cfg.ultimate64.system,
        dither=cfg.audio.dither,
        digi_boost=cfg.audio.digi_boost,
        dac_curve=dac_curve.label,
        dac_table=dac_curve.table,
        sid_filter_cutoff=cfg.audio.sid_filter_cutoff,
        use_reu_pump=cfg.audio.use_reu_pump,
        reu_pump_governor=cfg.audio.reu_pump_governor,
        host_dma_servo=cfg.audio.host_dma_servo,
        nmi_rate_adaptive=cfg.audio.nmi_rate_adaptive,
        dsp_params=cfg.dsp.to_params(),
    )


def _build_input_controls(
    cfg: cfgmod.Config, api: C64Backend, source: WebcamSource | None, name: str
) -> tuple[CommodoreKeyPoller | None, VisionController | None]:
    """The two physical control surfaces: the Commodore-key poller (needs a
    read-capable backend) and the optional webcam gesture controller."""
    # The poller reads $028D over the wire, so a backend that cannot read C64
    # memory has no physical-keyboard control; the HTTP control plane stands in.
    key_poller = CommodoreKeyPoller(api, name=name) if api.profile.supports_read else None
    if key_poller is None:
        log.info(
            "%s: physical-keyboard control unavailable (no memory read) "
            "— use the control plane for pause/resume/skip",
            name,
        )

    # Reads the shared camera rather than C64 memory, so it works on any backend.
    # A camera build_stack could not open, or a missing mediapipe dep or model
    # file, degrades to "no gesture control".
    vision_controller: VisionController | None = None
    if cfg.vision.enabled and source is not None:
        try:
            recognizer = MediaPipeHandRecognizer(
                cfg.vision.model_path,
                num_hands=cfg.vision.num_hands,
                min_detection_confidence=cfg.vision.min_detection_confidence,
                min_tracking_confidence=cfg.vision.min_tracking_confidence,
            )
            vision_controller = VisionController(
                source,
                recognizer,
                poll_interval_s=cfg.vision.poll_interval_s,
                hold_threshold_s=cfg.vision.hold_threshold_s,
                gesture_cooldown_s=cfg.vision.gesture_cooldown_s,
                gesture_dwell_s=cfg.vision.gesture_dwell_s,
                pinch_threshold=cfg.vision.pinch_threshold,
                swipe_velocity=cfg.vision.swipe_velocity,
                mirror=cfg.vision.mirror,
                name=name,
            )
            log.info("%s: vision gesture control enabled", name)
        except RuntimeError as e:
            log.error("vision control disabled: %s", e)
    return key_poller, vision_controller


def _detach_framebuffer(api: C64Backend, framebuffer: Framebuffer | None) -> None:
    """Stop shadowing DMA and REU writes into ``framebuffer``. A no-op when
    there is none, and idempotent, so both the build-failure path and
    teardown_stack can call it."""
    if framebuffer is not None:
        api.remove_write_listener(framebuffer.on_write)
        api.remove_reu_write_listener(framebuffer.on_reu_write)


#: Bounds the `-2`, `-3`, … search, which costs a file creation per step.
_MAX_RECORDING_NAME_ATTEMPTS = 1000


def _claim_recording_path(spelled: str, recording_dir: Path | None) -> Path:
    """The file this run records to, created empty so nothing else can claim
    it: `spelled` as written, or only its name under `recording_dir`, and never
    a file that already exists."""
    path = Path(paths.expand_user(spelled))
    if recording_dir is not None:
        recording_dir.mkdir(parents=True, exist_ok=True)
        path = recording_dir / path.name
    target = claim_new_file(path, _MAX_RECORDING_NAME_ATTEMPTS)
    if target.name != path.name:
        log.info("recording: %s already exists; recording to %s", path, target)
    return target


def _build_preview_and_recording(
    cfg: cfgmod.Config,
    api: C64Backend,
    name: str,
    *,
    is_ensemble: bool,
    recording_dir: Path | None = None,
) -> tuple[Framebuffer | None, PreviewWindow | None, StreamRecorder | None]:
    """Optional local preview window + stream recorder. Both share a
    Framebuffer that shadows U64 memory writes via api listeners.

    ``recording_dir`` is the web console host's: a show it starts keeps only
    the file name of its ``[recording].path``.

    A framebuffer with no surviving consumer is detached again before
    returning: the write listener costs a shadow-memory update on every DMA
    write for the rest of the run, and nothing else in the tree reads it."""
    framebuffer: Framebuffer | None = None
    preview_window: PreviewWindow | None = None
    recorder: StreamRecorder | None = None
    if cfg.preview.enabled or cfg.recording.enabled:
        from c64cast.video.framebuffer import Framebuffer as _FB

        framebuffer = _FB(charset_path=cfg.preview.charset_path)
        api.add_write_listener(framebuffer.on_write)
        api.add_reu_write_listener(framebuffer.on_reu_write)
    if cfg.preview.enabled:
        assert framebuffer is not None
        from c64cast.video.preview import PreviewWindow as _PW

        # Constructed but not opened: HighGUI windows are created and serviced on
        # the main thread, in `_pump_previews_until_done`. HighGUI keys windows by
        # title, so an ensemble needs one title per system.
        preview_window = _PW(
            framebuffer,
            fps=cfg.preview.fps,
            scale=cfg.preview.scale,
            title=f"c64cast preview - {name}" if is_ensemble else "c64cast preview",
        )
    if cfg.recording.enabled:
        assert framebuffer is not None
        target: Path | None = None
        try:
            from c64cast.video.preview import StreamRecorder as _SR

            target = _claim_recording_path(
                cfgmod.resolve_recording_path(cfg.recording, name, is_ensemble=is_ensemble),
                recording_dir,
            )
            recorder = _SR(
                framebuffer,
                str(target),
                fps=cfg.recording.fps,
                scale=cfg.recording.scale,
                fourcc=cfg.recording.fourcc,
            )
            recorder.start()
        except (RuntimeError, OSError, LookupError) as e:
            if target is not None:
                target.unlink(missing_ok=True)
            recorder = None
            log.error("recording disabled: %s", e)
    if preview_window is None and recorder is None:
        _detach_framebuffer(api, framebuffer)
        framebuffer = None
    return framebuffer, preview_window, recorder


class ReleaseInterrupts:
    """Runs release steps and decides what a Ctrl+C during them means.

    One instance spans a whole teardown — every stack ``build_session``
    unwinds, or every stack ``teardown_session`` releases — so the count is
    the operator's, not one stack's. The first interrupt while releasing means
    "hurry": it is remembered, and every remaining step still runs, because a
    skipped reset or ``api.close`` leaves the machine held. The next one is the
    hard stop: it is re-raised at once and every later step is skipped.
    :meth:`raise_pending` re-raises the remembered interrupt once the release
    is done. Shared by teardown_stack and by build_stack's failure unwind,
    which release the same resources in the same way."""

    def __init__(self) -> None:
        self._pending: BaseException | None = None
        self._stopped = False

    def step(self, name: str, label: str, fn: Callable[[], object]) -> None:
        """Run one release step, logging and swallowing an ordinary failure so
        it can't strand the steps under it."""
        if self._stopped:
            return
        # Whatever interrupt leaves a step is the hard stop, including one that
        # lands while the "hurry" warning is being logged: marked anywhere
        # narrower, that one escaped unmarked, so the stacks under it still
        # ran every step and raise_pending hid it behind the older interrupt.
        try:
            self._run(name, label, fn)
        except KeyboardInterrupt:
            self._stopped = True
            raise

    def _run(self, name: str, label: str, fn: Callable[[], object]) -> None:
        # Nested so a Ctrl+C that lands while a failure is being logged is
        # counted like one inside fn(); as a sibling handler it would escape
        # uncounted and end teardown_stack's loop.
        try:
            try:
                fn()
            except Exception:
                log.exception("[%s] %s failed", name, label)
        except KeyboardInterrupt as e:
            if self._pending is not None:
                log.warning(
                    "[%s] interrupted again during %s; stopping now, without the "
                    "remaining release steps",
                    name,
                    label,
                )
                raise
            self._pending = e
            log.warning(
                "[%s] interrupted during %s; finishing the release steps "
                "(interrupt again to stop at once)",
                name,
                label,
            )

    def raise_pending(self) -> None:
        """Re-raise the interrupt :meth:`step` remembered, if any. Not after a
        hard stop: that interrupt is already propagating, and raising the older
        one in its place would hide it."""
        if self._pending is not None and not self._stopped:
            raise self._pending


def _restore_after_machine_restart(
    cfg: cfgmod.Config,
    api: C64Backend,
    dac_curve: dac_curve_resolve.DacCurve | None,
    *,
    name: str,
    stop: threading.Event,
) -> None:
    """Put back what a restart of the machine mid-run took from it: the
    live+volatile configuration `build_stack` provisioned and the idle BASIC
    loop. The originals the run restores at teardown were recorded before
    the restart, and a restart reverts the machine to the same saved
    values, so what each provisioner returns here is not kept.

    Unlike at startup, a step that fails is logged and the next one runs:
    failing the run here would end a show the scene can still come back
    in. A stop skips the steps left, because the session's teardown only
    waits a bounded time for the playlist thread, and a provision landing
    after its matching restore would outlive the run."""
    steps: tuple[tuple[str, Callable[[], object]], ...] = (
        ("REU", lambda: hw_provision.provision_reu(api, cfg)),
        ("sampler", lambda: hw_provision.provision_sampler(api, cfg)),
        ("master volume", lambda: hw_provision.provision_master_volume(api, cfg)),
        ("video output", lambda: hw_provision.provision_video_output(api, cfg)),
        (
            "DAC chip model",
            lambda: (
                dac_curve_resolve.provision_calibrated_chip_model(api, dac_curve)
                if dac_curve is not None
                else None
            ),
        ),
        # The clear loop's run_prg resets the machine itself, which also re-runs
        # the KERNAL's PAL/NTSC detection against any video timing set above.
        ("BASIC clear loop", api.run_basic_clear_loop),
        ("case switch", api.disable_case_switch),
    )
    for label, fn in steps:
        if stop.is_set():
            log.info("[%s] stopping; skipping the rest of the restore after the restart", name)
            return
        try:
            fn()
        except Exception:
            log.exception("[%s] restoring the %s after the machine restarted failed", name, label)


def build_stack(
    cfg: cfgmod.Config,
    name: str,
    *,
    stop_event: threading.Event,
    profiler: FrameProfiler | NullProfiler,
    is_ensemble: bool = False,
    config_path: str | None = None,
    interrupts: ReleaseInterrupts | None = None,
) -> SystemStack:
    """Construct one system's full runtime stack (api + audio + source +
    playlist + preview/recording). Raises StackBuildError on any failure
    that should terminate the process; the user-facing message is logged
    before the raise. The caller is responsible for tearing down whatever
    stacks succeeded if a later one fails.

    Every resource is registered on one unwind ladder as it is acquired, so
    a failure anywhere in the build releases exactly what came up — in
    reverse of acquisition, one guarded step each, the way teardown_stack
    releases them on the success path. On success the ladder is popped and
    the returned SystemStack owns them instead. ``interrupts`` is the caller's
    when this build is one step of a larger teardown (see
    :class:`ReleaseInterrupts`); the caller then re-raises what it holds."""
    release = interrupts if interrupts is not None else ReleaseInterrupts()
    try:
        with ExitStack() as unwind:
            stack = _acquire_stack(
                unwind,
                release,
                cfg,
                name,
                stop_event=stop_event,
                profiler=profiler,
                is_ensemble=is_ensemble,
                config_path=config_path,
            )
            unwind.pop_all()
    finally:
        if interrupts is None:
            release.raise_pending()
    return stack


@dataclass
class _OpenedStack:
    """What :func:`_open_stack` has acquired for one system: the camera and the
    backend link, and the DAC curve resolved against that link. Nothing has
    been written to the machine yet."""

    cfg: cfgmod.Config
    name: str
    source: WebcamSource | None
    api: C64Backend
    dac_curve: dac_curve_resolve.DacCurve | None


def _acquire_stack(
    unwind: ExitStack,
    release: ReleaseInterrupts,
    cfg: cfgmod.Config,
    name: str,
    *,
    stop_event: threading.Event,
    profiler: FrameProfiler | NullProfiler,
    is_ensemble: bool,
    config_path: str | None,
) -> SystemStack:
    """build_stack's body, with every acquisition registered on ``unwind``.

    Split out so the ladder can be a `with` block one level up: this half
    only has to remember to register what it opens, and nothing has to
    remember the release order. :func:`build_session` runs the two halves
    itself, opening every system before provisioning any."""
    opened = _open_stack(unwind, release, cfg, name)
    return _provision_stack(
        unwind,
        release,
        opened,
        stop_event=stop_event,
        profiler=profiler,
        is_ensemble=is_ensemble,
        config_path=config_path,
    )


def _open_stack(
    unwind: ExitStack, release: ReleaseInterrupts, cfg: cfgmod.Config, name: str
) -> _OpenedStack:
    """First half of a stack build: open the camera and the backend, and resolve
    the DAC curve, registering each on ``unwind``.

    Everything here can fail for a reason the config or the host decides, and
    nothing here writes to the machine, so :func:`build_session` runs it for
    every system before :func:`_provision_stack` touches any of them: a
    failure in a later system then costs no earlier system its HDMI mode
    switch or its reset."""

    def release_on_failure(label: str, fn: Callable[[], object]) -> None:
        unwind.callback(release.step, name, label, fn)

    # Opened only when something needs it, so a blank/waveform-only playlist runs
    # on a box with no webcam (or with camera permission denied). Clips count as
    # well: `type` defaults to "webcam" in [[performance.clips]], and the clip
    # factory below closes over `source`, so a None there makes that pad raise at
    # launch and die silently inside PerformanceSession's background build.
    needs_webcam = (
        scene_factory.falls_back_to_webcam(cfg)
        or any(s.type == "webcam" for s in cfg.scenes)
        or any(cfgmod.clip_scene_type(c) == "webcam" for c in cfg.performance.clips)
    )
    needs_camera = needs_webcam or cfg.vision.enabled
    source: WebcamSource | None = None
    if needs_camera:
        try:
            source = WebcamSource(cfg.video.device)
        except RuntimeError as e:
            if needs_webcam:
                log.error("%s", e)
                raise StackBuildError(1) from e
            log.warning("vision control disabled: %s", e)
        else:
            release_on_failure("camera release", source.release)
    else:
        log.debug("no webcam or vision scenes — skipping video device init")

    api = _open_backend(cfg, name)
    release_on_failure("API close", api.close)

    # Before any provisioning, this system's or another's, so a 'calibrated'
    # curve with no table fails without switching the HDMI mode or resetting
    # the machine only for the unwind to switch it back. It reads the SID
    # socket map and the calibration file, which provisioning does not change.
    dac_curve: dac_curve_resolve.DacCurve | None = None
    if cfg.audio.enabled:
        try:
            dac_curve = dac_curve_resolve.resolve_dac_curve_for_backend(cfg, be=api)
        except ValueError as e:
            log.error("%s", e)
            raise StackBuildError(3) from e

    return _OpenedStack(cfg=cfg, name=name, source=source, api=api, dac_curve=dac_curve)


def _provision_stack(
    unwind: ExitStack,
    release: ReleaseInterrupts,
    opened: _OpenedStack,
    *,
    stop_event: threading.Event,
    profiler: FrameProfiler | NullProfiler,
    is_ensemble: bool,
    config_path: str | None,
    recording_dir: Path | None = None,
) -> SystemStack:
    """Second half of a stack build: provision the machine, build the scenes
    and the playlist, and return the stack, registering what it sets up on
    ``unwind``. Scene construction stays here because it needs what
    provisioning found (`reu_available`, `sampler_available`).

    `is_ensemble=True` propagates into `scenes_from_config` so live
    scenes (webcam, blank) are built with audio suppressed — the
    ensemble audio lock arbitrates which system drives the SID."""
    cfg, name, source, api, dac_curve = (
        opened.cfg,
        opened.name,
        opened.source,
        opened.api,
        opened.dac_curve,
    )

    def release_on_failure(label: str, fn: Callable[[], object]) -> None:
        unwind.callback(release.step, name, label, fn)

    # First, so the machine is black through the slow provisioning below and the
    # reset after it: the KERNAL leaves the colors alone until late in its boot.
    # A build that fails from here on would otherwise leave a black screen.
    release_on_failure("reset", api.reset)
    _fade_to_black(api)

    # Enable or grow the U64 REU, live and volatile, for runs that use it;
    # restored in `teardown_stack`. Before `settle_reu`, whose read-back is what
    # the pump check here and the staging decisions below go by.
    reu_restore = hw_provision.provision_reu(api, cfg)
    release_on_failure("REU restore", lambda: hw_provision.restore_reu(api, reu_restore))
    hw_provision.settle_reu(api, cfg)
    _coerce_reu_pump_for_backend(cfg, api)
    # Map $DF20 + unmute the Sampler mixer, live and volatile, when a video scene
    # will use it. Before `_resolve_sampler_available`; restored at teardown.
    sampler_restore = hw_provision.provision_sampler(api, cfg)
    release_on_failure(
        "sampler restore", lambda: hw_provision.restore_sampler(api, sampler_restore)
    )
    # Firmware 3.15's Vol Master multiplies every source, so OFF silences the
    # run whatever the per-source levels say. Before `_resolve_sampler_available`,
    # which counts a muted master as "not audible".
    master_volume_restore = hw_provision.provision_master_volume(api, cfg)
    release_on_failure(
        "master volume restore",
        lambda: hw_provision.restore_master_volume(api, master_volume_restore),
    )
    # Once per run, because every switch changes the HDMI output mode and costs
    # the capture device a re-lock. Here, and not later, because the C64 reset
    # that follows re-runs the KERNAL's PAL/NTSC autodetect against the new
    # timing and must precede any scene painting.
    video_output_restore = hw_provision.provision_video_output(api, cfg)
    release_on_failure(
        "video output restore",
        lambda: hw_provision.restore_video_output(api, video_output_restore),
    )
    if video_output_restore is not None and api.profile.supports_reset:
        api.reset()
    audio: AudioStreamer | None = None
    dac_model_restore: dict[tuple[str, str], str] | None = None
    if dac_curve is not None:
        audio = _build_audio(cfg, api, dac_curve)
        release_on_failure("audio shutdown", audio.close)
        dac_model_restore = dac_curve_resolve.provision_calibrated_chip_model(api, dac_curve)
    release_on_failure(
        "DAC chip model restore", lambda: restore_sid_config(api, dac_model_restore or {})
    )

    # Before the REU-staging decisions and the scenes, because the TeensyROM's
    # REU runs only once this launch has started it.
    log.info("%s: reset + run BASIC clear loop", cfg.hardware.backend)
    api.reset()
    time.sleep(1)
    api.run_basic_clear_loop()
    _warn_if_menu_open(api)

    _coerce_reu_staged_for_backend(cfg, api)
    reu_available = _resolve_reu_available(cfg, api)
    sampler_available = _resolve_sampler_available(cfg, api)
    try:
        playlist_scenes = scene_factory.scenes_from_config(
            cfg,
            api,
            audio,
            source,
            is_ensemble=is_ensemble,
            reu_available=reu_available,
            sampler_available=sampler_available,
        )
    except (ValueError, RuntimeError) as e:
        log.error("%s", e)
        raise StackBuildError(3) from e

    # `make_backend` resolves the system video rate (60 NTSC / 50 PAL) into the
    # profile; a per-variant `max_fps` (None on the Ultimate) clamps it.
    target_fps = api.profile.default_fps
    if api.profile.max_fps is not None:
        target_fps = min(target_fps, api.profile.max_fps)

    # Here because the machine is idle and nothing has painted: the Ultimate's
    # dump soft-resets and puts the clear loop back itself. Best-effort and never
    # fatal; a no-op once cached.
    char_rom.ensure_installed(api, cfg)

    # Reads the machine's palette, so after the startup resets above.
    palette_control = hardware_palette.provision_hardware_palette(api, cfg, is_ensemble=is_ensemble)
    release_on_failure(
        "hardware palette restore",
        lambda: hardware_palette.restore_hardware_palette(palette_control),
    )

    api.disable_case_switch()

    key_poller, vision_controller = _build_input_controls(cfg, api, source, name)
    if vision_controller is not None:
        release_on_failure("vision controller stop", vision_controller.stop)

    framebuffer, preview_window, recorder = _build_preview_and_recording(
        cfg, api, name, is_ensemble=is_ensemble, recording_dir=recording_dir
    )
    release_on_failure("framebuffer detach", lambda: _detach_framebuffer(api, framebuffer))
    if recorder is not None:
        release_on_failure("recording stop", recorder.stop)

    playlist = Playlist(
        playlist_scenes,
        api,
        target_fps,
        heartbeat_interval=cfg.debug.heartbeat,
        stop_event=stop_event,
        interstitial_factory=interstitial_factory(api, cfg.interstitial),
        key_poller=key_poller,
        vision_controller=vision_controller,
        profiler=profiler,
        name=name,
        loop=cfg.playlist.loop,
        fade_duration_s=cfg.playlist.fade_duration_s,
        audio=audio,
        audio_calibration=(
            {
                "petscii": cfg.audio.pitch_mult_petscii,
                "hires": cfg.audio.pitch_mult_hires,
                "mhires": cfg.audio.pitch_mult_mhires,
                "mcm": cfg.audio.pitch_mult_mcm,
                "blank": cfg.audio.pitch_mult_blank,
            }
            if cfg.audio.enabled
            else None
        ),
        menu_cfg=cfg.menu,
        config=cfg,
        config_path=config_path,
        performance=cfg.performance,
    )
    playlist.on_machine_restart = lambda: _restore_after_machine_restart(
        cfg, api, dac_curve, name=name, stop=stop_event
    )

    # Turns a [[performance.clips]] dict into a Scene, closing over this stack's
    # api/audio/source/cfg because the playlist cannot build scenes itself. Called
    # on a background thread during the count-in; `setup()` runs later, on the
    # playlist thread, at the swap.
    playlist.build_performance_scene = _performance_scene_factory(
        cfg,
        api,
        audio,
        source,
        reu_available=reu_available,
        sampler_available=sampler_available,
        is_ensemble=is_ensemble,
    )

    # Routes hand gestures to the clip grid instead of transport. After the
    # playlist exists, so the controller can reach `pl.performance`.
    if vision_controller is not None and cfg.vision.performance:
        vision_controller.bind_performance(playlist)
        log.info("%s: vision gestures routed to performance grid", name)

    return SystemStack(
        name=name,
        cfg=cfg,
        api=api,
        audio=audio,
        source=source,
        playlist=playlist,
        key_poller=key_poller,
        vision_controller=vision_controller,
        reu_available=reu_available,
        reu_restore=reu_restore,
        sampler_available=sampler_available,
        sampler_restore=sampler_restore,
        master_volume_restore=master_volume_restore,
        video_output_restore=video_output_restore,
        dac_model_restore=dac_model_restore,
        hardware_palette=palette_control,
        framebuffer=framebuffer,
        preview_window=preview_window,
        recorder=recorder,
    )


def teardown_stack(stack: SystemStack, interrupts: ReleaseInterrupts | None = None) -> None:
    """Bring one system's stack down cleanly. Each step is independently
    try/except'd so one failure doesn't strand the rest, and a Ctrl+C is
    handled the way :class:`ReleaseInterrupts` describes; pass the caller's
    when this is one stack of several. Order matters:
    stop audio before the final reset so the NMI timer isn't firing into
    a buffer we're about to clear; recording comes down first so it doesn't
    try to render after the API is closed. The preview window is not closed
    here: its main-thread pump owns it, and under ``--serve`` this runs on a
    supervisor worker, where HighGUI rejects the call."""
    steps: tuple[tuple[str, Callable[[], object]], ...] = (
        ("recording stop", lambda: stack.recorder.stop() if stack.recorder else None),
        # Both consumers are down, so every remaining DMA write would otherwise
        # still pay to shadow into a buffer nothing reads.
        (
            "framebuffer detach",
            lambda: _detach_framebuffer(stack.api, stack.framebuffer),
        ),
        ("audio shutdown", lambda: stack.audio.close() if stack.audio else None),
        (
            "vision controller stop",
            lambda: stack.vision_controller.stop() if stack.vision_controller else None,
        ),
        # While the REST session is still open.
        ("REU restore", lambda: hw_provision.restore_reu(stack.api, stack.reu_restore)),
        # Same for the Ultimate Audio sampler map/mixer auto-provisioning.
        ("sampler restore", lambda: hw_provision.restore_sampler(stack.api, stack.sampler_restore)),
        (
            "master volume restore",
            lambda: hw_provision.restore_master_volume(stack.api, stack.master_volume_restore),
        ),
        # Before the reset below, so the KERNAL re-autodetects against the
        # restored timing.
        (
            "video output restore",
            lambda: hw_provision.restore_video_output(stack.api, stack.video_output_restore),
        ),
        (
            "DAC chip model restore",
            lambda: restore_sid_config(stack.api, stack.dac_model_restore or {}),
        ),
        # Before the reset, so a reset that fails still leaves the machine
        # showing its own palette.
        (
            "hardware palette restore",
            lambda: hardware_palette.restore_hardware_palette(stack.hardware_palette),
        ),
        ("U64 reset", stack.api.reset),
        # The last thing before the link goes, and that position is the point.
        # `ScreenFeed` retires its receiver only once `manager.session` is
        # cleared, which happens *after* this teardown returns — so its poll
        # thread is still renewing the machine's watchdog every
        # `vic_stream.REARM_EVERY_S`, and an OFF sent earlier in this list can
        # be undone by a re-arm landing in front of `api.close`. After that
        # close nothing can reach the machine, and ~2.6 MB/s of UDP outlives
        # the show for the firmware's full 20 s watchdog. Sending it here
        # leaves the re-arm one round trip to hit rather than several seconds
        # of REST restores and the reset.
        ("screen stream off", stack.api.stop_video_stream),
        ("API close", stack.api.close),
        ("camera release", lambda: stack.source.release() if stack.source else None),
    )
    release = interrupts if interrupts is not None else ReleaseInterrupts()
    for label, fn in steps:
        release.step(stack.name, label, fn)
    if interrupts is None:
        release.raise_pending()


# How long the headless join parks per poll: short enough that Ctrl+C feels
# immediate, long enough not to spin.
_JOIN_POLL_S = 0.2

# How long a playlist thread gets to drain once asked to stop, before it is
# logged and abandoned. Shared by `join_playlists` and `teardown_session`'s
# pre-teardown drain, so the stop path has one budget.
_STOP_JOIN_S = 5.0


def join_bounded(t: threading.Thread, timeout: float, poll_s: float = _JOIN_POLL_S) -> bool:
    """Join ``t`` for at most ``timeout``, polling so the main thread keeps
    returning to the interpreter. Returns whether it finished in time.

    A single long ``join(timeout)`` would not: CPython parks it in
    ``_PyParkingLot_Park``, where no signal handler runs (see
    pump_until_done). Every non-daemon join in this project shares this
    helper so that measurement — and the abandonment log, on timeout — only
    has to be made once."""
    deadline = time.monotonic() + timeout
    while t.is_alive() and time.monotonic() < deadline:
        t.join(timeout=min(poll_s, max(0.0, deadline - time.monotonic())))
    finished = not t.is_alive()
    if not finished:
        log.error("[%s] did not exit within %.0fs; abandoning", t.name, timeout)
    return finished


def make_stop_signal_handler(
    on_first_signal: Callable[[], None], *, verb: str
) -> Callable[[int, Any], None]:
    """Build the three-strike SIGINT/SIGTERM handler shared by the CLI
    (``cli._run_session``) and the daemon (``serve.run_daemon``).

    First signal: log and call ``on_first_signal`` (set a stop flag, so an
    in-flight DMA finishes rather than being cut — killing mid-DMA is what
    wedges the hardware into needing a power cycle). Second signal for the
    same signum: restore its default disposition, so a third — or a repeated
    SIGTERM from a service manager — actually kills instead of being caught
    forever. ``verb`` is the caller-specific tail of the first-signal log
    line (e.g. "stopping", "shutting down the host").

    Escalation is tracked per signum, as the contract above says: one shared
    flag meant the *first* SIGTERM after a SIGINT took the escalation branch,
    arming SIG_DFL a signal earlier than documented and dropping that
    SIGTERM's stop request on the floor.

    Building the closure here doesn't install it: ``signal.signal`` raises
    off the main thread, so the caller still does that call itself."""
    seen: set[int] = set()

    def handler(signum: int, _frame: Any) -> None:
        name = signal.Signals(signum).name
        if signum in seen:
            log.warning("%s again; next one exits immediately (teardown may not finish)", name)
            signal.signal(signum, signal.SIG_DFL)
            return
        seen.add(signum)
        log.info("%s received; %s", name, verb)
        on_first_signal()

    return handler


def _pump_previews_until_done(
    threads: Sequence[threading.Thread], previews: Sequence[PreviewWindow]
) -> None:
    """Drive the preview window(s) from the main thread until every playlist
    thread has finished, then close them here too.

    The windows can only live here: HighGUI must create, service and destroy a
    window on the main thread (a hard requirement on macOS), and with every playlist
    on a worker thread the main thread is otherwise just parked in `join()`.
    `pump()` blocks ~1 ms in `waitKey` servicing events, which paces this loop
    without a busy-spin.

    Closing the last window doesn't stop the show — we fall through to the
    same polling join the headless branch uses and playback carries on
    without a window. That fall-through is reached on three ordinary paths:
    the operator closes the window, a draw failure disables it, and — on the
    very first iteration — a headless opencv build, where `open()` logs
    "preview disabled" and never sets `is_open`. It has to be `join_bounded`
    for the reason pump_until_done spells out: a bare `join()` parks the main
    thread where no signal handler can run, and on the CLI path SIGINT and
    SIGTERM only *set* stop_event, so a handler that never runs is a run that
    nothing but SIGKILL can end.
    """
    for p in previews:
        p.open()
    try:
        while any(t.is_alive() for t in threads):
            for p in previews:
                p.pump()
            if not any(p.is_open for p in previews):
                break
    finally:
        for p in previews:
            p.close()
    for t in threads:
        join_bounded(t, math.inf)


def start_playlists(
    stacks: list[SystemStack], into: list[threading.Thread] | None = None
) -> list[threading.Thread]:
    """Start one non-daemon worker thread per stack and return them.

    Non-daemon on purpose: a daemon thread is killed at interpreter exit,
    which can cut an in-flight DMA and wedge the machine into needing a
    power cycle. The stop path below would rather log a stuck thread.

    ``into`` is the caller's own list (``sess.threads``), appended to as each
    thread starts. It matters on the failure path: if the k-th ``start()``
    raises, the k-1 threads already DMAing are still reachable, where a
    returned list would have been lost with the exception and teardown would
    have run underneath live workers."""
    threads = [] if into is None else into
    for s in stacks:
        t = threading.Thread(target=s.playlist.run, name=f"playlist-{s.name}", daemon=False)
        t.start()
        threads.append(t)
    return threads


def pump_until_done(threads: list[threading.Thread], stacks: list[SystemStack]) -> None:
    """Block until every playlist thread has finished, pumping any preview
    windows on the way (see _pump_previews_until_done).

    The headless join polls rather than blocking outright. CPython 3.14 parks
    `Thread.join()` in `_PyParkingLot_Park`, which no signal interrupts, so the
    main thread never returns to the interpreter and Python never gets to run a
    signal handler — measured on a hung run, where two SIGINTs produced no
    KeyboardInterrupt, no shutdown and no final reset, leaving the machine mid
    session. (SIGTERM was equally stuck, so there was no graceful way out at
    all.) Only the preview path escaped it, because pumping a window polls
    `is_alive()` anyway, which is what made Ctrl+C look intermittent."""
    previews = [s.preview_window for s in stacks if s.preview_window is not None]
    if previews:
        _pump_previews_until_done(threads, previews)
    else:
        for t in threads:
            join_bounded(t, math.inf)


def join_playlists(
    threads: list[threading.Thread], stacks: list[SystemStack], stop_event: threading.Event
) -> None:
    """Ask every playlist to stop and wait for it. Setting stop_event means an
    in-flight DMA finishes rather than being cut; each thread gets up to 5s to
    drain before we move on and log it as stuck."""
    log.info("interrupted; stopping %d system(s)", len(stacks))
    stop_event.set()
    for t in threads:
        join_bounded(t, _STOP_JOIN_S)


def _maybe_save_live_tune(stacks: list[SystemStack], overwrite: bool) -> None:
    """Persist live-tune parameter changes on exit (run after teardown, when the
    terminal is free).

    For each system whose playlist recorded changes (a MIDI/WLED knob sweep or a
    mode change during the run): with `overwrite`, silently apply them to the
    config — [color] for the knobs a whole show shares, the scene's own
    [[scenes]] block for the ones a scene owns — and save (keeping a .bak);
    otherwise, on an interactive terminal, prompt with a plain input() (works
    without the wizard extra). A quick-playback run (no config file) can't be
    written back — print a pasteable TOML snippet instead. Runs on a normal exit
    and on Ctrl+C."""
    for st in stacks:
        pl = st.playlist
        tracker = pl.live_tracker
        if not tracker.has_changes():
            continue
        tag = f"[{st.name}] " if len(stacks) > 1 else ""
        if pl.config is not None and pl.config_path:
            if overwrite:
                applied = tracker.apply(pl.config)
                if pl.menu.save_config():
                    # No "(backup .bak)" here: `save_config`'s .bak is one-shot,
                    # preserving the hand-written original rather than the previous
                    # save, and this path fires on every exit under --overwrite.
                    # `save_config` logs what happened to the backup.
                    log.info(
                        "%slive-tune: saved %d change(s) → %s",
                        tag,
                        len(applied),
                        pl.config_path,
                    )
                continue
            print(f"\n{tag}Live-tune changes this run:")
            for line in tracker.describe():
                print(f"  {line}")
            if not sys.stdin.isatty():
                print(f"{tag}Not saved (no interactive terminal; re-run with --overwrite to save).")
                continue
            try:
                ans = input(f"{tag}Save these to {pl.config_path}? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = ""
            if ans in ("y", "yes"):
                applied = tracker.apply(pl.config)
                ok = pl.menu.save_config()
                print(
                    f"{tag}Saved {len(applied)} change(s)."
                    if ok
                    else f"{tag}Save failed (see log)."
                )
            else:
                print(f"{tag}Not saved.")
        else:
            snippet = tracker.toml_snippet()
            if snippet:
                print(
                    f"\n{tag}Live-tune changes (no config file — paste these into a "
                    f"config to keep them):\n{snippet}"
                )


def validate_configs(loaded: cfgmod.LoadResult, cfgs: list[cfgmod.Config]) -> None:
    """Check every per-system config and every scene in it, and coerce the
    settings that a feature combination rules out, before anything opens
    hardware.

    Pure and hardware-free by construction: a caller that owns a running
    session can reject a bad config without disturbing it. Raises
    SessionConfigError after logging the user-facing diagnostic."""
    # [midi_control] is process-wide, so the one MidiControlCfg that drives the
    # listener resolves once, before the per-cfg loop applies it to each system.
    midi_cfg = loaded.master_midi_control if loaded.is_ensemble else cfgs[0].midi_control
    # [control] is process-wide too, and `loaded.master_control` is the section
    # `start_services` binds — checked before hardware, not once a show is up.
    try:
        scene_factory.validate_control_cfg(loaded.master_control)
    except cfgmod.ConfigError as e:
        log.error("%s", e)
        raise SessionConfigError(5, str(e)) from e
    for cfg in cfgs:
        # Must run before build_stack constructs this system's AudioStreamer
        # (see _coerce_reu_for_transport).
        _coerce_reu_for_transport(cfg, midi_cfg)
        if cfg.audio.enabled and not AUDIO_AVAILABLE:
            detail = (
                "audio enabled but sounddevice is not installed. Install the "
                "'mic' extra (`uv tool install --force 'c64cast[all]'`), "
                "or set [audio].enabled = false in your "
                "config. Aborting so you don't run with broken audio for "
                "the whole session."
            )
            log.error(detail)
            raise SessionConfigError(3, detail)
        # Every whole-Config validator `scene_factory` owns, in one pass. The
        # tuple lives beside the validators, so this cannot fall behind them.
        # `doctor` names each one separately and has to be told about a new one.
        try:
            for validate in scene_factory.PER_SYSTEM_VALIDATORS:
                validate(cfg)
        except cfgmod.ConfigError as e:
            log.error("%s", e)
            raise SessionConfigError(5, str(e)) from e
        # Every scene, including the follower-only ones, which are built lazily
        # at broadcast time and would otherwise surface mid-show. Exit code 3 is
        # what `build_stack` returns for the same error seconds later: the failure
        # moves ahead of the hardware, it does not change identity.
        for idx, s in enumerate(cfg.scenes):
            try:
                scene_factory.validate_scene_cfg(
                    s, cfg, audio_enabled=cfg.audio.enabled, is_ensemble=loaded.is_ensemble
                )
            except (ValueError, OrchestratorError) as e:
                detail = f"scene {s.name or f'{s.type}#{idx}'}: {e}"
                log.error(detail)
                raise SessionConfigError(3, detail) from e


def _performance_scene_factory(
    cfg: cfgmod.Config,
    api: C64Backend,
    audio: AudioStreamer | None,
    source: WebcamSource | None,
    *,
    reu_available: bool,
    sampler_available: bool,
    is_ensemble: bool,
) -> Callable[[dict[str, Any]], Scene]:
    """Build one stack's clip-launch scene factory, closing over its
    api/audio/source/cfg — the references a Playlist doesn't hold itself.

    A named helper for the same reason _follower_scene_factory is one: the
    closure-capture-by-default-argument lambda this replaces was a
    ~180-character line whose signature no type checker could express."""

    def build(clip: dict[str, Any]) -> Scene:
        return scene_factory.build_scene(
            cfgmod.clip_scene_cfg(clip),
            cfg,
            api,
            audio,
            source,
            is_ensemble=is_ensemble,
            reu_available=reu_available,
            sampler_available=sampler_available,
        )

    return build


def _follower_scene_factory(st: SystemStack, cfg: cfgmod.Config) -> FollowerSceneFactory:
    """Build one stack's follower-scene factory, closing over its
    api/audio/source/cfg — the references a Playlist doesn't hold itself."""

    def build(scene_cfg: cfgmod.SceneCfg) -> Scene:
        return scene_factory.build_scene(
            scene_cfg,
            cfg,
            st.api,
            st.audio,
            st.source,
            is_ensemble=True,
            reu_available=st.reu_available,
            sampler_available=st.sampler_available,
        )

    return build


def build_session(
    args: argparse.Namespace,
    loaded: cfgmod.LoadResult,
    cfgs: list[cfgmod.Config],
    *,
    interactive: bool = True,
    generation: int = 0,
    recording_dir: Path | None = None,
) -> Session:
    """Open every system's hardware and build its stack, wired to the shared
    stop_event (and to the Ensemble, in multi-system mode).

    Call validate_configs first. On any exception before the Session exists —
    a StackBuildError or anything else a provisioning step raises, a Ctrl+C
    included — the stacks that did come up are torn down in reverse before it
    propagates, so a partial failure leaves no hardware held. A Ctrl+C during
    that teardown is handled as :class:`ReleaseInterrupts` describes, counted
    across every stack."""
    # Before the Playlists are constructed, so the module-global accessor is
    # right for the first frame's sub-stage timings. Process-wide, so an
    # ensemble's per-scene timings mix across systems.
    if cfgs[0].debug.profile:
        profiler: FrameProfiler | NullProfiler = FrameProfiler(
            interval=cfgs[0].debug.profile_interval
        )
        log.info("profiler enabled (interval %.1fs)", cfgs[0].debug.profile_interval)
    else:
        profiler = NullProfiler()
    set_profiler(profiler)
    hw_provision.forget_resolved_palette()

    # First, so each stack's Playlist receives the shared stop_event at
    # construction time.
    ensemble: Ensemble | None = None
    if loaded.is_ensemble:
        ensemble = Ensemble(stacks=[], stop_event=threading.Event())
        stop_event = ensemble.stop_event
    else:
        stop_event = threading.Event()

    # An ExitStack rather than a try/except around the loop: a teardown that
    # raises would end a hand-written reverse loop and strand every stack under
    # it, and the ensemble wiring after the loop has to be covered too.
    stacks: list[SystemStack] = []
    interrupts = ReleaseInterrupts()
    try:
        with ExitStack() as unwind:
            # Every system is opened before any is provisioned, so a failure
            # the config or the host decides (a missing camera, an unreachable
            # box, a 'calibrated' DAC curve with no table) surfaces before any
            # system's HDMI mode switch or reset. Each system's opening has its
            # own ladder, emptied once its stack exists and teardown_stack owns
            # what it opened.
            ladders: list[ExitStack] = []
            opened: list[_OpenedStack] = []
            for cfg, name in zip(cfgs, loaded.names, strict=True):
                ladder = unwind.enter_context(ExitStack())
                ladders.append(ladder)
                opened.append(_open_stack(ladder, interrupts, cfg, name))
            for op, ladder, sub_path in zip(opened, ladders, loaded.paths, strict=True):
                provisioned = unwind.enter_context(ExitStack())
                st = _provision_stack(
                    provisioned,
                    interrupts,
                    op,
                    stop_event=stop_event,
                    profiler=profiler,
                    is_ensemble=loaded.is_ensemble,
                    config_path=sub_path,
                    recording_dir=recording_dir,
                )
                provisioned.pop_all()
                ladder.pop_all()
                stacks.append(st)
                unwind.callback(teardown_stack, st, interrupts)

            if ensemble is not None:
                ensemble.stacks = stacks
                ensemble.populate_broadcast_events()
                # The follower-scene factory closes over the stack's api/audio/source/cfg,
                # which the playlist has no way to reach. Built by a helper rather than a
                # loop-body lambda, so each captures its own stack.
                for st, cfg in zip(stacks, cfgs, strict=True):
                    st.playlist.bind_ensemble(
                        ensemble,
                        interrupt=ensemble.broadcast_interrupt[st.name],
                        resume=ensemble.broadcast_resume[st.name],
                        build_follower_scene=_follower_scene_factory(st, cfg),
                    )

            sess = Session(
                args=args,
                loaded=loaded,
                cfgs=cfgs,
                stacks=stacks,
                ensemble=ensemble,
                stop_event=stop_event,
                profiler=profiler,
                interactive=interactive,
                generation=generation,
            )
            unwind.pop_all()
    finally:
        interrupts.raise_pending()
    return sess


def _reload_cfg(sess: Session, index: int) -> cfgmod.Config:
    """The Config a reload rebuilds stack `index`'s scenes from: the system's
    file composed exactly as at startup (:func:`config.compose_system` — the
    master cascade included), then fitted to the stack that is already running.

    Two things only the running stack can answer. The backend coercion is
    re-applied, so an explicit `[video].use_reu_staged = true` stays off on a
    backend with no REU. And `[audio].use_reu_pump` is pinned to the streamer
    the stack runs, since the streamer was built once at startup and a scene
    resolved against a pump it doesn't run picks REU staging the running pump
    cannot share (scene_factory.resolve_use_reu_staged). The pin goes first so
    the coercion only speaks up about a pump that is actually running."""
    st = sess.stacks[index]
    cfg = cfgmod.compose_system(sess.loaded, index, sess.args)
    cfg.audio.use_reu_pump = isinstance(st.audio, AudioStreamer) and st.audio.use_reu_pump
    _coerce_reu_for_backend(cfg, st.api)
    return cfg


def reload_registries(sess: Session) -> tuple[dict[str, Any], dict[str, Any]]:
    """The per-system reload closures the control plane's ``POST /reload``
    calls: ``(config_loaders, interstitial_factories)``, keyed by system name.

    A system with no file on disk (defaults-only single-system, quick
    playback) simply isn't in the maps — the route reports that per system
    rather than failing the whole call. Built here rather than inline in
    :func:`start_services` because a long-lived host builds the same two maps
    against whichever session is current, through a provider."""
    loaded, stacks = sess.loaded, sess.stacks
    reloadable = [
        (i, st) for i, (st, p) in enumerate(zip(stacks, loaded.paths, strict=True)) if p is not None
    ]
    # Default-arg `i=i, st=st` captures by value; a closure would see only the
    # last iteration's.
    config_loaders = {
        st.name: (
            lambda i=i, st=st: scene_factory.scenes_from_config(
                _reload_cfg(sess, i),
                st.api,
                st.audio,
                st.source,
                is_ensemble=loaded.is_ensemble,
                reu_available=st.reu_available,
                sampler_available=st.sampler_available,
            )
        )
        for i, st in reloadable
    }
    interstitial_factories = {
        st.name: (
            lambda i=i, st=st: interstitial_factory(st.api, _reload_cfg(sess, i).interstitial)
        )
        for i, st in reloadable
    }
    return config_loaders, interstitial_factories


def start_services(sess: Session) -> None:
    """Start the optional process-wide surfaces: the HTTP control plane, the
    MIDI control listener, and the WLED virtual device. Each is independently
    guarded — a surface that can't start logs and is skipped, never taking the
    session down with it. Handles land on `sess` for teardown_session."""
    loaded, cfgs, stacks = sess.loaded, sess.cfgs, sess.stacks

    # One server for the whole ensemble; endpoints take ?system=NAME. Skipped
    # when the session does not own the process, since a long-lived host serves
    # its own API and would collide on the port.
    control_cfg = loaded.master_control if loaded.is_ensemble else cfgs[0].control
    if control_cfg.enabled and sess.interactive:
        try:
            from c64cast.control.control_plane import start_control_server

            config_loaders, interstitial_factories = reload_registries(sess)
            sess.control_server = start_control_server(
                control_cfg.host,
                control_cfg.port,
                playlists={st.name: st.playlist for st in stacks},
                config_loaders=config_loaders,
                interstitial_factories=interstitial_factories,
                token=control_cfg.token,
                viewer_token=control_cfg.viewer_token,
            )
        except RuntimeError as e:
            log.error("control plane disabled: %s", e)

    # One listener for the whole ensemble, like [control]; the MIDI channel
    # selects the target system.
    midi_cfg = loaded.master_midi_control if loaded.is_ensemble else cfgs[0].midi_control
    if midi_cfg.enabled:
        try:
            scene_factory.validate_midi_control_cfg(midi_cfg)
            from c64cast.control.midi_control import build_midi_control_listener

            sess.midi_control_listener = build_midi_control_listener(
                playlists={st.name: st.playlist for st in stacks},
                cfg=midi_cfg,
                # [performance] is per-system-cascaded, but the clock and LED-out
                # ports are process-wide, so cfgs[0] carries the effective values.
                clock_port=cfgs[0].performance.clock_port,
                feedback_enabled=cfgs[0].performance.midi_feedback,
                feedback_port=cfgs[0].performance.feedback_port,
            )
            sess.midi_control_listener.start()
        except (cfgmod.ConfigError, RuntimeError, ValueError) as e:
            log.error("MIDI control disabled: %s", e)

    # WLED bridge Mode 1: c64cast as a virtual WLED device. One server spans
    # every system, one segment each, governed by the first system's
    # [wled].listen. `resolve_wled_listen` raises ConfigError on a bad host:port,
    # so it sits *inside* the try — outside it, a typo'd port took the whole
    # session down after every system's hardware was already open.
    try:
        listen_on, wled_host, wled_port = scene_factory.resolve_wled_listen(cfgs[0])
        if listen_on:
            from c64cast.wled.wled_device import start_wled_device

            sess.wled_device_server = start_wled_device(
                wled_host,
                wled_port,
                cfgs[0].wled.name,
                systems=[(st.name, st.playlist) for st in stacks],
            )
    except (cfgmod.ConfigError, RuntimeError) as e:
        log.error("WLED device disabled: %s", e)


def run_foreground(sess: Session) -> None:
    """Run every playlist to completion on this thread, pumping preview
    windows on the way.

    Ctrl+C stops the session cooperatively, but not through the
    KeyboardInterrupt below: `cli._run_session` installs
    `make_stop_signal_handler` on SIGINT and SIGTERM before calling this, so
    a signal *sets stop_event* and the playlists drain at their next frame
    boundary; a third signal escalates to the default disposition. The
    except is the fallback for a caller that installed no handler (and for
    an interrupt that arrives between the two), and it is the one path that
    bounds the drain and logs a stuck thread."""
    start_playlists(sess.stacks, sess.threads)
    try:
        pump_until_done(sess.threads, sess.stacks)
    except KeyboardInterrupt:
        join_playlists(sess.threads, sess.stacks, sess.stop_event)


def reload_all(sess: Session) -> None:
    """Re-read each system's TOML and hand the playlist a fresh scene list.

    Each system's Config is composed the way startup composed it — machine
    settings, its file, the ensemble master's cascade, then the CLI and env
    (`config.compose_system`) — so a setting a system inherits from the master
    survives the reload. Only [[scenes]] plus `config.RELOADABLE_SECTIONS` take
    effect; [audio], [video] and [ultimate64] are set at startup and reloading
    them would require restarting threads. The master itself isn't re-read: its
    system list and the defaults it cascades are the ones read at startup, so
    an edit to the master, or adding or removing a system, still needs a
    restart. A failed reload keeps the current playlist."""
    log.info("reloading config for %d system(s)", len(sess.stacks))
    # The songlengths lookups are process-global memos, the "no HVSC here" answer
    # included, so a long-lived host would need a restart to see a new HVSC.
    scene_factory.reset_songlengths_cache()
    for index, (st, sub_path) in enumerate(zip(sess.stacks, sess.loaded.paths, strict=True)):
        if sub_path is None:
            continue  # no file to reload (defaults-only single-system)
        try:
            new_cfg = _reload_cfg(sess, index)
            new_scenes = scene_factory.scenes_from_config(
                new_cfg,
                st.api,
                st.audio,
                st.source,
                is_ensemble=sess.loaded.is_ensemble,
                reu_available=st.reu_available,
                sampler_available=st.sampler_available,
            )
            new_factory = interstitial_factory(st.api, new_cfg.interstitial)
            st.playlist.request_reload(new_scenes, new_factory)
        except cfgmod.ConfigError as e:
            log.error("[%s] reload failed; keeping current playlist. %s", st.name, e)
        except Exception:
            log.exception("[%s] reload failed; keeping current playlist", st.name)


def teardown_session(sess: Session, *, save_live_tune: bool = True) -> None:
    """Bring the whole session down. Safe to call from a `finally:` — every
    step is independently guarded so one failure can't strand the rest, and in
    particular can't cost the run its final reset.

    The playlists are stopped and drained first, and that is what makes the
    `finally:` promise true rather than a precondition on the caller: the
    stacks are where audio.close(), the final reset and api.close() live, and
    running those underneath a worker still issuing DMA writes is the mid-DMA
    cut that wedges the machine into needing a power cycle. Both are no-ops
    on the ordinary path (run_foreground and serve's `_run_stop` have already
    drained), so this costs nothing when the caller did it right and covers
    every escape where it couldn't — a raise out of `start_playlists`, or any
    non-KeyboardInterrupt escape from `pump_until_done`."""
    sess.stop_event.set()
    for t in sess.threads:
        join_bounded(t, _STOP_JOIN_S)
    # Input surfaces stop before what they act on is torn down.
    if sess.midi_control_listener is not None:
        try:
            sess.midi_control_listener.stop()
        except Exception:
            log.exception("MIDI control shutdown failed")
    if sess.wled_device_server is not None:
        try:
            sess.wled_device_server.stop()
        except Exception:
            log.exception("WLED device shutdown failed")
    if sess.control_server is not None:
        try:
            sess.control_server.stop()
        except Exception:
            log.exception("control plane shutdown failed")
    # An ExitStack for the same reason build_session's unwind is one: a stack's
    # teardown that raises must not strand the stacks under it.
    interrupts = ReleaseInterrupts()
    with ExitStack() as unwind:
        for st in sess.stacks:
            unwind.callback(teardown_stack, st, interrupts)
    interrupts.raise_pending()
    # After teardown, so the terminal is free for the prompt — which is a
    # blocking `input()`, hence the `interactive` gate. Guarded so a save-flow
    # error cannot mask the original shutdown.
    if save_live_tune and sess.interactive:
        try:
            _maybe_save_live_tune(sess.stacks, bool(sess.args.overwrite))
        except Exception:
            log.exception("live-tune save flow failed")
