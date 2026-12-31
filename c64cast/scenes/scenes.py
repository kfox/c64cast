"""Scene state machine: a DisplayMode, an optional audio path, and a source.

See docs/architecture/scenes.md#scenespy--scene-state-machine.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import queue
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypeGuard, cast
from urllib.parse import urlsplit

import cv2
import numpy as np

from c64cast._pollthread import PollThread
from c64cast._teardown import run_teardown_steps
from c64cast._transport_log import quiet_transport
from c64cast.app.profiler import get_profiler
from c64cast.audio.audio import AudioInputDeviceError, AudioStreamer, PumpInstallError
from c64cast.audio.audio_handlers import VIDEO_EXTRA_QUEUED_SAMPLES
from c64cast.audio.audio_marker import synthesize_marker
from c64cast.audio.audio_servo import NMI_BITMAP_SEED_MODES
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.control.transport import make_loop_preset_store, timecode
from c64cast.hw import machine_input
from c64cast.hw.backend import C64Backend, DacPacing, LinkError
from c64cast.hw.c64 import CIA1, SCREEN
from c64cast.scenes.file_rotation import FileRotation
from c64cast.video.aspect import crop_for_mode, crop_to_aspect, pad_for_mode, screen_aspect
from c64cast.video.modes import BitmapDisplayMode, DisplayMode
from c64cast.video.modes_irq import reu_pump_skips_irq_hook
from c64cast.video.palette import (
    IDENTITY_FIT,
    ColorFit,
    ColorFitAccumulator,
    ColorMapAccumulator,
    FrameSampler,
    derive_hardware_palette,
    wants_hardware_palette,
)
from c64cast.video.palette_shots import (
    PaletteShot,
    PaletteShotTracker,
    min_stretch_s,
    ready_ahead_s,
)
from c64cast.video.rolling_palette import RollingForcePalette
from c64cast.video.shots import ShotFit, ShotTracker
from c64cast.video.video import (
    TEMPO_SCALE_MIN,
    AVFileSource,
    DecodeTarget,
    WebcamSource,
    _plan_decode_size,
    ensure_pyav,
    media_error_text,
    media_log_name,
    prescan_source_color,
    probe_container_title,
)

from .bitmap_text import glyphs_to_mask, load_glyphs
from .display_move import move_display, pump_chunk_size
from .picture_header import is_jpeg, picture_size
from .setup_progress import SegmentedProgress, make_setup_bar
from .text_surface import TextSurface, message_codes
from .video_transport import VideoTransportControls

if TYPE_CHECKING:
    from c64cast.app.config import AudioCfg, ColorCfg
    from c64cast.app.quickcast import ResolvedMedia
    from c64cast.app.scene_factory import DisplaySwitch, DisplayWiring
    from c64cast.audio.audio_source import AudioSource
    from c64cast.hw.hardware_palette import HardwarePalette, ShotPusher

    from .effects import FrameEffect
    from .frame_source import FrameSource
    from .modulation import MusicModulation
    from .overlays import Overlay

log = logging.getLogger(__name__)

SceneAudio = AudioStreamer | UltimateAudioSampler

# How long opening a URL usually takes, which paces the setup bar until the
# open returns. A local file opens before the bar first moves.
OPEN_ESTIMATE_S = 0.8
# The same for the color pre-scan between its samples, each of which costs a
# request on a URL: the scan's budget there.
PRESCAN_ESTIMATE_S = 3.0
# The same for the steps after the scans, which wait on the machine: fitting
# and pushing its palette, filling the sampler's ring, and the first shot's fit.
PALETTE_ESTIMATE_S = 0.8
AUDIO_START_ESTIMATE_S = 1.2
FIRST_SHOT_ESTIMATE_S = 1.0
# Opening frames folded into the online ColorFitAccumulator before the derived
# fit freezes — ~2 s at 24 fps.
ONLINE_FIT_WARMUP_FRAMES = 48
# Decoding a video's first FIT_S seconds, fitting them and loading the table
# take ~2 s; the first frame waits up to this long to show its own colors.
FIRST_SHOT_PALETTE_WAIT_S = 4.0
SLIDE_PALETTE_WAIT_S = 2.0

AV_LAG_LOG_INTERVAL_S = 2.0
# Following the measured drain with the bitmap+DAC tempo compensation
# (VideoScene._follow_drain): the drain is clock/wall over the last
# TEMPO_FOLLOW_WINDOW_S of displayed frames, read from TEMPO_FOLLOW_WARMUP_S
# after the scene starts (the prebuffer and the start's catch-up read as a
# drain that is not there), and the compensation is retuned when it is
# TEMPO_FOLLOW_DEADBAND or more off it.
#
# The DAC clock also stops when nothing lands in the ring: a stalled link, or
# a producer that ran dry. Clock/wall over such a window is not the drain, and
# following it is self-reinforcing for a source that supplies content no
# faster than real time (a live stream): each lower s asks it for more
# content, so it runs dry again. A window therefore restarts at an underrun,
# at a delivery_epoch move, and at a pair of frames TEMPO_FOLLOW_STALL_S or
# more apart across which the clock ran at under half the tempo in force.
# What gets past those is bounded: one retune moves s by TEMPO_FOLLOW_MAX_STEP
# at most, TEMPO_FOLLOW_RETUNE_S after the last, and s stays within
# TEMPO_FOLLOW_MAX_DROP of the starting figure (U64 mhires drains ≈0.79
# against its 0.88 start).
TEMPO_FOLLOW_WARMUP_S = 5.0
# Where a soundtrack streamed to the REU pump starts, until the drain is
# measured: a U64 at 12 kHz played 0.982 of real time under petscii and 0.973
# under mhires.
REU_STREAM_DRAIN = 0.975
# The pitch a soundtrack streamed to the REU pump plays at where the frames
# cross the link: the pump's own copies cost single ticks, which lower it, and
# the frame writes cost long gaps, which slow the sound and leave the pitch
# alone. A U64 under petscii played a 440 Hz tone 0.981 as high while it drained
# at 0.981, and 0.989 as high at 0.934.
REU_STREAM_PITCH = 0.985
# The stream reads its drain to about 0.1 %, so it is followed closer than
# the clock's: 0.3 % is 5 cents of pitch.
REU_STREAM_DEADBAND = 0.003
# The longest the sound waits for the first frame to be shown. A source that
# decodes its first frame slower than this plays the sound over a held
# picture rather than none.
AUDIO_HOLD_MAX_S = 1.0
TEMPO_FOLLOW_WINDOW_S = 4.0
TEMPO_FOLLOW_DEADBAND = 0.01
TEMPO_FOLLOW_STALL_S = 0.1
TEMPO_FOLLOW_MAX_STEP = 0.05
TEMPO_FOLLOW_RETUNE_S = 1.0
TEMPO_FOLLOW_MAX_DROP = 0.15
# A producer that underruns every few frames restarts the window at the frame
# rate, so the restart log line goes out at most this often.
TEMPO_FOLLOW_RESTART_LOG_S = 1.0

# Defined here, not in scene_factory (which imports this module); scene_factory
# re-exports them to the app layer.
VIDEO_EXTS = (".mp4", ".avi", ".mkv", ".mov", ".webm", ".m4v")
SID_EXTS = (".sid",)
PICTURE_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".webp")
PROGRAM_EXTS = (".prg", ".crt")
AUDIO_EXTS = (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".opus")


def _media_basename(path: str) -> str:
    """The last path segment of a local path or an http(s) URL. A URL's query
    and fragment are left out: a private asset's access token rides there,
    and the name is drawn on screen and published in SCENE_CONFIG_JSON."""
    if path.lower().startswith(("http://", "https://")):
        path = urlsplit(path).path
    return os.path.basename(path.rstrip("/" + os.sep))


def _display_name(path: str) -> str:
    """Basename without its file extension, for scene-name display."""
    return os.path.splitext(_media_basename(path))[0]


_MAX_TEXT_HEIGHT_FRAC = 0.16
_BLACK = 0
_WHITE = 1


def _blit_c64_text(
    img: np.ndarray,
    text: str,
    *,
    width_frac: float,
    vpos: str,
    margin_y_frac: float,
) -> np.ndarray:
    """Composite `text`, rendered from the real C64 character ROM, into a COPY
    of the BGR frame `img` (the caller's `img` may be a view onto a shared source
    buffer, so we never mutate it in place).

    The glyphs come from :func:`bitmap_text.load_glyphs` (the uppercase charset
    :mod:`c64cast.hw.char_rom` resolves, with a builtin fallback), so the
    pre-quantization overlays share the same font the on-C64 renderers use. The
    8×8 cells are nearest-neighbor upscaled by an integer factor chosen so the
    block spans ~`width_frac` of the frame width regardless of source resolution,
    or less for a short text, which stops at `_MAX_TEXT_HEIGHT_FRAC` of the height
    — that keeps the text legible through the downscale to 160/320-wide C64
    output and preserves the blocky, authentically-C64 pixel edges (no
    anti-aliasing). White glyph pixels over a black halo read on any background.
    `vpos` is "top" or "bottom"; the block is left-aligned at a 2% margin and
    inset `margin_y_frac` of the height from the chosen edge."""
    out = img.copy()
    if not text:
        return out
    h, w = out.shape[:2]
    mask = glyphs_to_mask(load_glyphs(), text)
    gh, gw = mask.shape
    fills_width = (width_frac * w) / max(gw, 1)
    fills_height = (_MAX_TEXT_HEIGHT_FRAC * h) / gh
    scale = max(1, int(round(min(fills_width, fills_height))))
    up = np.repeat(np.repeat(mask, scale, axis=0), scale, axis=1)
    bh, bw = up.shape
    x0 = max(0, int(0.02 * w))
    y0 = h - bh - int(margin_y_frac * h) if vpos == "bottom" else int(margin_y_frac * h)
    y0 = max(0, y0)
    region = out[y0 : y0 + bh, x0 : x0 + bw]
    rh, rw = region.shape[:2]
    if rh == 0 or rw == 0:
        return out
    glyph = up[:rh, :rw]
    k = scale
    kernel = np.ones((2 * k + 1, 2 * k + 1), dtype=np.uint8)
    halo = cv2.dilate(glyph, kernel).astype(bool)
    region[halo] = 0
    region[glyph.astype(bool)] = 255
    return out


def _annotate_frame_number(img: np.ndarray, label: str) -> np.ndarray:
    """Draw `label` (timecode + frame #) into the top-left corner of a BGR
    frame using the C64 character ROM font, returning an annotated COPY.

    Drawn before quantization, so the digits become part of the quantized
    bitmap. Spans ~55% of the frame width so it
    survives the downscale to 160/320-wide C64 output legibly. Diagnostic aid
    only (see [debug].frame_numbers). See :func:`_blit_c64_text`."""
    return _blit_c64_text(img, label, width_frac=0.55, vpos="top", margin_y_frac=0.10)


class OsdState:
    """A brief on-screen message for live performance (a knob sweep's new value,
    a mode change) — the visible feedback for the MIDI/WLED live-tune controls.

    Thread-safe: control threads (the MIDI reader, the WLED server) call
    :meth:`post`; the render thread calls :meth:`current` once per frame. A post
    supersedes any earlier one and shows for `duration_s`, then clears itself.

    Two independent gates: `enabled` is the static setting
    (``[midi_control].osd = "off"``), stamped on by
    ``scene_factory.build_scene``; `suppressed` is the run-level override that
    performance mode (``Playlist.performance_mode``) sets. Ask :attr:`visible`,
    not either gate, whenever the question is "is the OSD up?" — see
    docs/architecture/control.md#the-osd. `position` is "top" or "bottom".
    Drawn like the ``--frame-numbers`` debug label: into the picture before
    quantization (:func:`_annotate_osd`), or as characters
    (:func:`_write_message`) on a mode with `draws_text_as_characters`."""

    __slots__ = ("_lock", "_text", "_expires_at", "position", "enabled", "suppressed")

    def __init__(
        self, position: str = "bottom", enabled: bool = True, *, suppressed: bool = False
    ) -> None:
        self._lock = threading.Lock()
        self._text = ""
        self._expires_at = 0.0
        self.position = position
        self.enabled = enabled
        self.suppressed = suppressed

    @property
    def visible(self) -> bool:
        """Whether a post would be shown at all — both gates open."""
        return self.enabled and not self.suppressed

    def post(self, text: str, duration_s: float = 2.5) -> None:
        """Show `text` for `duration_s` seconds (supersedes any current message).
        A no-op when the OSD is disabled or suppressed, so callers needn't
        check first — which is what lets performance mode silence every poster
        (live-tune, effect bypass, the transport engine) from one flag."""
        if not self.visible:
            return
        with self._lock:
            self._text = text
            self._expires_at = time.monotonic() + duration_s

    def current(self) -> str | None:
        """The message to draw this frame, or None when disabled / suppressed /
        expired / never posted. Cheap enough to call every frame."""
        if not self.visible:
            return None
        with self._lock:
            if self._text and time.monotonic() < self._expires_at:
                return self._text
            return None


def _annotate_osd(img: np.ndarray, text: str, position: str = "bottom") -> np.ndarray:
    """Draw the OSD `text` into the top or bottom of a BGR frame using the C64
    character ROM font, returning an annotated COPY (the caller's `img` may be a
    view onto a shared source buffer; see _annotate_frame_number). Spans ~85% of
    the frame width regardless of source resolution — legible through the
    downscale to 160/320-wide C64 output, and shrinks a long ``param.name value``
    line to fit rather than clipping it. Pre-quantization. See
    :func:`_blit_c64_text`."""
    vpos = "top" if position == "top" else "bottom"
    return _blit_c64_text(img, text, width_frac=0.85, vpos=vpos, margin_y_frac=0.06)


def _write_message(surface: TextSurface, text: str, position: str) -> None:
    """Put `text` on a character screen as white letters on blank cells, at the
    left of its top or bottom."""
    rows = message_codes(text, surface.cols)
    first = 0 if position == "top" else surface.rows - len(rows)
    for i, codes in enumerate(rows):
        surface.paint_run(first + i, 0, codes, _WHITE, _BLACK)


def _dac_pacing_for(api: C64Backend, mode: DisplayMode | None) -> DacPacing:
    name = (mode.name if mode is not None else "").lower()
    pacing = api.dac_pacing(
        bitmap=name in NMI_BITMAP_SEED_MODES,
        multicolor=name == "mhires",
        staged=isinstance(mode, BitmapDisplayMode) and mode.use_reu_staged,
    )
    # A dmcm frame is less than half the size of the others, so its copies are
    # over early and most of the sound plays at full pitch between them.
    return replace(pacing, lowers_pitch=False) if name == "dmcm" else pacing


def _loses_single_ticks(mode: DisplayMode | None) -> bool:
    """Whether, under a soundtrack streamed to the REU pump, the frames cost the
    NMI player single ticks throughout, which lower the sound's pitch as much
    as they slow it."""
    return isinstance(mode, BitmapDisplayMode) and mode.use_reu_staged and mode.name != "dmcm"


class Scene:
    # Consulted by the Playlist's ensemble audio lock before setup; ignored
    # entirely in single-system mode.
    WANTS_AUDIO_LOCK: bool = False
    name_pinned: bool = False
    # True for a scene that hands the machine to a program of the user's, so
    # the playlist keeps c64cast's own bytes out of that program's RAM.
    HANDS_OVER_MACHINE: bool = False
    # The `duration_s` this scene last set through _set_derived_duration: one
    # derived from its content (an audio pick, a SID's song length), or a
    # waveform cycle's re-applied explicit one; None while it has set none.
    # A class attribute so a scene built without __init__ (tests) still has one.
    _derived_duration_s: float | None = None
    setup_failure: str | None = None
    redraw_due: bool = False
    # Wall-clock time the playlist holds this scene from, None while it plays.
    held_at: float | None = None
    # `[playlist].fade_duration_s`, stamped by the playlist at each setup.
    fade_duration_s: float = 0.0
    # What the last frame was drawn from, for `redraw_held` to draw again.
    _drawn_at: float = 0.0
    _drawn_beat: MusicModulation | None = None
    _held_look: tuple[np.ndarray, str | None, int] | None = None
    # `[hardware].pixel_aspect`, which scene_factory passes to every scene
    # that fits a source picture to the screen.
    pixel_aspect: str = "auto"
    # Only video and slideshow scenes take `aspect_mode`; the rest crop.
    aspect_mode: str = "crop"

    def fit_aspect(self) -> float:
        """The screen aspect a source picture is fit to on this machine."""
        return screen_aspect(self.pixel_aspect, self.api.profile)

    def decode_target(self, aspect: float) -> DecodeTarget | None:
        """The display mode's ``frame_target_size`` with the screen ``aspect``
        the picture is fit to and this scene's ``aspect_mode``, or None when
        the mode has no target."""
        size = getattr(self.display_mode, "frame_target_size", None)
        return None if size is None else DecodeTarget(size[0], size[1], aspect, self.aspect_mode)

    def __init__(
        self,
        api: C64Backend,
        audio: SceneAudio | None,
        display_mode: DisplayMode | None,
        name: str,
    ):
        self.api = api
        self.audio = audio
        self.display_mode = display_mode
        self.name = name
        self.content_name = name
        self.osd = OsdState()
        self.is_done = False
        self.duration_s: float = 30.0
        self.clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        self.prev_frame: np.ndarray | None = None
        # Later overlays paint on top of earlier ones.
        self.overlays: list[Overlay] = []
        # None = the Playlist's system default (60 NTSC / 50 PAL).
        self.target_fps: float | None = None
        self.show_frame_numbers: bool = False
        # None = the global/source-aware default.
        self.pre_emphasis: float | None = None
        self.effects: list[FrameEffect] = []
        # ClockModulationSource over the playlist's beat grid, injected by
        # Playlist.safe_setup; None until a playlist owns the scene.
        self.clock_modulation: Any = None
        # The SceneCfg this scene was built from. Any, because an Orchestrator
        # import would cycle; the consumers know the real types.
        self._cfg: Any = None
        # Which `[[scenes]]` block the scene came from, or None when no block
        # named it. An index, not the SceneCfg above, because the live-tune
        # save-back re-reads the config file and needs the block's address.
        self.cfg_index: int | None = None
        self._orchestrator: Any = None
        self._is_conductor: bool = False
        self._system_index: int = 0
        self.dac_pacing: DacPacing | None = None
        # The display modes the scene can move to; None where it draws none of
        # its own frames, or was not built by scene_factory.
        self.display_switch: DisplaySwitch | None = None

    def pin_name(self, name: str) -> None:
        """Give the scene its configured name, which `name_after_content`
        then leaves alone."""
        self.name = name
        self.name_pinned = True

    def name_after_content(self, content_name: str) -> None:
        """Record what the scene now plays, and show it as the scene's name
        unless the config gave it one."""
        self.content_name = content_name
        if not self.name_pinned:
            self.name = content_name

    def bind_orchestrator(self, orch: Any, *, conductor: bool, index: int) -> None:
        """Stamp the cross-ensemble orchestrator role onto this scene, before
        setup() runs, so participating overlays (big_text) can find it. The
        playlist's ensemble coordinator calls this for conductor and follower
        scenes alike; `index` is this system's left-to-right position in the
        ensemble (span-mode orchestrators slice global content with it)."""
        self._orchestrator = orch
        self._is_conductor = conductor
        self._system_index = index

    def clear_orchestrator(self) -> None:
        """Drop the orchestrator stamp at teardown. The same Scene instance is
        reused across loop iterations, and a stale stamp would make the next
        conductor install short-circuit."""
        self._orchestrator = None
        self._is_conductor = False

    @property
    def effect(self) -> FrameEffect | None:
        """Back-compat single-effect accessor over the `effects` chain: reads the
        first layer (or None). Setting it to a FrameEffect makes it the sole
        layer; setting None clears the chain."""
        return self.effects[0] if self.effects else None

    @effect.setter
    def effect(self, value: FrameEffect | None) -> None:
        self.effects = [value] if value is not None else []

    def competes_for_audio_lock(self) -> bool:
        """Whether THIS instance contends for the ensemble audio slot.

        `WANTS_AUDIO_LOCK` declares the capability at the class level;
        instances opt out when their audio is actually disabled (e.g. a muted
        video). SID-driving scenes (waveform/midi) output through the chip
        regardless of the AudioStreamer, so they don't override this."""
        return self.WANTS_AUDIO_LOCK

    def features(self) -> MusicModulation | None:
        """A live music-feature snapshot for this scene, or None when the scene
        has no music source. Consumed by process-wide reactive sinks that run
        outside the render loop (e.g. the WLED audio-sync broadcaster). Default:
        no music. SID-driven scenes override to expose their emulator state."""
        return None

    @property
    def wled_label(self) -> str:
        """Stable, human label for the WLED effect list + preset-name defaults.
        Defaults to the scene name. Scenes whose `name` tracks a *randomized*
        asset (e.g. a waveform scene picking a random SID from a pool, whose
        `name` becomes the currently-loaded tune) override this to a stable
        pool-level label — so the WLED effect dropdown doesn't churn as the asset
        rotates, and a saved preset doesn't falsely promise the one asset that
        happened to be loaded when it was saved (recall re-picks a different
        one)."""
        return self.name

    def _set_derived_duration(self, duration_s: float) -> None:
        """Set `duration_s` by the scene's own rule (from the content, or a
        configured value it re-applies), not from the live menu, so that
        `_duration_set_live` can tell the two apart."""
        self.duration_s = duration_s
        self._derived_duration_s = duration_s

    def _duration_set_live(self) -> bool:
        """True when `duration_s` differs from what `_set_derived_duration`
        last set: the live menu's DURATION changed it, and that is an explicit
        duration from then on, as one in the config is.

        Compared within a microsecond, not exactly: the menu steps by adding
        and subtracting its step, so +5 then -5 from a song length such as
        123.456 lands on 123.45600000000002, and that is no change."""
        if self._derived_duration_s is None:
            return False
        return not math.isclose(
            self.duration_s, self._derived_duration_s, rel_tol=1e-9, abs_tol=1e-6
        )

    def prepare_next(self) -> None:
        """Called by the Playlist right before the interstitial that
        precedes this scene is built. Randomized scenes override this to
        pick their file now so the "UP NEXT" card shows the real upcoming
        content (and so the pick isn't deferred to setup(), which runs
        after the card is already on screen). Default: no-op."""

    def keep_pick_for_resetup(self) -> None:
        """Called by the Playlist before it tears a scene down to run its
        setup() again (a setup the link failed), so the next setup() keeps
        the file this one picked rather than rolling a new one, which the
        "UP NEXT" card would not have named. Default: no-op."""

    def play_next_file(self) -> bool:
        """Called by the Playlist for a skip when this is its only scene: move
        on to another of the scene's files, by setting `is_done` so the next
        setup() picks one, or in place. False, having changed nothing, when
        there is no other file to try. Default: False."""
        return False

    def report_setup_failure(
        self, logger: logging.Logger, msg: str, *args: object, exc_info: bool = False
    ) -> None:
        """Log at ERROR why this scene cannot start, and keep the reason as
        `setup_failure` for a playlist that has no other scene to play and
        stops on it."""
        self.setup_failure = msg % args
        logger.error(msg, *args, exc_info=exc_info)

    def setup(self) -> None:
        self.is_done = False
        self.prev_frame = None
        for eff in self.effects:
            eff.reset()
        # Before the subclass brings audio up: mic start reads
        # the updated DSP params.
        self.dac_pacing = None
        if self.audio is not None:
            display = self.display_mode.name if self.display_mode is not None else None
            self.dac_pacing = _dac_pacing_for(self.api, self.display_mode)
            if isinstance(self.audio, AudioStreamer):
                self.audio.set_scene_rate(self.dac_pacing.sample_rate, display)
            self.audio.set_pre_emphasis(self.pre_emphasis)
        if self.display_mode is not None:
            self.display_mode.nmi_audio = isinstance(self.audio, AudioStreamer)
            self.display_mode.setup(self.api)
        mode_name = type(self.display_mode).__name__ if self.display_mode is not None else "none"
        fps_str = f"{self.target_fps:.0f}fps" if self.target_fps else "auto-fps"
        overlay_names = [getattr(ov, "name", type(ov).__name__) for ov in self.overlays]
        ov_str = ", ".join(overlay_names) if overlay_names else "no overlays"
        dur_str = "unbounded" if math.isinf(self.duration_s) else f"{self.duration_s:.1f}s"
        log.info(
            "scene %r: mode=%s duration=%s %s [%s]", self.name, mode_name, dur_str, fps_str, ov_str
        )

    def move_to_display(self, mode: DisplayMode) -> bool:
        """Show the rest of this scene in ``mode``, with its sound playing on
        and its place kept. Call it between frames. False when ``mode`` could
        not be shown, with the scene as it was, or silent when the sound could
        not be brought through. Raises LinkError with no picture up at all."""
        old = self.display_mode
        assert old is not None
        streamer = self.audio if isinstance(self.audio, AudioStreamer) else None
        mode.nmi_audio = streamer is not None
        mode.user_dim = old.user_dim
        mode.set_color_fit(old._color_fit)
        mode.set_color_map(old._color_map)
        self._hold_palette_changes()
        if not move_display(self.api, streamer, old, mode):
            self._carry_on_palette_changes()
            self.redraw()
            return False
        self.display_mode = mode
        if self.audio is not None:
            self.dac_pacing = _dac_pacing_for(self.api, mode)
        self._display_changed()
        self._carry_on_palette_changes()
        self.redraw()
        return True

    def _display_changed(self) -> None:
        """`display_mode` is another one, already on screen."""

    def _hold_palette_changes(self) -> None:
        """`display_mode` is about to be taken down. A scene whose machine
        palette changes with the picture sends no change until
        `_carry_on_palette_changes`: the C64 code that starts one, and the
        memory it reads, belong to the display mode."""

    def _carry_on_palette_changes(self) -> None:
        """`display_mode`, the same one or another, is up."""

    def apply_smoothing(self, img: np.ndarray) -> np.ndarray:
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        l = self.clahe.apply(l)
        img = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)

        if self.prev_frame is None or self.prev_frame.shape != img.shape:
            self.prev_frame = img.astype(np.float32)
        else:
            alpha = 0.6
            self.prev_frame = cv2.addWeighted(
                img.astype(np.float32), alpha, self.prev_frame, 1 - alpha, 0
            )
            img = self.prev_frame.astype(np.uint8)
        return img

    def _add_text(self, img: np.ndarray, t: float) -> np.ndarray:
        """`img` with the frame-number debug label and the on-screen message
        that belong on the frame for time `t`, if any, drawn into a copy."""
        if self.show_frame_numbers:
            img = _annotate_frame_number(img, self._frame_label(t))
        text = self._message_to_show()
        return _annotate_osd(img, text, self.osd.position) if text else img

    def _write_text(self, surface: TextSurface, t: float) -> None:
        """What `_add_text` draws, in characters of a character screen."""
        if self.show_frame_numbers:
            _write_message(surface, self._frame_label(t), "top")
        text = self._message_to_show()
        if text:
            _write_message(surface, text, self.osd.position)

    def _frame_label(self, t: float) -> str:
        raise NotImplementedError

    def _message_to_show(self) -> str | None:
        return self.osd.current()

    def process_frame(self, current_time: float) -> bool:
        raise NotImplementedError

    def redraw(self) -> None:
        """Have the next frame drawn even if its picture is the one already on
        screen, because something else has drawn over it. `redraw_due` is set
        until one has been: a tick can pass without a frame to draw."""
        self.redraw_due = True

    def redraw_held(self) -> None:
        """Draw the frame a held scene stopped at, in the display mode it has
        now. Call it repeatedly: it draws only when a redraw is due or the
        frame would look different, because its on-screen message expired, a
        finer decode of its picture came in or a write of it was lost, or when
        the display mode asks for it again."""
        img = self._picture_on_screen()
        if img is None:
            return
        text, epoch = self.osd.current(), self.api.delivery_epoch
        push_again = self.display_mode is not None and self.display_mode.push_again
        if not self.redraw_due and not push_again and self._held_look is not None:
            drawn_img, drawn_text, drawn_epoch = self._held_look
            if drawn_img is img and (drawn_text, drawn_epoch) == (text, epoch):
                return
        self._draw(img, self._drawn_at)
        self._held_look = (img, text, epoch)

    def _picture_on_screen(self) -> np.ndarray | None:
        """The source picture the last frame was drawn from, or None before
        the first."""
        return None

    def _draw(self, img: np.ndarray, t: float) -> None:
        """Put the source picture `img` on screen as the frame for time `t`."""
        raise NotImplementedError

    def freeze(self) -> bool:
        """Silence the sound and stop whatever advances the scene off the
        render thread, for a pause. The playlist renders nothing until
        `unfreeze`, so the picture holds by itself. False, having changed
        nothing, when this scene cannot be held in place. A frozen scene may
        be torn down without an `unfreeze`."""
        return False

    def unfreeze(self, held_s: float) -> None:
        """Carry on from where `freeze` stopped, `held_s` seconds later: move
        every wall-clock reference the scene keeps forward by that much."""
        raise NotImplementedError

    def teardown(self) -> None:
        # First, so a subclass's audio.stop() latency does not land on top of a
        # raster IRQ the mode still has hooked at $0314 (a hires or mhires mode
        # whose setup hooked the bank-swap IRQ; a no-op for every other mode).
        if self.display_mode is not None:
            try:
                self.display_mode.teardown(self.api)
            except Exception:
                log.exception("display_mode.teardown failed; continuing")


def _forces_a_palette(color: ColorCfg | None, mode: DisplayMode | None) -> TypeGuard[ColorCfg]:
    """Whether `mode` draws in the forced palette `color` asks for, or SHIFT
    can have it do so again."""
    asked = color is not None and color.force_palette
    return asked and mode is not None and "palette_mode" in mode.LIVE_CHOICES


def _maybe_start_rolling_palette(
    scene: Scene, color: ColorCfg | None, display_mode: DisplayMode | None
) -> RollingForcePalette | None:
    """Start a live rolling force_palette for a scene that can't pre-scan (webcam,
    wled sink, generative). Returns the started driver, or None when
    `_forces_a_palette` says it doesn't apply."""
    if not _forces_a_palette(color, display_mode):
        return None
    from c64cast.app.config import resolved_force_palette

    n_colors, indices = resolved_force_palette(color)
    fp = RollingForcePalette(n_colors=n_colors, indices=indices)
    fp.start()
    log.info("%s: live rolling force_palette (adapts to the source over ~30s)", scene.name)
    return fp


def _rolling_palette_for_new_display(
    fp: RollingForcePalette | None,
    scene: Scene,
    color: ColorCfg | None,
) -> RollingForcePalette | None:
    """The rolling palette `scene` needs in the display mode it has moved to:
    `fp` itself where both modes use one, so the colors found so far stay."""
    if _forces_a_palette(color, scene.display_mode):
        return fp or _maybe_start_rolling_palette(scene, color, scene.display_mode)
    if fp is not None:
        fp.stop()
    return None


def _scene_hardware_palette(
    api: C64Backend, color: ColorCfg, display_mode: DisplayMode | None
) -> HardwarePalette | None:
    """The run's palette pusher, when this scene's `[color].hardware_palette`
    asks for one and the run could provision it."""
    if not wants_hardware_palette(color) or display_mode is None:
        return None
    return getattr(api, "hardware_palette", None)


class _HardwarePrescan(NamedTuple):
    """A video's pre-scan, kept for the next setup of the same source."""

    key: tuple[object, ...]
    fit: Any
    frames: list[np.ndarray]


def _shaped_for_fit(scene: Scene, frames: list[np.ndarray]) -> list[np.ndarray]:
    """A sample of `frames` as the scene's display mode will quantize them.
    Any fit or forced map the mode needs must already be installed, since the
    shaping reads them."""
    assert scene.display_mode is not None
    sampler = FrameSampler()
    for f in frames:
        sampler.add(f)
    return [scene.display_mode.quantizer_input(f, fitted=True) for f in sampler.frames]


def _push_source_palette(scene: Scene, control: HardwarePalette, frames: list[np.ndarray]) -> None:
    """Fit the machine's colors to `frames` and push the result."""
    shaped = _shaped_for_fit(scene, frames)
    table = derive_hardware_palette(
        shaped, control.machine_palette, channel_bits=control.channel_bits
    )
    if table is None:
        control.show_machine()
    else:
        control.show(table, scene.name)


def _apply_rolling_palette(
    fp: RollingForcePalette | None, display_mode: DisplayMode | None, frame: np.ndarray
) -> None:
    """Feed the clean frame to the rolling driver and install any newly baked
    map. Called each frame before quantization; cheap (the k-means runs on the
    driver's worker thread, not here)."""
    if fp is None or display_mode is None:
        return
    fp.submit_frame(frame)
    cmap = fp.poll_colormap()
    if cmap is not None:
        display_mode.set_color_map(cmap)
        log.debug("rolling force_palette → %d colors %s", len(cmap.indices), list(cmap.indices))


def _color_held_picture(
    scene: Scene, fp: RollingForcePalette | None, img: np.ndarray | None
) -> None:
    """Give a held picture the forced palette its new display mode applies,
    when the mode it came from had found none to hand on. One it did hand on
    stays, so that the held colors do not drift."""
    mode = scene.display_mode
    if img is None or mode is None or mode._color_map is not None:
        return
    _apply_rolling_palette(fp, mode, img)
    if mode._color_map is not None:
        scene.redraw()


def _start_scene_mic(scene: Scene, audio_cfg: AudioCfg) -> None:
    """Start the live mic for a webcam or blank scene. The mic path is always
    the 4-bit DAC streamer; the sampler is a video-only backend.

    A configured input that cannot be honored leaves the scene silent with an
    error rather than ending the show: the picture is still worth having, and
    the alternative the streamer used to take, the system default input, is a
    laptop's own microphone."""
    if not isinstance(scene.audio, AudioStreamer):
        return
    # A mode that installs the bank-swap merged dispatcher at $0314 owns that
    # vector, so the mic REU pump must skip its own hook.
    skip_hook = scene.audio.use_reu_pump and reu_pump_skips_irq_hook(scene.display_mode)
    try:
        scene.audio.start_mic(
            audio_cfg.device,
            audio_cfg.mic_sensitivity,
            audio_cfg.noise_gate,
            skip_irq_vector_hook=skip_hook,
        )
    except AudioInputDeviceError as e:
        log.error("scene %r: no mic audio — %s", scene.name, e)


class WebcamScene(Scene):
    """Live webcam scene optimized for low latency.

    Reads each camera frame and pushes it straight through to the display
    mode — no delay buffer. Audio is attached whenever the global
    [audio].enabled is on; a per-scene `audio = false` opts back out (see
    config.SceneCfg.audio). When attached, mic capture runs independently
    of the video (no sync).

    See docs/architecture/scenes.md#webcamscene--tuned-for-latency.
    """

    def __init__(
        self,
        api: C64Backend,
        audio: AudioStreamer | None,
        display_mode: DisplayMode,
        source: WebcamSource,
        audio_cfg: AudioCfg,
        name: str,
        color: ColorCfg | None = None,
        pixel_aspect: str = "auto",
    ):
        super().__init__(api, audio, display_mode, name)
        self.pixel_aspect = pixel_aspect
        self.source = source
        self.audio_cfg = audio_cfg
        self.start_time = 0.0
        self._frame_count = 0
        self._color = color
        self._rolling_fp: RollingForcePalette | None = None
        self._shown: np.ndarray | None = None

    def setup(self) -> None:
        super().setup()
        self.start_time = time.time()
        self._frame_count = 0
        self._shown = None
        self._rolling_fp = _maybe_start_rolling_palette(self, self._color, self.display_mode)
        _start_scene_mic(self, self.audio_cfg)

    def _display_changed(self) -> None:
        self._rolling_fp = _rolling_palette_for_new_display(self._rolling_fp, self, self._color)

    def _read_frame(self) -> np.ndarray | None:
        img = self.source.read()
        if img is None:
            return None
        img = self.apply_smoothing(img)
        img = crop_to_aspect(img, self.fit_aspect())
        return cv2.flip(img, 1)

    def process_frame(self, current_time: float) -> bool:
        if (current_time - self.start_time) >= self.duration_s:
            return False
        img = self._read_frame()
        if img is not None:
            # Before annotation, so the rolling force_palette stats the shown
            # picture and not the debug digits.
            _apply_rolling_palette(self._rolling_fp, self.display_mode, img)
            self._shown = img
            self._frame_count += 1
            self._draw(img, current_time)
        return True

    def _picture_on_screen(self) -> np.ndarray | None:
        return self._shown

    def _frame_label(self, t: float) -> str:
        return f"{timecode(t - self.start_time)} f{self._frame_count}"

    def _draw(self, img: np.ndarray, t: float) -> None:
        assert self.display_mode is not None
        _render_with_overlays(
            self.display_mode,
            self.api,
            img,
            self.overlays,
            t,
            self,
            add_text=self._add_text,
        )

    def redraw_held(self) -> None:
        _color_held_picture(self, self._rolling_fp, self._shown)
        super().redraw_held()

    def freeze(self) -> bool:
        if self.audio:
            self.audio.pause_output()
        return True

    def unfreeze(self, held_s: float) -> None:
        self.start_time += held_s
        if self.audio:
            self.audio.resume_output()

    def teardown(self) -> None:
        fp, self._rolling_fp = self._rolling_fp, None
        steps: list[tuple[str, Callable[[], object]]] = [("base teardown", super().teardown)]
        if fp is not None:
            steps.append(("rolling palette stop", fp.stop))
        if self.audio:
            steps.append(("audio stop", self.audio.stop))
        run_teardown_steps(log, type(self).__name__, steps)


def _effect_modulation(
    scene: Scene, eff: FrameEffect, audio_mod: MusicModulation | None
) -> MusicModulation | None:
    """The MusicModulation snapshot a layer should react to, per its
    `mod_source`: "audio" → the scene's feed, "clock" → the beat grid (via
    `scene.clock_modulation`, None-safe), "off" (or anything else) → None (never
    react — the byte-stable baseline). The beat goes on during a pause, so a
    held scene keeps the snapshot of the frame it stopped at."""
    src = getattr(eff, "mod_source", "audio")
    if src == "audio":
        return audio_mod
    if src == "clock":
        clock = scene.clock_modulation
        if scene.held_at is None:
            scene._drawn_beat = clock.features() if clock is not None else None
        return scene._drawn_beat
    return None


def _apply_effect_chain(
    scene: Scene, frame: np.ndarray, t: float, audio_mod: MusicModulation | None
) -> np.ndarray:
    """Run the scene's effect chain over `frame`, layer by layer, in order.
    Disabled layers (bypass) are skipped as exact identity; each enabled layer
    gets the snapshot its `mod_source` selects. A layer that raises is dropped
    from the chain (disabled) and the pre-layer frame carries on — one bad
    effect never kills the scene. Iterates a copy of the list so a failing
    layer can be removed without disturbing the loop, and copies of the layers
    while the scene is held, whose trails are not to fade meanwhile."""
    held = scene.held_at is not None
    for eff in copy.deepcopy(scene.effects) if held else list(scene.effects):
        if not getattr(eff, "enabled", True):
            continue
        try:
            frame = eff.apply(frame, t, _effect_modulation(scene, eff, audio_mod))
        except Exception:
            log.exception(
                "effect %r failed on %r — disabling",
                getattr(eff, "name", eff),
                scene.name,
            )
            if eff in scene.effects:
                scene.effects.remove(eff)
    return frame


def _render_with_overlays(
    display_mode: DisplayMode,
    api: C64Backend,
    frame: np.ndarray | None,
    overlays: list[Overlay],
    t: float,
    scene: Scene,
    modulation: MusicModulation | None = None,
    add_text: Callable[[np.ndarray, float], np.ndarray] | None = None,
) -> None:
    """Compose the frame, let buffer-painting overlays mutate it, then push.

    For display modes that support compose(): build screen+color buffers,
    invoke each compose-based overlay's compose() to paint into them, then
    push once. Single combined write per frame — no scene/overlay flicker
    from interleaved writes.

    For display modes that don't (bitmap modes): fall back to render().
    Bitmap overlays don't paint into screen/color RAM, so there's nothing
    to compose.

    `frame` may be None for BlankDisplayMode (no video input). The base
    DisplayMode.compose/render signature requires a real array, so callers
    that hit the None branch supply an empty placeholder — Blank's compose
    ignores its arg, and bitmap modes never get a None frame in practice.

    The per-scene pixel effect *chain* (scene.effects), if any, transforms the
    source frame here — before downscale/quantization — each layer in order, so
    it applies uniformly to every frame-bearing scene. A disabled layer
    (`enabled = False`, a live bypass toggle) is skipped (exact identity). Each
    layer's `mod_source` selects which `MusicModulation` snapshot drives it:
    "audio" gets the scene's feed (`modulation`, None on non-reactive scenes),
    "clock" gets the beat grid (`scene.clock_modulation`), "off" gets None.
    Skipped entirely when there's no frame (Blank). A failing layer disables
    itself (dropped from the chain) rather than killing the scene."""
    prof = get_profiler()
    scene._drawn_at = t
    if frame is not None:
        if scene.effects:
            frame = _apply_effect_chain(scene, frame, t, modulation)
        if add_text is not None and not display_mode.draws_text_as_characters:
            # After the effects: trails would smear the text into later frames.
            frame = add_text(frame, t)
    frame_arg = frame if frame is not None else np.empty(0, dtype=np.uint8)
    if not display_mode.supports_compose:
        with prof.stage("render"):
            display_mode.render(api, frame_arg)
        scene.redraw_due = False
        return
    with prof.stage("compose"):
        buffers = display_mode.compose(frame_arg)
    with prof.stage("overlay_compose"):
        for ov in overlays:
            if not getattr(ov, "PAINTS_INTO_BUFFERS", False):
                continue
            if getattr(ov, "disabled", False):
                continue
            try:
                ov.compose(buffers, scene, t)
            except Exception:
                log.exception(
                    "overlay %r compose failed on %r — disabling",
                    getattr(ov, "name", ov),
                    scene.name,
                )
                ov.disabled = True
    if add_text is not None and display_mode.draws_text_as_characters:
        scene._write_text(buffers["text"], t)
    # Cached at full brightness so a freeze+dim fade-out can re-push without
    # re-composing; apply_fade never mutates the cached buffers.
    display_mode.last_buffers = buffers
    if display_mode.fade_alpha < 1.0 or display_mode.user_dim < 1.0:
        buffers = display_mode.apply_fade(buffers)
    with prof.stage("push"):
        display_mode.push(api, buffers)
    scene.redraw_due = False


class SourceScene(Scene):
    """Composable scene: a FrameSource × an AudioSource × a display mode.

    Read a frame from the source at the scene clock, run the scene's effect
    chain (inside _render_with_overlays), quantize via the display mode, push —
    overlays compose on top. The source decides the scene's lifetime: infinite
    sources (generative art) run until `duration_s`; a finite source ends the
    scene when it reports `finished`, and so does a finite audio source (an
    audio file at its end).

    `duration_follows_audio` (set by `build_scene` for an audio-file scene with
    no explicit `duration_s`) re-sizes the scene at every `setup()` from the
    file that setup picked: unbounded when the file has a length, so the scene
    runs until the audio source reports `finished`, and the scene-type default
    when it has none (a live stream, which has no end to wait for).

    Audio is delegated to the AudioSource building block, chosen independently
    of the video source. The base `audio` reference is still passed so the
    shared streamer's per-scene pre-emphasis hook works; the AudioSource owns
    start/stop.
    """

    def __init__(
        self,
        api: C64Backend,
        audio: SceneAudio | None,
        display_mode: DisplayMode,
        source: FrameSource,
        audio_source: AudioSource,
        name: str,
        color: ColorCfg | None = None,
    ):
        super().__init__(api, audio, display_mode, name)
        self.source = source
        self.audio_source = audio_source
        self.start_time = 0.0
        self._frame_count = 0
        self._color = color
        self._rolling_fp: RollingForcePalette | None = None
        self._shown: np.ndarray | None = None
        self._shown_modulation: MusicModulation | None = None
        self.duration_follows_audio = False
        self._unsized_duration_s: float | None = None

    def sync_duration_to_audio(self) -> None:
        """Apply `duration_follows_audio` for the audio source's current pick.

        A `duration_s` changed since the last sync (the live menu's DURATION)
        is an explicit duration from then on, as one in the config is."""
        if not self.duration_follows_audio:
            return
        if self._duration_set_live():
            self.duration_follows_audio = False
            return
        if self._unsized_duration_s is None:
            self._unsized_duration_s = self.duration_s
        has_length = float(getattr(self.audio_source, "duration_s", 0.0) or 0.0) > 0.0
        self._set_derived_duration(math.inf if has_length else self._unsized_duration_s)

    def competes_for_audio_lock(self) -> bool:
        return self.audio_source.wants_audio_lock

    def features(self) -> MusicModulation | None:
        return self.audio_source.features()

    def freeze(self) -> bool:
        return self.audio_source.freeze()

    def unfreeze(self, held_s: float) -> None:
        self.start_time += held_s
        self.audio_source.unfreeze(held_s)

    def _display_changed(self) -> None:
        assert self.display_mode is not None
        self.audio_source.follow_display(self.display_mode)
        self._rolling_fp = _rolling_palette_for_new_display(self._rolling_fp, self, self._color)

    def play_next_file(self) -> bool:
        if not getattr(self.audio_source, "has_other_files", False):
            return False
        self.is_done = True
        return True

    def setup(self) -> None:
        super().setup()
        self.start_time = time.time()
        self._frame_count = 0
        self._shown = None
        self.source.setup()
        self.audio_source.setup()
        self.sync_duration_to_audio()
        # A SID audio source kicks its player through run_prg, which re-inits
        # the machine to text mode and clobbers the VIC registers super().setup()
        # just wrote; re-assert the display after it, against invalidated cache.
        if self.display_mode is not None and getattr(self.audio_source, "resets_display", False):
            self.api.invalidate_cache()
            self.display_mode.setup(self.api)
        # After any display re-assert above, so it installs onto the settled mode.
        self._rolling_fp = _maybe_start_rolling_palette(self, self._color, self.display_mode)

    def process_frame(self, current_time: float) -> bool:
        if self.source.finished or self.audio_source.finished:
            return False
        if (current_time - self.start_time) >= self.duration_s:
            return False
        modulation = self.audio_source.features()
        frame = self.source.read(current_time - self.start_time, modulation)
        if frame is not None:
            _apply_rolling_palette(self._rolling_fp, self.display_mode, frame)
            self._shown, self._shown_modulation = frame, modulation
            self._frame_count += 1
            self._draw(frame, current_time)
        return True

    def _picture_on_screen(self) -> np.ndarray | None:
        return self._shown

    def _frame_label(self, t: float) -> str:
        return f"{timecode(t - self.start_time)} f{self._frame_count}"

    def _draw(self, img: np.ndarray, t: float) -> None:
        assert self.display_mode is not None
        _render_with_overlays(
            self.display_mode,
            self.api,
            img,
            self.overlays,
            t,
            self,
            self._shown_modulation,
            add_text=self._add_text,
        )

    def redraw_held(self) -> None:
        _color_held_picture(self, self._rolling_fp, self._shown)
        super().redraw_held()

    def teardown(self) -> None:
        fp, self._rolling_fp = self._rolling_fp, None
        steps: list[tuple[str, Callable[[], object]]] = [("base teardown", super().teardown)]
        if fp is not None:
            steps.append(("rolling palette stop", fp.stop))
        steps += [
            ("audio source teardown", self.audio_source.teardown),
            ("source teardown", self.source.teardown),
        ]
        run_teardown_steps(log, type(self).__name__, steps)


class BlankScene(Scene):
    """A scene with no video input — just a blank canvas for overlays.

    Pairs with BlankDisplayMode (configurable border + background). Useful
    as a stage for title cards, big-text scrollers, RSS tickers, etc.,
    where a webcam feed would just compete with the overlays.
    """

    def __init__(
        self,
        api: C64Backend,
        audio: AudioStreamer | None,
        display_mode: DisplayMode,
        audio_cfg: AudioCfg,
        name: str,
    ):
        super().__init__(api, audio, display_mode, name)
        self.audio_cfg = audio_cfg
        self.start_time = 0.0

    def setup(self) -> None:
        super().setup()
        self.start_time = time.time()
        _start_scene_mic(self, self.audio_cfg)

    def process_frame(self, current_time: float) -> bool:
        # Paints past duration_s too: the Playlist's overlay busy-defer flips
        # is_done back to False, and a scene that stopped rendering there would
        # freeze the screen mid-message.
        assert self.display_mode is not None
        active = (current_time - self.start_time) < self.duration_s
        try:
            _render_with_overlays(
                self.display_mode, self.api, None, self.overlays, current_time, self
            )
        except LinkError:
            # The playlist keeps a scene whose frame hit a dead link, so a
            # re-raise past duration_s would hold this one until the link
            # came back, or forever on a refusal that never clears.
            if active:
                raise
            return False
        return active

    def freeze(self) -> bool:
        if self.audio:
            self.audio.pause_output()
        return True

    def unfreeze(self, held_s: float) -> None:
        self.start_time += held_s
        if self.audio:
            self.audio.resume_output()

    def teardown(self) -> None:
        super().teardown()
        if self.audio:
            self.audio.stop()


class MediaFileMixin:
    """Shared `file =` spec plumbing for the media-file scenes (slideshow /
    video / launcher). Owns candidate resolution, the random per-setup pick,
    and the interstitial pre-pick; a concrete scene sets
    ``MEDIA_EXTS``/``MEDIA_LABEL`` and provides the annotated instance
    attrs."""

    # Whether the last pick succeeded; a failed one is rolled again.
    _pick_held: bool = False
    _candidate_count: int = 0

    MEDIA_EXTS: ClassVar[tuple[str, ...]] = ()
    MEDIA_LABEL: ClassVar[str] = ""

    file_spec: str
    filepath: str
    is_done: bool
    _rotation: FileRotation
    name_after_content: Callable[[str], None]
    _prepared: bool
    report_setup_failure: Callable[..., None]

    def _resolve_candidates(self) -> list[str]:
        from c64cast.app.scene_factory import resolve_file_spec

        return resolve_file_spec(self.file_spec, self.MEDIA_EXTS, label=self.MEDIA_LABEL)

    def _display_name_for(self, filepath: str) -> str:
        """The name to show for a picked file: its basename by default.
        Overridden by scene types that can read a real name out of the file
        itself (VideoScene: a container `title` tag) rather than settling
        for the filename."""
        return _display_name(filepath)

    def _content_name_for(self, filepath: str) -> str:
        return f"{self.MEDIA_LABEL.title()}: {self._display_name_for(filepath)}"

    def _initial_scene_name(self, candidates: list[str]) -> str:
        """The build-time scene name: the file's basename for a single-entry
        pool, each spec entry's basename for a multi-entry one (the picked
        file's basename gets prefixed at each setup)."""
        from c64cast.app.scene_factory import split_file_spec

        if len(candidates) == 1:
            return self._content_name_for(candidates[0])
        entries = ", ".join(_media_basename(e) for e in split_file_spec(self.file_spec))
        return f"{self.MEDIA_LABEL.title()}: {entries}"

    def _pick_filepath(self) -> bool:
        """Re-resolve the spec (directories rescan between iterations so
        newly dropped files become eligible), pick the rotation's next file, and
        name an unnamed scene after the picked file (extension stripped) so
        the interstitial card + heartbeat log show it. Returns False if the spec
        no longer resolves to anything."""
        self._pick_held = False
        try:
            candidates = self._resolve_candidates()
        except ValueError as e:
            self.report_setup_failure(
                log,
                "%s: file spec %r failed to resolve at setup: %s",
                self.MEDIA_LABEL,
                self.file_spec,
                e,
            )
            return False
        self.filepath = self._rotation.order(candidates)[0]
        self._rotation.take(self.filepath)
        self._candidate_count = len(candidates)
        self._pick_held = True
        self.name_after_content(self._content_name_for(self.filepath))
        if len(candidates) > 1:
            log.info(
                "%s: picked %s from %d candidates",
                self.MEDIA_LABEL,
                _media_basename(self.filepath),
                len(candidates),
            )
        return True

    def prepare_next(self) -> None:
        """Pick the upcoming file now so the preceding interstitial shows
        the real filename instead of the directory spec / a stale prior
        pick. setup() consumes this pick (skips re-rolling)."""
        if self._pick_filepath():
            self._prepared = True

    def keep_pick_for_resetup(self) -> None:
        self._prepared = self._pick_held

    def play_next_file(self) -> bool:
        if not self._pick_held or self._candidate_count < 2:
            return False
        self.is_done = True
        return True


# 8192 x 8192: 192 MB of BGR, against the ~3 GB OpenCV's own 2^30 limit allows.
MAX_PICTURE_PIXELS = 1 << 26


_REDUCED_DECODES = (
    (8, cv2.IMREAD_REDUCED_COLOR_8),
    (4, cv2.IMREAD_REDUCED_COLOR_4),
    (2, cv2.IMREAD_REDUCED_COLOR_2),
)


def _decode_flag(width: int, height: int, target: DecodeTarget | None) -> int:
    """The coarsest `cv2.imread` reduction of a JPEG that still leaves at
    least the pixels `_plan_decode_size` asks for, decoded at that scale
    inside libjpeg."""
    planned = _plan_decode_size(width, height, target) if target else None
    if planned is None:
        return cv2.IMREAD_COLOR
    for factor, flag in _REDUCED_DECODES:
        if width // factor >= planned[0] and height // factor >= planned[1]:
            return flag
    return cv2.IMREAD_COLOR


def _decode_picture(path: str, target: DecodeTarget | None = None) -> np.ndarray | None:
    """The picture at `path` as BGR, reduced toward `target` where that
    loses nothing the mode keeps, or
    None, with a WARNING saying why, when it cannot be sized from its header,
    is larger than `MAX_PICTURE_PIXELS`, or does not decode."""
    try:
        size = picture_size(path)
        jpeg = is_jpeg(path)
    except OSError as e:
        log.warning("slideshow: cannot read %s (%s); skipping", path, e)
        return None
    if size is None:
        log.warning("slideshow: %s has no PNG, JPEG, BMP or WebP header; skipping", path)
        return None
    width, height = size
    if width * height > MAX_PICTURE_PIXELS:
        log.warning(
            "slideshow: %s is %dx%d, over the %d-pixel limit; skipping",
            path,
            width,
            height,
            MAX_PICTURE_PIXELS,
        )
        return None
    # OpenCV reduces every other format with a bilinear resize after a full
    # decode, which samples a few source pixels per output pixel and drops
    # the rest; _shrink_for_display's INTER_AREA averages them all.
    flag = _decode_flag(width, height, target) if jpeg else cv2.IMREAD_COLOR
    img = cv2.imread(path, flag)
    if img is None:
        log.warning("slideshow: failed to decode %s; skipping", path)
    return img


class SlideshowScene(MediaFileMixin, Scene):
    """Cycle through still images for the scene's duration.

    File spec mirrors VideoScene's grammar (comma-separated paths,
    directories, and globs — see `resolve_file_spec`). Each `setup()`
    re-resolves so directory contents can change between iterations. A
    shuffle-and-walk picker guarantees every image in the pool gets shown
    before any repeats; the first pick after a reshuffle is swapped with
    the second when the pool has more than one entry, so the same image
    never appears twice back-to-back across reshuffle boundaries.

    Per-image timing is controlled by `image_duration_s`; total scene
    runtime by the base-class `duration_s`. The two are independent —
    cycling stops when `duration_s` expires regardless of how many images
    have been shown.

    No audio (silent like BlankScene). No CLAHE / temporal EMA — the
    webcam smoothing pipeline blends consecutive frames, which would
    produce ugly cross-fades between unrelated stills.
    """

    MEDIA_EXTS = PICTURE_EXTS
    MEDIA_LABEL = "slideshow"

    def __init__(
        self,
        api: C64Backend,
        display_mode: DisplayMode,
        file: str,
        *,
        image_duration_s: float = 5.0,
        display_spec: str | None = "mhires",
        wiring: DisplayWiring | None = None,
        color: ColorCfg | None = None,
        aspect_mode: str = "crop",
        pixel_aspect: str = "auto",
    ):
        from c64cast.app.config import ColorCfg
        from c64cast.app.scene_factory import DisplayWiring

        self.file_spec = file
        self.image_duration_s = float(image_duration_s)
        self.aspect_mode = aspect_mode
        self.pixel_aspect = pixel_aspect
        # Drives the display-mode shaping at construction and the per-slide
        # color fit / forced-palette remap recomputed in _advance_image.
        self._color = color if color is not None else ColorCfg()
        # May be "random" — re-resolved at every setup() so single-scene loops
        # get a fresh display mode per iteration.
        self.display_spec = display_spec
        # Stashed whole: it carries the raw [video] tri-states plus the probe
        # verdicts, so a `display = "random"` re-pick can re-decide REU staging
        # / double-buffer / flicker against its own concrete mode.
        self._display_wiring = wiring if wiring is not None else DisplayWiring(color=self._color)
        candidates = self._resolve_candidates()
        super().__init__(api, None, display_mode, self._initial_scene_name(candidates))
        self._candidates = candidates
        self._shuffle_bag: list[str] = []
        self._current_path: str | None = None
        self._current_img: np.ndarray | None = None
        # The slide without its letterbox bars, which the color statistics
        # read.
        self._current_picture: np.ndarray | None = None
        self._image_start: float = 0.0
        self.start_time: float = 0.0
        self._prepared = False
        self._hw_palette: HardwarePalette | None = None
        self._slide_pusher: ShotPusher | None = None
        self._decoder: ThreadPoolExecutor | None = None
        self._upcoming: tuple[str, Future[np.ndarray | None]] | None = None

    def _maybe_rebuild_display_mode(self) -> None:
        """When display_spec is "random", pick a fresh concrete mode and
        rebuild the DisplayMode. Tears down the previous one cleanly. No-op
        otherwise.

        The wiring goes back through the factory's own
        `build_wired_display_mode`, so this cannot drift from the mode the
        factory built at load time. Only `has_buffer_overlays` is recomputed,
        because overlays are attached after construction."""
        if self.display_spec != "random":
            return
        from c64cast.app.scene_factory import (
            _resolve_slideshow_display,
            build_wired_display_mode,
        )

        new_name = _resolve_slideshow_display(self.display_spec)
        old = self.display_mode
        if old is not None:
            try:
                old.teardown(self.api)
            except Exception:
                log.exception("slideshow: prior display_mode teardown failed; continuing")
        self.display_mode = build_wired_display_mode(
            new_name,
            replace(
                self._display_wiring,
                has_buffer_overlays=any(
                    getattr(ov, "PAINTS_INTO_BUFFERS", False) for ov in self.overlays
                ),
            ),
        )
        log.info("slideshow: display = random → %s", new_name)

    def _advance_image(self) -> None:
        """Show the next slide: the one `_queue_next_slide` decoded ahead when
        there is one, else the next from the shuffle bag, decoded here."""
        undecodable: set[str] = set()
        upcoming, self._upcoming = self._upcoming, None
        while True:
            if upcoming is not None:
                path, img = upcoming[0], upcoming[1].result()
                upcoming = None
            else:
                next_path = self._pop_next_path(undecodable)
                if next_path is None:
                    self.report_setup_failure(
                        log,
                        "slideshow: none of the %d picture(s) for %r could be decoded",
                        len(self._candidates),
                        self.file_spec,
                    )
                    self.is_done = True
                    return
                path, img = next_path, self._load_slide(next_path)
            if img is None:
                undecodable.add(path)
                self._shuffle_bag = [p for p in self._shuffle_bag if p != path]
                continue
            self._show_slide(path, img)
            return

    def _pop_next_path(self, undecodable: set[str]) -> str | None:
        """Pop the next path from the shuffle bag, reshuffling the pool when
        it is empty. None when nothing in the pool is left to try."""
        if not self._shuffle_bag:
            self._shuffle_bag = [p for p in self._candidates if p not in undecodable]
            if not self._shuffle_bag:
                return None
            random.shuffle(self._shuffle_bag)
            # No-immediate-repeat across reshuffle boundaries.
            if len(self._shuffle_bag) > 1 and self._shuffle_bag[0] == self._current_path:
                self._shuffle_bag[0], self._shuffle_bag[1] = (
                    self._shuffle_bag[1],
                    self._shuffle_bag[0],
                )
        return self._shuffle_bag.pop(0)

    def _load_slide(self, path: str) -> np.ndarray | None:
        """The part of the picture at ``path`` the scene's ``aspect_mode``
        shows, not yet padded to the screen."""
        aspect = self.fit_aspect()
        target = self.decode_target(aspect)
        img = _decode_picture(path, target)
        if img is None:
            return None
        return crop_for_mode(self._shrink_for_display(img, target), self.aspect_mode, aspect)

    def _queue_next_slide(self) -> None:
        """Start decoding the slide after the one on screen, off the render
        thread, so the advance only has to install it."""
        if self._upcoming is not None or self.is_done:
            return
        path = self._pop_next_path(set())
        if path is None:
            return
        if self._decoder is None:
            self._decoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="slideshow-decode")
        self._upcoming = (path, self._decoder.submit(self._load_slide, path))

    def _stop_decoder(self) -> None:
        decoder, self._decoder = self._decoder, None
        upcoming, self._upcoming = self._upcoming, None
        if upcoming is not None:
            self._shuffle_bag.insert(0, upcoming[0])
        if decoder is not None:
            decoder.shutdown(wait=True, cancel_futures=True)

    def _display_changed(self) -> None:
        """Take the slide on screen and the one after it at the size the new
        mode shows. The slide keeps the time it has left. The scene stays in
        this mode on later laps too, a "random" display included."""
        if self.display_spec == "random":
            assert self.display_mode is not None
            self.display_spec = self.display_mode.name
        self._stop_decoder()
        if self._current_path is not None:
            img = self._load_slide(self._current_path)
            if img is not None:
                self._install_slide(img)
        self._queue_next_slide()

    def _show_slide(self, path: str, img: np.ndarray) -> None:
        self._current_path = path
        self._install_slide(img)
        self.name_after_content(self._content_name_for(path))
        self._image_start = time.time()
        log.info(
            "slideshow: showing %s (%d remaining in bag)",
            os.path.basename(path),
            len(self._shuffle_bag),
        )

    def _install_slide(self, img: np.ndarray) -> None:
        self._current_picture = img
        self._current_img = pad_for_mode(img, self.aspect_mode, self.fit_aspect())
        if self.display_mode is not None:
            c = self._color
            if c.auto_fit:
                # Full strength: the display mode lerps it by
                # [color].auto_fit_strength at apply time.
                fit_acc = ColorFitAccumulator(strength=1.0)
                fit_acc.add(img)
                self.display_mode.set_color_fit(fit_acc.result())
            if c.force_palette:
                from c64cast.app.config import resolved_force_palette

                n_colors, indices = resolved_force_palette(c)
                map_acc = ColorMapAccumulator(n_colors=n_colors, indices=indices)
                map_acc.add(img)
                self.display_mode.set_color_map(map_acc.result())

    def _shrink_for_display(self, img: np.ndarray, target: DecodeTarget | None) -> np.ndarray:
        """`img` at the size VideoScene decodes to, once per slide: the mode
        resizes the held still on every frame."""
        size = _plan_decode_size(img.shape[1], img.shape[0], target) if target else None
        if size is None:
            return img
        return cv2.resize(img, size, interpolation=cv2.INTER_AREA)

    def _pick_first_image(self) -> bool:
        """Reset the shuffle bag and load the opening slide (naming
        an unnamed scene after it, extension stripped). Returns False if the file
        spec no longer resolves to anything."""
        self._pick_held = False
        self._maybe_rebuild_display_mode()
        self._shuffle_bag = []
        self._current_path = None
        self._current_img = None
        self._current_picture = None
        try:
            self._candidates = self._resolve_candidates()
        except ValueError as e:
            self.report_setup_failure(
                log, "slideshow: file spec %r failed to resolve at setup: %s", self.file_spec, e
            )
            return False
        self._advance_image()
        self._pick_held = self._current_img is not None
        return True

    def prepare_next(self) -> None:
        """Load the opening slide now so the preceding interstitial shows
        the actual first image rather than the directory spec / the last
        slide of the previous run. setup() consumes this pick."""
        if self._pick_first_image():
            self._prepared = True

    def setup(self) -> None:
        if self._prepared:
            self._prepared = False
        elif not self._pick_first_image():
            super().setup()
            self.is_done = True
            return
        super().setup()
        # prepare_next may have loaded the slide seconds ago, during the
        # interstitial, so its _image_start would short-change the first slide.
        self.start_time = time.time()
        self._image_start = time.time()
        # super().setup() just cleared is_done, so a failed decode above has to
        # re-assert it.
        if self._current_img is None:
            self.is_done = True
        # Here rather than in _advance_image, which prepare_next also runs
        # while the "UP NEXT" card is on screen.
        self._hw_palette = _scene_hardware_palette(self.api, self._color, self.display_mode)
        self._push_slide_palette()
        self._start_cued_palettes()
        self._queue_next_slide()

    def play_next_file(self) -> bool:
        if self._current_img is None or len(self._candidates) < 2:
            return False
        self._image_start = -math.inf
        return True

    def _push_slide_palette(self) -> None:
        if self._hw_palette is not None and self._current_picture is not None:
            _push_source_palette(self, self._hw_palette, [self._current_picture])
            # The push can take most of a second, which is not the slide's.
            self._image_start = time.time()

    def _start_cued_palettes(self) -> None:
        """Where a Kawari's flip can start a palette change, have each later
        slide's colors arrive with its picture. A plain push would recolor the
        old slide until the new one is dithered and sent."""
        control, mode = self._hw_palette, self.display_mode
        if control is None or mode is None or control.goes_from_host:
            return
        if not (control.follows_shots and mode.cues_palette_changes):
            return
        from c64cast.hw.hardware_palette import ShotPusher

        cue = partial(mode.cue_palette_change, control.frame_cue)
        self._slide_pusher = ShotPusher(control, cue)
        self._slide_pusher.start()

    def _hold_palette_changes(self) -> None:
        pusher, self._slide_pusher = self._slide_pusher, None
        if pusher is not None:
            pusher.hold()

    def _carry_on_palette_changes(self) -> None:
        self._start_cued_palettes()

    def _changes_colors_in_black(self) -> bool:
        """Whether the next slide's colors are pushed outright, which would
        recolor the slide on screen."""
        return (
            self._hw_palette is not None
            and self._slide_pusher is None
            and self._upcoming is not None
            and self._upcoming[0] != self._current_path
        )

    def _slide_brightness(self, t: float) -> float:
        """The slide's fade at `t`: up from black as it comes on, and down to
        black once its time is up."""
        shown = t - self._image_start
        fade = min(self.fade_duration_s, self.image_duration_s / 2)
        if fade <= 0:
            return 1.0 if shown < self.image_duration_s else 0.0
        left = self.image_duration_s + fade - shown
        return max(0.0, min(1.0, shown / fade, left / fade))

    def _prepare_slide_palette(self) -> PaletteShot | None:
        """The new slide's colors, loaded for the render that shows it, or
        None when they were pushed outright."""
        pusher = self._slide_pusher
        if pusher is None:
            self._push_slide_palette()
            return None
        assert self._current_picture is not None
        shot = PaletteShot(0.0)
        shot.frames = _shaped_for_fit(self, [self._current_picture])
        pusher.ready(shot)
        if not pusher.wait_loaded(SLIDE_PALETTE_WAIT_S):
            # The link refused the load, as it will for every slide once
            # pushing has been given up on.
            self._slide_pusher = None
            pusher.stop()
            self._push_slide_palette()
            return None
        self._image_start = time.time()
        return shot

    @property
    def pushes_hardware_palette(self) -> bool:
        """Whether setting this scene up pushes colors of its own."""
        return _scene_hardware_palette(self.api, self._color, self.display_mode) is not None

    def freeze(self) -> bool:
        return True

    def unfreeze(self, held_s: float) -> None:
        self.start_time += held_s
        self._image_start += held_s

    def teardown(self) -> None:
        control, self._hw_palette = self._hw_palette, None
        pusher, self._slide_pusher = self._slide_pusher, None
        steps: list[tuple[str, Callable[[], object]]] = [
            ("slide decoder stop", self._stop_decoder),
            ("base teardown", super().teardown),
        ]
        if pusher is not None:
            steps.append(("slide palette pushes stop", pusher.stop))
        if control is not None:
            steps.append(("hardware palette release", control.release))
        run_teardown_steps(log, type(self).__name__, steps)

    def process_frame(self, current_time: float) -> bool:
        if (current_time - self.start_time) >= self.duration_s:
            return False
        if self._current_img is None:
            return False
        assert self.display_mode is not None
        new_colors: PaletteShot | None = None
        due = (current_time - self._image_start) >= self.image_duration_s
        through_black = self._changes_colors_in_black()
        if through_black:
            self.display_mode.fade_alpha = self._slide_brightness(current_time)
            due = due and self.display_mode.fade_alpha <= 0
        if due:
            if through_black:
                self._draw(self._current_img, current_time)
            self._advance_image()
            if self.is_done or self._current_img is None:
                return False
            new_colors = self._prepare_slide_palette()
            self._queue_next_slide()
            if through_black or self._changes_colors_in_black():
                self.display_mode.fade_alpha = self._slide_brightness(current_time)
        self._draw(self._current_img, current_time, new_colors)
        return True

    def _picture_on_screen(self) -> np.ndarray | None:
        return self._current_img

    def _frame_label(self, t: float) -> str:
        return f"{timecode(t - self.start_time)} {os.path.basename(self._current_path or '')}"

    def _draw(self, img: np.ndarray, t: float, new_colors: PaletteShot | None = None) -> None:
        assert self.display_mode is not None
        pusher = self._slide_pusher
        pushes_colors = pusher is not None and pusher.before_render(new_colors)
        try:
            _render_with_overlays(
                self.display_mode,
                self.api,
                img,
                self.overlays,
                t,
                self,
                add_text=self._add_text,
            )
        finally:
            if pusher is not None and pushes_colors:
                pusher.after_render()


class VideoScene(MediaFileMixin, Scene):
    """PyAV-driven A/V playback with audio-master sync.

    The demuxer runs on its own thread, pushing resampled audio straight into
    the AudioStreamer queue. process_frame() asks the AudioStreamer for the
    current playback position and picks the latest video frame whose PTS ≤
    that position. Frames behind get dropped; frames ahead wait. Drift can't
    accumulate because the audio clock IS the reference.
    """

    WANTS_AUDIO_LOCK = True
    MEDIA_EXTS = VIDEO_EXTS
    MEDIA_LABEL = "video"

    _url_title: str | None = None

    def competes_for_audio_lock(self) -> bool:
        return self.WANTS_AUDIO_LOCK and self.audio is not None

    def __init__(
        self,
        api: C64Backend,
        audio: SceneAudio | None,
        display_mode: DisplayMode,
        file: str,
        prepend_alignment_marker: bool = False,
        color: ColorCfg | None = None,
        start_s: float = 0.0,
        tempo_scale: float | None = 1.0,
        loop_audio: str = "on",
        setup_progress: bool = True,
        pixel_aspect: str = "auto",
        aspect_mode: str = "crop",
        audio_url: str | None = None,
    ):
        """`file` is a comma-separated `resolve_file_spec` spec (or a single
        literal path — the spec grammar treats one path as a one-entry
        pool). The candidate pool is resolved here once; each `setup()`
        re-resolves so a directory's contents can change between scene
        repeats. Single-entry pools stay deterministic.

        `audio_url` is the stream carrying the sound when `file` is one URL
        carrying only the picture.

        `tempo_scale` None takes the link's bitmap tempo at each setup and
        follows the drain from it; a number is fixed."""
        self.file_spec = file
        self.audio_url = audio_url
        self._rotation = FileRotation()
        # Resolve once so a bad spec raises at construction; picked again at
        # each setup().
        candidates = self._resolve_candidates()
        super().__init__(api, audio, display_mode, self._initial_scene_name(candidates))
        self.pixel_aspect = pixel_aspect
        self.aspect_mode = aspect_mode
        # True when prepare_next() has already chosen this iteration's file, so
        # setup() consumes that pick instead of re-rolling.
        self._prepared = False
        # The deterministic single-entry case, so a caller introspecting before
        # setup() sees a real path; multi-entry pools overwrite it in setup().
        self.filepath = candidates[0]
        self.source: AVFileSource | None = None
        self.wall_start_time = 0.0
        # The scene's audio, set aside for one run whose REU pump install failed
        # (setup) so the transport clocks off the wall instead of a pump that
        # never armed; teardown puts it back for the next run.
        self._audio_set_aside: SceneAudio | None = None
        # True from setup() until the first frame is shown (or
        # AUDIO_HOLD_MAX_S passes): the sink is up but its clock is held, so
        # the sound at clip time 0 starts with its picture.
        self._audio_held = False
        self._audio_hold_lock = threading.Lock()
        self._hold_since = 0.0
        # The resolved URL's yt-dlp attribution (None for a local file). Set
        # post-construction by scene_factory._build_video.
        self.source_info: ResolvedMedia | None = None
        # Where playback begins. AVFileSource seeks + rebases PTS to it; quick
        # playback derives it from a URL's t=/start= timestamp.
        self.start_s = max(0.0, start_s)
        # Bitmap + $D418-DAC tempo compensation (1.0 = off): AVFileSource
        # time-compresses the audio by 1/tempo_scale and scales video PTS by
        # tempo_scale, canceling the bitmap+DAC slowdown.
        self.tempo_from_link = tempo_scale is None
        self._fixed_tempo = 1.0 if tempo_scale is None else tempo_scale
        self.tempo_scale = self._fixed_tempo
        # `tempo_scale` as another display mode would have it. Set
        # post-construction by scene_factory._build_video; None keeps this one's.
        self.tempo_for_mode: Callable[[DisplayMode], float | None] | None = None
        # Retune that compensation to the drain measured while the scene plays
        # (`_follow_drain`), from tempo_scale as the starting point. Off for a
        # configured value, which is what the operator measured.
        self.tempo_follow = False
        # (wall, clock) at the displayed frames in the drain window, and the
        # last drain followed with the file it was followed on. The next run
        # starts from it when it picks that file again: the drain differs from
        # clip to clip, so a clip a spec picked at random would start from
        # another clip's drain.
        self._drain_marks: deque[tuple[float, float]] = deque()
        self._followed_tempo: float | None = None
        self._followed_file: str | None = None
        self._followed_from: float | None = None
        # The window's trust stamp (underruns, delivery_epoch), the monotonic
        # time following was armed at, and the last retune's.
        self._drain_trust: tuple[int, int] | None = None
        self._follow_start = 0.0
        self._last_retune_t = -math.inf
        # Window restarts not yet logged, and when the last one was.
        self._drain_restarts = 0
        self._drain_stalls = 0
        self._drain_restart_log_t = -math.inf
        self._last_rendered_img: np.ndarray | None = None
        # The OSD text baked into the last rendered frame; compared each tick so
        # a post or expiry busts the identity-skip for one render.
        self._last_osd_shown: str | None = None
        # The backend's delivery_epoch at the last render; a move busts the
        # identity-skip, since that frame may never have reached the machine.
        self._last_render_epoch: int | None = None
        self._shown_file_s = 0.0
        # A/V-lag telemetry: per-displayed-frame audio_clock − frame PTS.
        self._av_lag_min = math.inf
        self._av_lag_max = -math.inf
        self._av_lag_sum = 0.0
        self._av_lag_count = 0
        self._av_buf_min = math.inf
        self._av_last_log_t = 0.0
        # None = no online fit (pre-scanned or disabled).
        self._online_fit: ColorFitAccumulator | None = None
        self._online_fit_frames = 0
        self._refits_at_cuts = False
        self._shot: ShotFit | None = None
        # Capture-anchor marker (audio_marker.py). Only honored on the REU
        # pump path.
        self.prepend_alignment_marker = prepend_alignment_marker
        self._setup_progress = setup_progress
        # Drives the display-mode shaping and the per-video color fit /
        # forced-palette remap installed at setup() from a one-shot pre-scan.
        from c64cast.app.config import ColorCfg

        self._color = color if color is not None else ColorCfg()
        self._hw_palette: HardwarePalette | None = None
        self._shot_pusher: ShotPusher | None = None
        # The last hardware-palette pre-scan, so setting the same video up
        # again (a looping clip, a playlist lap) neither decodes it again nor
        # pushes colors the machine is already showing.
        self._hw_prescan: _HardwarePrescan | None = None
        self.duration_s = math.inf
        self._reset_played_time()
        # DJ transport collaborator; reset in setup() so a repeated or looped
        # scene starts fresh.
        self.transport = VideoTransportControls(self, loop_audio=loop_audio)

    def _display_name_for(self, filepath: str) -> str:
        """Prefer the file's own container `title` tag over its bare
        filename, when the file is local and actually carries one — the
        cheap header-only peek in video.probe_container_title (no frame
        decode, so this stays fast enough to run before every "UP NEXT"
        interstitial). Falls back to the filename otherwise, and always for
        a URL — its real title comes from yt-dlp instead, and probing a stream
        here would mean network I/O just to pick a display name."""
        return probe_container_title(filepath) or super()._display_name_for(filepath)

    def use_url_title(self, title: str) -> None:
        """Name the content after the page a one-URL spec was resolved from:
        the stream URL every pick returns says nothing about it."""
        self._url_title = title
        self.name_after_content(title)

    def _content_name_for(self, filepath: str) -> str:
        return self._url_title or super()._content_name_for(filepath)

    def _loop_identity(self) -> str:
        """What saved loops are kept under. A page's stream URL is signed
        afresh each time it is resolved, so it would never find them again."""
        page = self.source_info.webpage_url if self.source_info is not None else None
        return page or self.filepath

    def setup(self) -> None:
        if self._prepared:
            self._prepared = False
        elif not self._pick_filepath():
            super().setup()
            self.is_done = True
            return
        super().setup()
        self._take_tempo()
        # Back onto the audio-master clock, untouched, rather than inheriting a
        # prior run's pause/seek/loop/mute.
        self.transport.reset()
        self._reset_played_time()
        self._audio_held = False
        self.transport.loop_store = make_loop_preset_store(self._loop_identity())
        if not ensure_pyav():
            self.report_setup_failure(
                log,
                "PyAV unavailable; video scene cannot play %s "
                "(install with `uv tool install --force 'c64cast[all]'`)",
                media_log_name(self.filepath),
            )
            self.is_done = True
            return
        is_url = self.filepath.lower().startswith(("http://", "https://"))
        if not is_url and not os.path.exists(self.filepath):
            self.report_setup_failure(
                log,
                "video: file not found: %s — check the path in "
                "your config or the [playlist].videos_dir contents",
                self.filepath,
            )
            self.is_done = True
            return
        # Created after the mode's setup() cleared the screen; the mode's first
        # frame push wipes it.
        bar = make_setup_bar(self.api, self.display_mode) if self._setup_progress else None
        progress = (
            SegmentedProgress(self._setup_segments(), bar.show)
            if bar is not None
            else SegmentedProgress.off()
        )

        sr = int(round(self.audio.effective_rate)) if self.audio else 8000
        # The only resolution the display mode consumes (≤320×200); AVFileSource
        # downscales to it during decode rather than converting the full source
        # frame. See video._plan_decode_size. One aspect per setup, so the
        # demux thread's crop and the render's padding frame the same screen.
        self._aspect = self.fit_aspect()
        decode_target = self.decode_target(self._aspect)
        scanned = progress.reporter("peak-scan")

        def on_scan_progress(fraction: float) -> None:
            progress.complete("open")
            if scanned is not None:
                scanned(fraction)

        try:
            with progress.creeping("open", OPEN_ESTIMATE_S):
                self.source = AVFileSource(
                    self.filepath,
                    target_sample_rate=sr,
                    scan_audio_peak=self.audio is not None,
                    start_s=self.start_s,
                    decode_target=decode_target,
                    tempo_scale=self._starting_tempo(),
                    tempo_follow=self.tempo_follow,
                    tempo_by_rate=self.lost_ticks_lower_the_pitch,
                    tempo_pitch=self._tempo_pitch,
                    audio_url=self.audio_url,
                    on_scan_progress=on_scan_progress,
                )
        except PermissionError as e:
            self.report_setup_failure(
                log,
                "video: permission denied opening %s (%s)",
                media_log_name(self.filepath),
                media_error_text(e),
            )
            self.is_done = True
            return
        except Exception as e:
            self.report_setup_failure(
                log,
                "video: failed to open %s (%s) — file may be corrupt or in an unsupported codec",
                media_log_name(self.filepath),
                media_error_text(e),
            )
            self.is_done = True
            return
        progress.complete("open")
        progress.complete("peak-scan")

        c = self._color
        # force_palette needs a blocking pre-scan: its k-means false-color map
        # must be fixed before the first frame or the mapping shifts
        # mid-playback. auto_fit on its own converges online instead.
        self._online_fit = None
        self._online_fit_frames = 0
        self._refits_at_cuts = False
        self._shot = None
        self._av_lag_min = math.inf
        self._av_lag_max = -math.inf
        self._av_lag_sum = 0.0
        self._av_lag_count = 0
        self._av_buf_min = math.inf
        self._av_last_log_t = 0.0
        self._drain_marks.clear()
        self._drain_trust = None
        self._last_retune_t = -math.inf
        self._drain_restarts = 0
        self._drain_stalls = 0
        self._drain_restart_log_t = -math.inf
        self._hw_palette = _scene_hardware_palette(self.api, c, self.display_mode)
        if self.display_mode is not None:
            if c.force_palette or self._hw_palette is not None:
                from c64cast.app.config import resolved_force_palette

                # One pre-scan pass derives the map or the hardware palette (the
                # config refuses both at once), and the fit too since it is
                # already decoding.
                map_colors, map_indices = (
                    resolved_force_palette(c) if c.force_palette else (None, None)
                )
                prescan_key = (self.filepath, decode_target, c.auto_fit)
                cached = self._hw_prescan
                if (
                    self._hw_palette is not None
                    and cached is not None
                    and cached.key == prescan_key
                ):
                    fit, cmap, sampled = cached.fit, None, cached.frames
                else:
                    frames = FrameSampler() if self._hw_palette is not None else None
                    with progress.creeping("prescan", PRESCAN_ESTIMATE_S):
                        fit, cmap = prescan_source_color(
                            self.filepath,
                            # Full strength: the mode lerps it by
                            # [color].auto_fit_strength at apply time.
                            fit_strength=1.0 if c.auto_fit else None,
                            map_colors=map_colors,
                            map_indices=map_indices,
                            frames=frames,
                            decode_target=decode_target,
                            on_progress=progress.reporter("prescan"),
                        )
                    # The sampled pixels rather than the frames: a run keeps one
                    # of these per video scene.
                    sampled = [frames.pixels()] if frames is not None and frames.frames else []
                    self._hw_prescan = (
                        _HardwarePrescan(prescan_key, fit, sampled) if sampled else None
                    )
                progress.complete("prescan")
                self.display_mode.set_color_fit(fit)
                self.display_mode.set_color_map(cmap)
                if self._hw_palette is not None:
                    with progress.creeping("palette", PALETTE_ESTIMATE_S):
                        _push_source_palette(self, self._hw_palette, sampled)
                    progress.complete("palette")
                    if c.hardware_palette_shots and self._hw_palette.follows_shots:
                        self._start_shot_pushes(self._hw_palette)
                if fit is not None:
                    log.info("video: auto-fit %s", fit)
                if cmap is not None:
                    log.info(
                        "video: forced palette → %d colors %s",
                        len(cmap.indices),
                        list(cmap.indices),
                    )
            elif c.auto_fit:
                # Start neutral and converge during playback; see process_frame
                # and ONLINE_FIT_WARMUP_FRAMES.
                self.display_mode.set_color_fit(None)
                self.display_mode.set_color_map(None)
                # Full strength: the mode lerps it by
                # [color].auto_fit_strength at apply time.
                self._online_fit = ColorFitAccumulator(strength=1.0)
                log.info(
                    "video: auto-fit converging online over first %d frames",
                    ONLINE_FIT_WARMUP_FRAMES,
                )
                if c.auto_fit_shots:
                    self.source.shot_tracker = ShotTracker(ONLINE_FIT_WARMUP_FRAMES)
                    self._refits_at_cuts = True
            else:
                self.display_mode.set_color_fit(None)
                self.display_mode.set_color_map(None)

        has_audio = (self.source.a_stream is not None) and (self.audio is not None)
        tracker = self.source.shot_tracker
        on_held_full = tracker.decode_stalled if isinstance(tracker, PaletteShotTracker) else None
        if has_audio and isinstance(self.audio, UltimateAudioSampler):
            # The demuxer starts FIRST: the sampler's start() blocks collecting
            # a prebuffer, and push_samples accepts data before the ring is
            # gated, so starting the sampler first waits out the whole prebuffer
            # timeout on silence. AudioFileSource.setup keeps the same order.
            # Armed before the demuxer pushes: the sampler is reused by every
            # activation of this scene.
            try:
                self.audio.arm()
            except RuntimeError as e:
                # The last activation's writer outlived its stop (wedged on the
                # link). The playlist does not catch a setup() raise, so this
                # lap plays silent on the wall clock, like a failed pump install.
                log.error("video: %s; playing %s silent", e, media_log_name(self.filepath))
                self._audio_set_aside, self.audio = self.audio, None
                self.source.start(audio_push=None)
            else:
                self.source.start(
                    audio_push=self.audio.push_samples,
                    audio_end=self.audio.end_input,
                    audio_epoch=self.audio.current_flush_epoch,
                )
                with progress.creeping("audio-start", AUDIO_START_ESTIMATE_S):
                    self.audio.start(
                        hold=True,
                        on_held_full=on_held_full,
                        on_prefill=progress.reporter("audio-start"),
                    )
                self._audio_held = True
            progress.complete("audio-start")
        elif has_audio:
            assert isinstance(self.audio, AudioStreamer)
            if self._start_dac_stream(self.audio, on_held_full):
                self._audio_held = True
                self.source.start(
                    audio_push=self.audio.push_samples,
                    audio_end=self.audio.end_input,
                    audio_epoch=self.audio.current_flush_epoch,
                )
            else:
                self._audio_set_aside, self.audio = self.audio, None
                self.source.request_tempo_scale(1.0)
                self.source.start(audio_push=None)
        else:
            # A sink nothing starts reads 0 for good, and the transport would
            # clock off it.
            self._audio_set_aside, self.audio = self.audio, None
            self.source.start(audio_push=None)
        if self._shot_pusher is not None:
            with progress.creeping("first-shot", FIRST_SHOT_ESTIMATE_S):
                self._shot_pusher.wait_loaded(FIRST_SHOT_PALETTE_WAIT_S)
        progress.finish()
        self._start_clocks()
        self._hold_since = time.monotonic()

    def _start_shot_pushes(self, control: HardwarePalette) -> None:
        from c64cast.hw.hardware_palette import ShotPusher

        assert self.source is not None
        if not self._display_follows_shots(control):
            return
        cue = self._palette_cue(control)
        pusher = ShotPusher(control, cue)
        self.source.shot_tracker = PaletteShotTracker(
            self._shaped_for_palette,
            pusher.ready,
            min_stretch_s=self._min_palette_stretch_s(control),
            ready_ahead_s=ready_ahead_s(control.load_time_s),
        )
        pusher.start()
        self._shot_pusher = pusher
        log.info("video: hardware palette follows the shots")

    def _display_follows_shots(self, control: HardwarePalette) -> bool:
        mode = self.display_mode
        assert mode is not None
        if mode.cues_palette_changes or control.goes_from_host:
            return True
        log.info(
            "video: the Kawari follows shots only in kawari160, kawari320 or a "
            "double-buffered bitmap mode; %s keeps one palette for the video",
            mode.name,
        )
        return False

    def _palette_cue(self, control: HardwarePalette) -> Callable[[], None] | None:
        mode = self.display_mode
        assert mode is not None
        if not mode.cues_palette_changes:
            return None
        return partial(mode.cue_palette_change, control.frame_cue)

    def _min_palette_stretch_s(self, control: HardwarePalette) -> float:
        assert self.display_mode is not None
        cued = self.display_mode.cues_palette_changes
        return min_stretch_s(control.ack_delay_s(cued) + control.load_time_s)

    def _shaped_for_palette(self, img: np.ndarray) -> np.ndarray:
        assert self.display_mode is not None
        return self.display_mode.quantizer_input(img, fitted=True)

    def _hold_palette_changes(self) -> None:
        if self._shot_pusher is not None:
            self._shot_pusher.hold()

    def _carry_on_palette_changes(self) -> None:
        control, source, pusher = self._hw_palette, self.source, self._shot_pusher
        if control is None or source is None:
            return
        if pusher is None:
            if self._color.hardware_palette_shots and control.follows_shots:
                self._start_shot_pushes(control)
        elif self._display_follows_shots(control):
            tracker = source.shot_tracker
            assert isinstance(tracker, PaletteShotTracker)
            tracker.min_stretch_s = self._min_palette_stretch_s(control)
            pusher.carry_on(self._palette_cue(control))
        else:
            self._shot_pusher = source.shot_tracker = None
            sampled = self._hw_prescan.frames if self._hw_prescan is not None else []
            _push_source_palette(self, control, sampled)

    def _display_changed(self) -> None:
        source = self.source
        if source is None:
            return
        source.retarget(self.decode_target(self._aspect))
        self._take_mode_tempo()
        self._move_tempo(source)
        self._last_rendered_img = None

    def _take_mode_tempo(self) -> None:
        """Start from the new mode's drain, in this pass and the next laps."""
        self._followed_tempo = None
        if self.tempo_for_mode is not None:
            assert self.display_mode is not None
            configured = self.tempo_for_mode(self.display_mode)
            self.tempo_from_link = configured is None
            self._fixed_tempo = 1.0 if configured is None else configured

    def _move_tempo(self, source: AVFileSource) -> None:
        """Compensate for the new mode's drain instead of the old one's. Not
        for a sampler, which drains at real time, nor on the transport's mute
        path, where the clock is the wall's."""
        tr = self.transport
        if not isinstance(self.audio, AudioStreamer) or (tr.touched and not tr.resync):
            return
        clock_stands = tr.paused or self.held_at is not None
        held_s = 0.0 if self.held_at is None else time.time() - self.held_at
        self._take_tempo()
        source.move_tempo(
            self.tempo_scale,
            by_rate=self.lost_ticks_lower_the_pitch,
            pitch=self._tempo_pitch,
            follow=self.tempo_follow,
            pivot=source.clock_to_content(tr.clock_s()) if clock_stands else None,
        )
        self._drain_marks.clear()
        self._drain_trust = None
        # `unfreeze` moves it on by the whole hold.
        self._follow_start = time.monotonic() - held_s
        self._last_retune_t = -math.inf

    @property
    def _tempo_pitch(self) -> float:
        streams_evenly = self.streams_to_reu and not self.lost_ticks_lower_the_pitch
        return REU_STREAM_PITCH if streams_evenly else 1.0

    def _start_dac_stream(
        self, audio: AudioStreamer, on_held_full: Callable[[], None] | None
    ) -> bool:
        """Start the DAC on sound the demuxer pushes, held. False when the
        scene has to play silent instead."""
        if not self.streams_to_reu:
            audio.start_for_external_source(
                hold=True,
                on_held_full=on_held_full,
                extra_queued_samples=VIDEO_EXTRA_QUEUED_SAMPLES,
            )
            return True
        try:
            audio.start_for_reu_stream(
                chunk_size=pump_chunk_size(self.display_mode),
                skip_irq_vector_hook=reu_pump_skips_irq_hook(self.display_mode),
                on_held_full=on_held_full,
            )
        except PumpInstallError:
            return False
        if self.prepend_alignment_marker:
            marker = synthesize_marker(int(round(audio.effective_rate)), audio.dac_curve)
            audio.push_encoded(marker)
            log.info("video: %d-byte alignment marker ahead of the soundtrack", len(marker))
        return True

    def _start_clocks(self) -> None:
        self.wall_start_time = time.time()
        # `_follow_drain` measures on this clock rather than the wall's, which
        # an NTP step or a sleep moves without the drain moving.
        self._follow_start = time.monotonic()

    def release_audio_hold(self) -> None:
        """Start the sound the scene held back at setup(), now that its first
        frame is up (or the wait ran out, or the transport took over). Safe
        from any thread: a caller that finds a release in flight waits for it,
        so a transport touch reads its anchor off a started sound."""
        with self._audio_hold_lock:
            if not self._audio_held:
                return
            audio = self.audio
            assert audio is not None
            try:
                audio.release_hold()
            finally:
                self._audio_held = False
            self._start_clocks()

    def _close_audio_hold(self) -> None:
        with self._audio_hold_lock:
            self._audio_held = False

    def _take_tempo(self) -> None:
        """Set this pick's bitmap+DAC tempo compensation."""
        if self.streams_to_reu:
            self.tempo_scale = REU_STREAM_DRAIN
            self.tempo_follow = True
        elif self.tempo_from_link and self.dac_pacing is not None:
            self.tempo_scale = self.dac_pacing.bitmap_tempo
            self.tempo_follow = True
        else:
            self.tempo_scale = self._fixed_tempo
            self.tempo_follow = False

    @property
    def streams_to_reu(self) -> bool:
        """Whether the soundtrack goes to the REU pump as it is decoded."""
        return bool(getattr(self.audio, "can_stream_to_reu", False))

    @property
    def lost_ticks_lower_the_pitch(self) -> bool:
        """Whether the sound drains slow because the NMI player misses single
        ticks, so it plays flat by the same fraction."""
        if self.streams_to_reu:
            return _loses_single_ticks(self.display_mode)
        return self.dac_pacing is not None and self.dac_pacing.lowers_pitch

    def _setup_segments(self) -> list[tuple[str, float]]:
        """The SegmentedProgress weights for this scene's blocking setup
        steps: coarse relative costs, decided from config before the
        container opens. The peak scan, the prescan and the sampler's prefill
        report real denominators; the rest creep on an estimate or jump to done via
        complete(), and a segment that never runs (e.g. the file
        turns out to have no audio stream) is absorbed by finish()."""
        segments = [("open", 0.5)]
        if self.audio is not None:
            segments.append(("peak-scan", 6.0 if self.audio_url else 3.0))
        if self.display_mode is not None and (
            self._color.force_palette or self.pushes_hardware_palette
        ):
            segments.append(("prescan", 3.0))
        if self.display_mode is not None and self.pushes_hardware_palette:
            segments.append(("palette", 1.6))
            if self._color.hardware_palette_shots:
                segments.append(("first-shot", 2.0))
        if isinstance(self.audio, UltimateAudioSampler):
            segments.append(("audio-start", 2.5))
        return segments

    # TransportSession getattr-probes these transport_* names on whatever
    # scene is current, so the duck-typed contract lives here even though the
    # state machine is video_transport.VideoTransportControls.
    def transport_pause(self) -> None:
        self.transport.pause()

    def transport_resume(self) -> None:
        self.transport.resume()

    def transport_toggle_pause(self) -> None:
        self.transport.toggle_pause()

    def transport_seek(self, target_s: float) -> None:
        self.transport.seek(target_s)

    def transport_scrub(self, target_s: float) -> None:
        self.transport.seek(target_s, exact=False)

    def transport_settle(self) -> None:
        self.transport.settle()

    def transport_loop_toggle(self) -> None:
        self.transport.loop_toggle()

    def transport_record(self) -> None:
        self.transport.record()

    def transport_stop(self) -> bool:
        return self.transport.stop()

    def transport_loop_slot(self, slot: int, *, save: bool, clear: bool) -> None:
        self.transport.loop_slot(slot, save=save, clear=clear)

    def transport_position(self) -> float:
        return self.transport.position()

    def transport_duration(self) -> float | None:
        return self.transport.duration()

    def transport_is_paused(self) -> bool:
        return self.transport.is_paused()

    def transport_loop_info(self) -> dict[str, float | str | None]:
        return self.transport.loop_info()

    def transport_loop_slots(self) -> list[int]:
        return self.transport.loop_slots()

    def _reset_played_time(self) -> None:
        self._first_frame_shown = False
        self._played_s = 0.0
        self._playing_since: float | None = None

    def _count_played_time(self, now: float) -> float:
        """Real seconds played by `now`: from the first shown frame, less the
        time the transport held it frozen. Seeks and A/B loop laps do not move
        it."""
        if self._playing_since is not None:
            self._played_s += now - self._playing_since
        running = self._first_frame_shown and not self.transport.paused
        self._playing_since = now if running else None
        return self._played_s

    def freeze(self) -> bool:
        # A start still held has no place to stop at, and the decoder filling
        # the queue would release it in the middle of the pause.
        self.release_audio_hold()
        if self.audio:
            self.audio.pause_output()
        return True

    def unfreeze(self, held_s: float) -> None:
        self.transport.shift_wall_clock(held_s)
        self.wall_start_time += held_s
        self._hold_since += held_s
        self._follow_start += held_s
        self._drain_marks.clear()
        if self._playing_since is not None:
            self._playing_since += held_s
        if self.audio:
            self.audio.resume_output()

    def process_frame(self, current_time: float) -> bool:
        # Plays on past duration_s for as long as a busy overlay holds the
        # scene, so its message finishes over a live picture.
        expired = self._count_played_time(current_time) >= self.duration_s
        try:
            playing = self._play_frame(current_time)
        except LinkError:
            # As in BlankScene: the playlist keeps a scene that raises this.
            if not expired:
                raise
            return False
        return playing and not expired

    def _play_frame(self, current_time: float) -> bool:
        # A source at EOF under an active A/B loop is about to wrap to A below,
        # so it does not end the scene — unless its demux thread is gone, when
        # the wrap's seek would never land and the loop would hold its last
        # frame for good.
        if self._audio_held and time.monotonic() - self._hold_since > AUDIO_HOLD_MAX_S:
            self.release_audio_hold()
        if self.source is None or (
            self.source.finished
            and (self.transport.loop_state != "active" or not self.source.accepts_seeks)
        ):
            # Clamps a sampler's position_seconds() to the pushed total; a
            # no-op for the DAC streamer, and idempotent.
            if self.audio is not None:
                mark_eof = getattr(self.audio, "mark_eof", None)
                if callable(mark_eof):
                    mark_eof()
            return False

        tr = self.transport
        clock_s = tr.clock_s()
        if tr.loop_state == "active" and tr.loop_a is not None:
            # loop_b is stored in content seconds; under a tempo scale the clock
            # is in the scaled domain on both paths, so compare against the
            # scaled B.
            at_b = tr.loop_b is not None and clock_s >= tr.content_to_clock(tr.loop_b)
            if at_b or self.source.finished:
                # On the resync path a second wrap before the demuxer takes the
                # seek would flush the first fresh post-A audio; seek A once.
                if not (tr.resync and self.source.seek_pending):
                    tr.seek(tr.loop_a)
                return True
        # Through a resync splice's hold this is the target, ahead of clock_s.
        frame_clock_s = tr.target_clock_s(clock_s)
        if self._audio_held:
            # The held clock waits for this frame, so it never reaches a first
            # PTS above 0, common where the video stream starts a frame late.
            frame_clock_s = max(frame_clock_s, self.source.next_frame_pts or 0.0)
        img = self.source.current_frame(frame_clock_s)
        if img is None:
            return True  # still pre-rolling
        # AVFileSource.current_frame returns the SAME ndarray object between
        # PTS boundaries, and the playlist polls faster (50/60 Hz) than source
        # video runs (24-30 fps). Re-pushing those identical pixels doubles the
        # ~10 ms per-frame mhires/hires REU bus halt to ~60 % of the time, which
        # AM-modulates the SID DAC at the playlist rate — an audible 60 Hz buzz,
        # measured via Cam Link envelope FFT 2026-05-26. An OSD post or expiry
        # busts the skip for one render so the message appears or clears, and
        # so does a delivery_epoch move, so a paused frame a lost write
        # damaged is repainted instead of held until playback resumes.
        osd_now = self.osd.current()
        new_source = img is not self._last_rendered_img
        epoch = self.api.delivery_epoch
        # A playing video leaves a dropped push to its next frame.
        push_again = tr.paused and self.display_mode is not None and self.display_mode.push_again
        if (
            not new_source
            and not push_again
            and osd_now == self._last_osd_shown
            and epoch == self._last_render_epoch
        ):
            return True
        # A/V-lag accounting and the rolling auto_fit accumulator count real
        # frames, so an OSD-only re-render must not advance them.
        if new_source:
            self._last_rendered_img = img
            # A frame chosen through a splice's hold is measured against a
            # clock still reading the pre-splice audio, so it would log the
            # hold's length as lag on every seek and every loop lap.
            if frame_clock_s == clock_s:
                self._record_av_lag(clock_s, current_time)
                self._follow_drain(clock_s, time.monotonic())
        if new_source and self._refits_at_cuts:
            shot = self.source.take_shot()
            if isinstance(shot, ShotFit):
                self._install_shot_fit(shot)
        new_colors: PaletteShot | None = None
        if self._shot_pusher is not None and new_source:
            shot = self.source.take_shot()
            new_colors = shot if isinstance(shot, PaletteShot) else None
        # Before padding and annotation, so the letterbox bars and the debug
        # digits stay out of the contrast/saturation stats.
        if (
            new_source
            and self._online_fit is not None
            and self._online_fit_frames < ONLINE_FIT_WARMUP_FRAMES
            and self.display_mode is not None
        ):
            self._online_fit.add(img)
            self._online_fit_frames += 1
            self._apply_fit()
        if self.show_frame_numbers:
            self._shown_file_s = tr.clock_to_content(frame_clock_s)
        self._draw(img, current_time, new_colors)
        self.release_audio_hold()
        self._first_frame_shown = True
        return True

    def _picture_on_screen(self) -> np.ndarray | None:
        return self.source.shown_picture() if self.source is not None else None

    def _frame_label(self, t: float) -> str:
        assert self.source is not None
        fps = self.source.video_fps or 30.0
        file_s = self._shown_file_s
        return f"{timecode(file_s)} f{int(round(file_s * fps))}"

    def _message_to_show(self) -> str | None:
        return self._last_osd_shown

    def _draw(self, img: np.ndarray, t: float, new_colors: PaletteShot | None = None) -> None:
        assert self.source is not None and self.display_mode is not None
        osd_now, epoch = self.osd.current(), self.api.delivery_epoch
        pusher = self._shot_pusher
        pushes_colors = pusher is not None and pusher.before_render(new_colors)
        img = pad_for_mode(img, self.aspect_mode, self._aspect)
        self._last_osd_shown = osd_now
        self._last_render_epoch = epoch
        try:
            _render_with_overlays(
                self.display_mode,
                self.api,
                img,
                self.overlays,
                t,
                self,
                add_text=self._add_text,
            )
        except LinkError:
            # The identity skip would otherwise count this frame as shown, and
            # a paused one would stay unpainted until playback resumed.
            self._last_render_epoch = None
            raise
        finally:
            if pusher is not None and pushes_colors:
                pusher.after_render()

    def _install_shot_fit(self, shot: ShotFit) -> None:
        self._shot = shot
        self._apply_fit()
        log.debug("video: shot cut, auto-fit %s", self._shown_fit())

    def _shown_fit(self) -> ColorFit | None:
        """The opening's online fit, which keeps warming up across cuts, or
        the current shot's fit held to it and relaxed from it."""
        assert self._online_fit is not None
        opening = self._online_fit.result()
        if self._shot is None:
            return opening
        anchor = opening or IDENTITY_FIT
        held = (self._shot.result() or IDENTITY_FIT).held_to(
            anchor, self._color.auto_fit_shot_max_rise
        )
        fit = anchor.toward(held, self._color.auto_fit_shot_relax)
        return None if fit.is_identity() else fit

    def _apply_fit(self) -> None:
        assert self.display_mode is not None
        self.display_mode.set_color_fit(self._shown_fit())

    def _record_av_lag(self, clock_s: float, current_time: float) -> None:
        """Accumulate the A/V lag (audio clock − displayed-frame PTS) for the
        just-selected frame and emit a live debug line at most every
        AV_LAG_LOG_INTERVAL_S. The teardown summary reports the min/avg/max.

        Lag is artifact-free (software-side, no capture): small + lag ≤ one
        source-frame interval is healthy frame selection; a lag that climbs
        while the decode buffer sits near 0 is the decoder failing to keep
        real time."""
        assert self.source is not None
        lag = clock_s - self.source.last_frame_pts
        depth = self.source.video_buffer_depth
        self._av_lag_min = min(self._av_lag_min, lag)
        self._av_lag_max = max(self._av_lag_max, lag)
        self._av_lag_sum += lag
        self._av_lag_count += 1
        # Past the end of the file the buffer drains to nothing on every run,
        # so a depth there says nothing about whether decode kept up.
        if not self.source.demux_ended:
            self._av_buf_min = min(self._av_buf_min, depth)
        # clock/wall is how fast the master clock advances against real time:
        # ~1.0 is real-time, and below that is the host-DMA servo under-draining
        # the ring under bitmap DMA load. Tempo compensation pre-compresses
        # content, not the drain clock, so the figure is unmoved by it and
        # scripts/diags/mhires_tempo_clock_ab.py calibrates
        # [audio].dac_bitmap_tempo_* against it.
        wall = current_time - self.wall_start_time
        clock_wall = clock_s / wall if wall > 0 else 0.0
        if log.isEnabledFor(logging.DEBUG) and (
            current_time - self._av_last_log_t >= AV_LAG_LOG_INTERVAL_S
        ):
            self._av_last_log_t = current_time
            log.debug(
                "video A/V lag: now=%+.0fms (min=%+.0f avg=%+.0f max=%+.0f) "
                "buf=%d clock/wall=%.4f over %d frames",
                lag * 1000,
                self._av_lag_min * 1000,
                (self._av_lag_sum / self._av_lag_count) * 1000,
                self._av_lag_max * 1000,
                depth,
                clock_wall,
                self._av_lag_count,
            )

    @property
    def pushes_hardware_palette(self) -> bool:
        """Whether setting this scene up pushes colors of its own."""
        return _scene_hardware_palette(self.api, self._color, self.display_mode) is not None

    def teardown(self) -> None:
        src, self.source = self.source, None
        steps: list[tuple[str, Callable[[], object]]] = [
            ("base teardown", super().teardown),
            # Idempotent, so a scene interrupted mid-record never leaves a red
            # border lingering into the next one.
            ("record border restore", partial(self.transport.set_record_border, False)),
        ]
        # Ahead of the audio stop: that zeroes `position_seconds()`, which is
        # what this summary's clock/wall gauge divides, and takes back a sink
        # set aside, whose clock never ran.
        steps.append(("A/V lag summary", self._log_av_lag_summary))
        steps.append(("audio hold close", self._close_audio_hold))
        steps.append(("audio stop", self._stop_audio))
        # Behind the audio stop: the close bounded-joins the demux thread, which
        # parks in the sampler's push_samples until the sampler itself stops.
        if src is not None:
            steps.append(("source close", src.close))
        steps.append(("identity-skip cache reset", self._reset_identity_skip_cache))
        pusher, self._shot_pusher = self._shot_pusher, None
        if pusher is not None:
            steps.append(("shot palette pushes stop", pusher.stop))
        control, self._hw_palette = self._hw_palette, None
        if control is not None:
            steps.append(("hardware palette release", control.release))
        run_teardown_steps(log, type(self).__name__, steps)

    def _stop_audio(self) -> None:
        if self._audio_set_aside is not None:
            self.audio, self._audio_set_aside = self._audio_set_aside, None
        if self.audio:
            self.audio.stop()

    def redraw(self) -> None:
        super().redraw()
        self._last_render_epoch = None

    def _reset_identity_skip_cache(self) -> None:
        # Nothing resets these in setup(), so a stale value would reach lap 2
        # and suppress its first OSD repaint.
        self._last_rendered_img = None
        self._last_osd_shown = None
        self._last_render_epoch = None

    def _starting_tempo(self) -> float:
        """The drain last followed on this file from the same starting figure,
        else the starting figure. A drain followed while the link wrote
        another way is not this run's: it was paced for another DAC rate."""
        if (
            self._followed_tempo is not None
            and self._followed_file == self.filepath
            and self._followed_from == self.tempo_scale
        ):
            return self._followed_tempo
        return self.tempo_scale

    def _follow_drain(self, clock_s: float, now: float) -> None:
        """Retune the bitmap+DAC tempo compensation to the drain measured
        over the last `TEMPO_FOLLOW_WINDOW_S`: clock/wall, the fraction of real
        time the audio clock advances at. The fixed starting figure was
        measured at one commit rate, and the drain moves with it: about 0.89
        of real time at ten committed frames a second, about 0.79 at twenty,
        where the fixed 0.88 played the content about 10% slow. Stops once
        transport is touched: the clock is a transport anchor from then on.

        ``now`` is monotonic. A window the clock may have stopped in for some
        other reason than the drain restarts, and the tempo in force stays
        (see TEMPO_FOLLOW_STALL_S): a sink without underrun telemetry is
        never followed, since none of its windows can be trusted."""
        source = self.source
        if not self.tempo_follow or source is None or self.transport.touched:
            return
        if self.streams_to_reu:
            drain = getattr(self.audio, "measured_drain", None)
            if drain is not None and abs(drain - source.tempo_scale) >= REU_STREAM_DEADBAND:
                self._retune_tempo(source, min(1.0, max(TEMPO_SCALE_MIN, drain)), now)
            return
        marks = self._drain_marks
        stats = getattr(self.audio, "stats", None)
        if now - self._follow_start < TEMPO_FOLLOW_WARMUP_S or not callable(stats):
            marks.clear()
            return
        counts = cast("dict[str, int | float]", stats())
        trust = (
            int(counts["full_underruns"]) + int(counts["partial_underruns"]),
            self.api.delivery_epoch,
        )
        tempo = source.tempo_scale
        if marks:
            w_prev, c_prev = marks[-1]
            gap = now - w_prev
            stalled = gap >= TEMPO_FOLLOW_STALL_S and clock_s - c_prev < 0.5 * tempo * gap
            if stalled or trust != self._drain_trust:
                self._drain_restarts += 1
                self._drain_stalls += stalled
                if now - self._drain_restart_log_t >= TEMPO_FOLLOW_RESTART_LOG_S:
                    log.debug(
                        "video: drain window restarted after %.2fs (%s), tempo held "
                        "at %.3f; %d restart(s) since the last report, %d clock stalled",
                        now - marks[0][0],
                        "clock stalled" if stalled else "underrun or lost write",
                        tempo,
                        self._drain_restarts,
                        self._drain_stalls,
                    )
                    self._drain_restarts = 0
                    self._drain_stalls = 0
                    self._drain_restart_log_t = now
                marks.clear()
        self._drain_trust = trust
        marks.append((now, clock_s))
        while len(marks) > 2 and marks[1][0] <= now - TEMPO_FOLLOW_WINDOW_S:
            marks.popleft()
        (w0, c0), (w1, c1) = marks[0], marks[-1]
        if (
            w1 - w0 < 0.75 * TEMPO_FOLLOW_WINDOW_S
            or now - self._last_retune_t < TEMPO_FOLLOW_RETUNE_S
        ):
            return
        floor = max(TEMPO_SCALE_MIN, self.tempo_scale - TEMPO_FOLLOW_MAX_DROP)
        drain = min(1.0, max(floor, (c1 - c0) / (w1 - w0)))
        if abs(drain - tempo) < TEMPO_FOLLOW_DEADBAND:
            return
        retuned = min(tempo + TEMPO_FOLLOW_MAX_STEP, max(tempo - TEMPO_FOLLOW_MAX_STEP, drain))
        self._retune_tempo(source, retuned, now)

    def _retune_tempo(self, source: AVFileSource, retuned: float, now: float) -> None:
        # Asked again here: a TeensyROM+ whose sliced writes are refused
        # mid-scene goes over to writes that leave the pitch alone.
        by_rate = (
            self.lost_ticks_lower_the_pitch
            if self.streams_to_reu
            else _dac_pacing_for(self.api, self.display_mode).lowers_pitch
        )
        source.request_tempo_scale(retuned, by_rate=by_rate)
        self._followed_tempo = retuned
        self._followed_file = self.filepath
        self._followed_from = self.tempo_scale
        self._last_retune_t = now

    def _log_av_lag_summary(self) -> None:
        if not self._av_lag_count:
            return
        wall = time.time() - self.wall_start_time
        clock_wall = self.transport.clock_s() / wall if wall > 0 else 0.0
        log.info(
            "video A/V lag summary: min=%+.0f avg=%+.0f max=%+.0f ms, "
            "min buffer depth=%s before EOF, clock/wall=%.4f over %d displayed frames",
            self._av_lag_min * 1000,
            (self._av_lag_sum / self._av_lag_count) * 1000,
            self._av_lag_max * 1000,
            int(self._av_buf_min) if math.isfinite(self._av_buf_min) else "n/a",
            clock_wall,
            self._av_lag_count,
        )


# How long the launcher's input sender waits before re-sending the held
# joystick state after that post failed too.
_INJECT_RESYNC_RETRY_S = 0.25
# The shortest time an injected press stays down, about three frames, so a
# program that reads the port once a frame sees a quick pad hit. The firmware's
# own joystick tap is a single 20 ms tick.
_INJECT_MIN_HOLD_S = 0.06
# How long an injected event may wait for the sender before the backlog is
# collapsed to at most three events per input. The hold caps one
# input at about fifteen taps a second, and past that the queue would otherwise
# grow for the rest of the scene, with every other input waiting behind it.
_INJECT_MAX_LAG_S = 0.25
# How long teardown waits for the sender's post in flight, so the release and
# the reset that follow it reach the machine after that post. A sender request
# changes each input at most once, so it is one body: one connect and one read.
_INJECT_SENDER_JOIN_S = 2 * machine_input.POST_TIMEOUT_S + 0.5
# Mouse reports the firmware may still have queued before more motion is sent:
# 40 ms of pointer lag at most, where a fast pad would otherwise build seconds
# of it, and a 1024-report queue it would overflow into a 429.
_MOUSE_MAX_BACKLOG = 2

_MOUSE = "mouse"
# A held input: a joystick port and direction, or `_MOUSE` and a button.
_InputKey = tuple[int | str, str]


def _input_keys(event: machine_input.Event) -> set[_InputKey]:
    port = event["port"] if event["kind"] == "joystick" else _MOUSE
    return {(port, name) for name in event["inputs"]}


def _pressed_keys(events: list[machine_input.Event]) -> set[_InputKey]:
    return set().union(*(_input_keys(e) for e in events if e.get("transition") == "press"))


def _key_event(key: _InputKey, transition: str) -> machine_input.Event:
    port, name = key
    if isinstance(port, int):
        return machine_input.joystick_event(port, transition, [name])
    return machine_input.mouse_button_event(transition, [name])


class _InputSnapshot(NamedTuple):
    """One poll of the launcher's input registers: the CIA joystick bits
    (masked to `CIA1.JOY_MASK`) and the kernal keyboard bytes ($C5/$C6),
    each empty when `input_source` leaves it out."""

    joystick: bytes
    keyboard: bytes

    @property
    def joystick_held(self) -> bool:
        # The CIA port lines are active-low: a pressed switch reads 0.
        return any(port != CIA1.JOY_MASK for port in self.joystick)


class LauncherScene(MediaFileMixin, Scene):
    """Launch a native C64 program and hand the machine over to it.

    Resets the U64, then uploads + runs a `.prg` (DMARUN) or `.crt`
    cartridge (run_crt), chosen by file extension. Once launched the program
    owns the VIC, SID, and CIAs — c64cast stops painting; this scene only
    polls for player input and times out.

    Duration model: `duration_s` is an *idle timeout*. It counts down from
    launch and is reset whenever the player provides input, so an actively-
    played game stays up while an untouched demo runs for the full
    `duration_s` before the playlist advances. `min_duration_s` is a floor
    (the scene can't advance before it elapses, even if idle); the optional
    `max_duration_s` is a hard ceiling (advance regardless of input).

    Input detection leaves out the modifier keys (Commodore / SHIFT / CTRL at
    $028D), which the Playlist hands to the program along with the rest of the
    keyboard while this scene runs (`HANDS_OVER_MACHINE`). The detector polls
    one of:

      * "cia"    — CIA1 $DC00/$DC01 joystick bits (up/down/left/right/fire,
                   active-low). Works regardless of whether the program keeps
                   the kernal IRQ, but reads can race the program's own
                   keyboard-matrix scan (best-effort; see docs/caveats.md).
      * "kernal" — kernal scratch $00C5 (last key) + $00C6 (buffer length).
                   Clean, but only live while the kernal IRQ runs (BASIC
                   games / kernal-friendly demos); blind once a program
                   installs its own IRQ.
      * "auto"   — both signals OR'd together.
      * "none"   — no input polling; pure `duration_s` timer (for demos).

    Audio: the program drives the real SID directly, so this scene carries no
    AudioStreamer (built with audio=None) but still WANTS_AUDIO_LOCK so it
    coordinates the ensemble slot like the SID/MIDI scenes.

    Joystick and mouse input can also be driven *into* the program:
    `inject_joystick`, `inject_mouse_button` and `inject_mouse_motion` are
    what the `[midi_control]` `joystick`, `mouse_button` and `mouse_move`
    mappings call. They need a machine with ``POST /v1/machine:input`` (an
    Ultimate 64 on firmware 3.15+, or 3.16+ for the mouse; a C64 Ultimate on
    1.2.1+ for both); a
    sender thread posts the queued events, so the caller never waits on REST,
    and teardown releases whatever is still held before the reset.
    """

    WANTS_AUDIO_LOCK = True
    HANDS_OVER_MACHINE = True
    MEDIA_EXTS = PROGRAM_EXTS
    MEDIA_LABEL = "launcher"

    def competes_for_audio_lock(self) -> bool:
        # The launched program outputs through the real SID whatever self.audio
        # is, so the scene contends unless `bypass_audio_lock` opts it out —
        # which is what lets several systems each run their own launcher.
        return self.WANTS_AUDIO_LOCK and not self.bypass_audio_lock

    # Bytes to read for each input source (contiguous so one read covers both).
    _CIA_BASE = CIA1.PORT_A  # $DC00, reads $DC00+$DC01
    _KERNAL_BASE = SCREEN.LAST_KEY  # $00C5, reads $00C5+$00C6

    def __init__(
        self,
        api: C64Backend,
        file: str,
        *,
        input_source: str = "cia",
        reset_before_launch: bool = True,
        min_duration_s: float = 0.0,
        max_duration_s: float = math.inf,
        bypass_audio_lock: bool = False,
        poll_interval_s: float = 0.1,
        launch_grace_s: float = 1.5,
    ):
        self.file_spec = file
        self._rotation = FileRotation()
        # Resolve once so a bad spec raises at construction; re-resolved at each
        # setup() so a newly dropped file becomes eligible.
        candidates = self._resolve_candidates()
        super().__init__(api, None, None, self._initial_scene_name(candidates))
        self.input_source = input_source
        self.reset_before_launch = reset_before_launch
        self.bypass_audio_lock = bool(bypass_audio_lock)
        self.min_duration_s = float(min_duration_s)
        self.poll_interval_s = float(poll_interval_s)
        self.launch_grace_s = float(launch_grace_s)
        self.max_duration_s = float(max_duration_s)
        # Nothing is rendered, so a low cap keeps host overhead negligible.
        self.target_fps = 4.0
        self.filepath: str = candidates[0]
        self.start_time = 0.0
        # Written by the poll thread, read by process_frame; hence the lock.
        self._last_input_t = 0.0
        self._input_lock = threading.Lock()
        self._last_snapshot: _InputSnapshot | None = None
        self._poll = PollThread(self._input_loop, name="launcher-input-poll", manual=True)
        # Each event with the monotonic time it was queued.
        self._injected: queue.SimpleQueue[tuple[float, machine_input.Event]] = queue.SimpleQueue()
        self._sender = PollThread(
            self._send_loop,
            name="launcher-input-send",
            manual=True,
            join_timeout=_INJECT_SENDER_JOIN_S,
        )
        self._injected_any = False
        # The sender thread's own state: an event held back for the next
        # request, what its posts have left pressed, and whether a failed post
        # means the machine must be told that again.
        self._carry: tuple[float, machine_input.Event] | None = None
        self._collapsed: deque[tuple[float, machine_input.Event]] = deque()
        self._held: set[_InputKey] = set()
        self._pressed_at: dict[_InputKey, float] = {}
        self._resync = False
        # HID counts not yet sent, written by the caller of inject_mouse_motion.
        self._motion_lock = threading.Lock()
        self._motion_x = 0.0
        self._motion_y = 0.0
        self._mouse_backlog = 0
        self._mouse_backlog_at = 0.0
        self._injection_refused_logged = False
        self._prepared = False

    def setup(self) -> None:
        # A sender that outlived teardown's join is still posting the last
        # pass's input: wait for it before forgetting what it holds.
        self._sender.stop()
        self._discard_injected()
        self._injection_refused_logged = False
        if self._prepared:
            self._prepared = False
        elif not self._pick_filepath():
            super().setup()
            self.is_done = True
            return
        super().setup()
        if not os.path.exists(self.filepath):
            self.report_setup_failure(
                log,
                "launcher: file not found: %s — check the path in your "
                "config or the assets/programs/ contents",
                self.filepath,
            )
            self.is_done = True
            return
        now = time.time()
        self.start_time = now
        with self._input_lock:
            self._last_input_t = now
        self._last_snapshot = None
        # A `.crt` in particular expects a reset to take effect.
        if self.reset_before_launch:
            self.api.reset()
        self.api.launch_program(self.filepath)
        if self.input_source != "none":
            self._poll.start()
        if self.api.profile.supports_rest_input:
            self._sender.start()

    def inject_joystick(self, port: int, direction: str, pressed: bool) -> None:
        """Press or release one joystick `direction` (see
        `machine_input.JOYSTICK_INPUTS`) on `port` of the running program.
        Returns at once; the sender thread posts it. Counts as player input
        for the idle timeout. Dropped, with one WARNING per scene, on a machine
        without the input API or while the program is not running. Raises
        ValueError for a port or direction the firmware would refuse."""
        event = machine_input.joystick_event(port, "press" if pressed else "release", [direction])
        machine_input.validate_event(event)
        if self._accepts_injection("joystick"):
            self._enqueue(event)

    def inject_mouse_button(self, button: str, pressed: bool) -> None:
        """Press or release one mouse `button` (see
        `machine_input.MOUSE_BUTTONS`) of the mouse the firmware drives on
        control port 1. Otherwise as `inject_joystick`."""
        event = machine_input.mouse_button_event("press" if pressed else "release", [button])
        machine_input.validate_event(event)
        if self._accepts_injection("mouse"):
            self._enqueue(event)

    def inject_mouse_motion(self, dx: float, dy: float) -> None:
        """Move the mouse pointer by `dx`, `dy` HID counts, positive y down.
        Fractions add up across calls. The sender sends what has gathered
        with its next request, as few `move` events as the firmware's
        per-report limit allows. Otherwise as `inject_joystick`."""
        if self._accepts_injection("mouse"):
            with self._motion_lock:
                self._motion_x += dx
                self._motion_y += dy

    def _accepts_injection(self, kind: str) -> bool:
        """Whether the sender can take injected `kind` input ("joystick" or
        "mouse") now, counting it as player input when it can. Otherwise
        logs one WARNING per scene."""
        profile = self.api.profile
        if kind == "mouse" and profile.supports_rest_input and not profile.supports_rest_mouse:
            reason = (
                "this machine's input API has no mouse (an Ultimate 64 on firmware 3.16+, "
                "a C64 Ultimate on 1.2.1+)"
            )
        elif not profile.supports_rest_input:
            reason = (
                "this machine has no input API (an Ultimate 64 on firmware 3.15+, "
                "a C64 Ultimate on 1.2.1+)"
            )
        elif not self._sender.is_running():
            reason = "the program is not running"
        else:
            with self._input_lock:
                self._last_input_t = time.time()
            return True
        if not self._injection_refused_logged:
            self._injection_refused_logged = True
            log.warning("launcher: %s input dropped — %s", kind, reason)
        return False

    def _enqueue(self, event: machine_input.Event) -> None:
        self._injected.put((time.monotonic(), event))

    def _send_loop(self, stop: threading.Event) -> None:
        """Post queued injections in the requests `_next_batch` groups them
        into. Stops for good once the machine has refused the input API."""
        while not stop.is_set():
            if not self.api.profile.supports_rest_input:
                return
            if self._resync:
                self._resync = False
                self._post(self._held_state())
                # Stamped even when the post failed: it may have been applied.
                self._mark_pressed(self._held)
                if self._resync:
                    stop.wait(_INJECT_RESYNC_RETRY_S)
                continue
            batch = self._next_batch()
            # The dequeue can outlast a stop; teardown releases what is held.
            if stop.wait(self._hold_remaining(batch)):
                return
            batch += self._take_motion()
            if batch:
                self._injected_any = True
                self._post(batch)
                self._mark_pressed(_pressed_keys(batch))

    def _take_motion(self) -> list[machine_input.Event]:
        """The whole counts of motion gathered so far, as `move` events, or
        none while the firmware still has more than `_MOUSE_MAX_BACKLOG`
        reports queued. The firmware sends one every
        `MOUSE_REPORT_INTERVAL_S`, so the backlog is counted down from its
        last reply rather than asked for."""
        since = time.monotonic() - self._mouse_backlog_at
        if self._mouse_backlog - since / machine_input.MOUSE_REPORT_INTERVAL_S > _MOUSE_MAX_BACKLOG:
            return []
        with self._motion_lock:
            dx, dy = int(self._motion_x), int(self._motion_y)
            self._motion_x -= dx
            self._motion_y -= dy
        return machine_input.mouse_move_events(dx, dy)

    def _mark_pressed(self, keys: set[_InputKey]) -> None:
        """Record that a post just answered pressed `keys`, the moment
        `_hold_remaining` measures their hold from."""
        now = time.monotonic()
        self._pressed_at.update(dict.fromkeys(keys, now))

    def _hold_remaining(self, batch: list[machine_input.Event]) -> float:
        """How long `batch` must wait so that no input it releases comes up
        sooner than `_INJECT_MIN_HOLD_S` after its press was answered."""
        now = time.monotonic()
        wait = 0.0
        for event in batch:
            if event["transition"] == "release":
                for key in _input_keys(event):
                    pressed = self._pressed_at.get(key)
                    if pressed is not None:
                        wait = max(wait, pressed + _INJECT_MIN_HOLD_S - now)
        return wait

    def _next_batch(self) -> list[machine_input.Event]:
        """The next request's events, in order. A request changes each input
        at most once: the firmware applies a body's events back to back, so a
        press and its release in one body never reach the port. The event that
        would repeat an input waits in `_carry` for the next request. An event
        that changes nothing already held or released is dropped, so a cc knob
        swept past its threshold costs no request per value."""
        self._collapse_stale()
        batch: list[machine_input.Event] = []
        touched: set[_InputKey] = set()
        while len(batch) < machine_input.MAX_EVENTS:
            stamped = self._carry
            self._carry = None
            if stamped is None and self._collapsed:
                stamped = self._collapsed.popleft()
            if stamped is None:
                try:
                    stamped = self._injected.get(
                        block=not batch, timeout=machine_input.MOUSE_REPORT_INTERVAL_S
                    )
                except queue.Empty:
                    break
            event = stamped[1]
            inputs = _input_keys(event)
            pressing = event["transition"] == "press"
            if not (inputs - self._held if pressing else inputs & self._held):
                continue
            if inputs & touched:
                self._carry = stamped
                break
            batch.append(event)
            touched |= inputs
            if pressing:
                self._held |= inputs
            else:
                self._held -= inputs
        return batch

    def _collapse_stale(self) -> None:
        """When the oldest waiting event has waited `_INJECT_MAX_LAG_S`, take
        everything queued and leave, in `_collapsed`, at most three events per
        input in their original order: its first release when it is held, then
        its latest press, and the release after it when it ends released. A
        tap survives the collapse and still gets the minimum hold; the changes
        in between are dropped, so an input is pressed only where it was
        pressed in the queue, never alongside an input that was pressed after
        it came up."""
        oldest = self._carry or (self._collapsed[0] if self._collapsed else None)
        if oldest is None:
            try:
                self._carry = oldest = self._injected.get_nowait()
            except queue.Empty:
                return
        if time.monotonic() - oldest[0] < _INJECT_MAX_LAG_S:
            return
        waiting = [self._carry] if self._carry is not None else []
        self._carry = None
        waiting.extend(self._collapsed)
        self._collapsed.clear()
        while True:
            try:
                waiting.append(self._injected.get_nowait())
            except queue.Empty:
                break
        state: dict[_InputKey, bool] = {}
        changes: dict[_InputKey, list[int]] = {}
        for index, (_queued, event) in enumerate(waiting):
            pressing = event["transition"] == "press"
            for key in _input_keys(event):
                if state.get(key, key in self._held) != pressing:
                    state[key] = pressing
                    changes.setdefault(key, []).append(index)
        kept: list[tuple[int, machine_input.Event]] = []
        for key, indices in changes.items():
            first_release = indices[:1] if key in self._held else []
            after = indices[len(first_release) :]
            for index in first_release + (after[-1:] if state[key] else after[-2:]):
                kept.append((index, _key_event(key, waiting[index][1]["transition"])))
        now = time.monotonic()
        self._collapsed.extend((now, event) for _index, event in sorted(kept, key=lambda k: k[0]))

    def _held_state(self) -> list[machine_input.Event]:
        """`release_all`, then a press of everything still held, per port and
        for the mouse."""
        events = [machine_input.RELEASE_ALL]
        for port in machine_input.JOYSTICK_PORTS:
            inputs = [name for name in machine_input.JOYSTICK_INPUTS if (port, name) in self._held]
            if inputs:
                events.append(machine_input.joystick_event(port, "press", inputs))
        buttons = [name for name in machine_input.MOUSE_BUTTONS if (_MOUSE, name) in self._held]
        if buttons:
            events.append(machine_input.mouse_button_event("press", buttons))
        return events

    def _post(self, events: list[machine_input.Event]) -> None:
        """Send `events`; when that fails on a machine that still has the input
        API, mark the held state to be sent again, since what failed may have
        been a release. The reply's mouse buttons lag its own queued reports,
        so only its count of them is kept."""
        state = self.api.send_input(events)
        if state is None and self.api.profile.supports_rest_input:
            self._resync = True
        backlog = machine_input.mouse_pending(state)
        if backlog is not None:
            self._mouse_backlog = backlog
            self._mouse_backlog_at = time.monotonic()

    def _discard_injected(self) -> None:
        """Forget every queued event and the sender's view of the machine,
        without telling the machine."""
        while True:
            try:
                self._injected.get_nowait()
            except queue.Empty:
                break
        self._carry = None
        self._collapsed.clear()
        self._held.clear()
        self._pressed_at.clear()
        self._resync = False
        with self._motion_lock:
            self._motion_x = self._motion_y = 0.0
        self._mouse_backlog = 0

    def _release_injected(self) -> None:
        """Let go of anything injected input still holds. The reset that
        follows would too, but it is a separate step that can fail."""
        self._discard_injected()
        if self._injected_any:
            self._injected_any = False
            self.api.send_input([machine_input.RELEASE_ALL])

    def process_frame(self, current_time: float) -> bool:
        # The playlist takes is_done from this return, so a setup that never
        # launched would otherwise hold a reset machine for the idle timeout.
        if self.is_done:
            return False
        if (current_time - self.start_time) >= self.max_duration_s:
            return False
        if (current_time - self.start_time) < self.min_duration_s:
            return True
        with self._input_lock:
            last_input = self._last_input_t
        # duration_s is an idle timeout here, not a runtime.
        return (current_time - last_input) < self.duration_s

    def teardown(self) -> None:
        # The reset is mandatory for a `.crt` — `run_crt` leaves the cartridge
        # active — so it is a guarded step of its own, out of reach of a
        # RuntimeError from the input poll's join.
        run_teardown_steps(
            log,
            type(self).__name__,
            [
                ("input poll stop", self._poll.stop),
                ("input sender stop", self._sender.stop),
                ("injected input release", self._release_injected),
                ("base teardown", super().teardown),
                ("program reset", self.api.reset),
            ],
        )

    def _read_snapshot(self) -> _InputSnapshot | None:
        """Read the configured input registers. Returns None on a failed
        read (caller ignores it — don't reset the idle clock on a glitch).
        Never reads $028D, so the app's modifier keys are excluded."""
        joystick = keyboard = b""
        if self.input_source in ("cia", "auto"):
            with quiet_transport():
                cia = self.api.read_memory(self._CIA_BASE, 2)
            if cia is None:
                return None
            # The upper bits carry keyboard-scan / serial state that churns
            # independently of player input.
            joystick = bytes(b & CIA1.JOY_MASK for b in cia)
        if self.input_source in ("kernal", "auto"):
            with quiet_transport():
                kern = self.api.read_memory(self._KERNAL_BASE, 2)
            if kern is None:
                return None
            keyboard = kern
        return _InputSnapshot(joystick, keyboard)

    def _input_loop(self, stop: threading.Event) -> None:
        """Manual poll loop, started after a grace window so the program's
        INIT churn doesn't count as input."""
        if stop.wait(self.launch_grace_s):
            return
        self._last_snapshot = self._read_snapshot()
        while not stop.wait(self.poll_interval_s):
            snap = self._read_snapshot()
            if snap is None:
                continue
            previous, self._last_snapshot = self._last_snapshot, snap
            # A program that never drains the keyboard buffer leaves $C6 full
            # for good, so only a change there is a player at the keys.
            keys_changed = previous is not None and snap.keyboard != previous.keyboard
            if snap.joystick_held or keys_changed:
                with self._input_lock:
                    self._last_input_t = time.time()
