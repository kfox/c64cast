"""Scene factory: the declarative ``[[scenes]]`` list -> live Scene objects.

`scenes_from_config` is the entry point: it validates every SceneCfg up
front (`validate_scene_cfg`, which fans out to the per-type `_validate_*`
helpers), then `build_scene` constructs each scene with its display mode,
overlays, effects, and audio source — dispatching to the mirror-image
`_build_<type>` helpers via the `_BUILDERS` table, then running the shared
epilogue. The `resolve_*` helpers coalesce the
tri-state config knobs (dither / color_match / cell_strategy / REU staging /
double-buffer / audio backend) into concrete per-scene values — doctor mode
calls them too, so a config is checked identically with and without hardware.

Split out of config.py: config owns the declarative model (dataclasses,
TOML loading, CLI merging), while this module imports the scene/display
runtime freely — the imports config.py had to defer to function level live
at module top here. Nothing in this module is read by the config-metadata
pipeline (introspect/schema/serializer/wizard read the dataclass metadata
in config.py), so the single source of truth is unmoved.
"""

from __future__ import annotations

import functools
import glob
import ipaddress
import logging
import math
import os
import random
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields, replace
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urlsplit, urlunsplit
from weakref import WeakKeyDictionary

from c64cast._redact import REDACTED, redact_secrets
from c64cast.audio.audio_servo import KAWARI_PICTURE_MODES
from c64cast.audio.audio_source import (
    AudioFileSource,
    AudioSource,
    MicAudioSource,
    NullAudioSource,
    SidFileAudioSource,
)
from c64cast.audio.dac_curves import DAC_CURVE_CHOICES
from c64cast.audio.sampler import (
    KAWARI_SAMPLER_LINK_BUDGET,
    SAMPLER_FORMAT_AUTO,
    SAMPLER_LINK_BUDGET,
    SAMPLER_REF_CLOCK,
    SamplerFormat,
    UltimateAudioSampler,
    resolve_sampler_format,
)
from c64cast.hw.backend import BASE_PROFILES
from c64cast.hw.c64 import nmi_rate_safety
from c64cast.hw.hw_provision import draws_a_bitmap
from c64cast.hw.machine_input import JOYSTICK_INPUTS, MOUSE_BUTTONS, is_joystick_port
from c64cast.scenes import scenes as _scenes
from c64cast.scenes.effects import build_effect
from c64cast.scenes.generators import GenerativeSource, build_generator
from c64cast.scenes.overlays import (
    Overlay,
    build_overlay,
    paints_into_buffers,
    validate_for_scene,
)
from c64cast.scenes.scenes import (
    BlankScene,
    LauncherScene,
    Scene,
    SceneAudio,
    SlideshowScene,
    SourceScene,
    VideoScene,
    WebcamScene,
)
from c64cast.sid.asid_scene import AsidScene
from c64cast.sid.midi_scene import MidiScene
from c64cast.sid.sid_autoconfig import SID_MODEL_CHOICES, resolve_sid_model_cfg
from c64cast.sid.sid_host_emu import parse_sid_header, payload_overlaps_display_ram
from c64cast.sid.songlengths import LengthsDB
from c64cast.sid.voice_scope import BITMAP_W as _SCOPE_BITMAP_W
from c64cast.sid.voice_scope import PERSISTENCE_NAMES, TIME_BASE_NAMES
from c64cast.sid.waveform import WaveformScene
from c64cast.video.dither import DITHER_METHODS
from c64cast.video.flicker import DEFAULT_TOLERANCE, FLICKER_TOLERANCES
from c64cast.video.modes import (
    BitmapDisplayMode,
    BlankDisplayMode,
    DisplayMode,
    DMCMDisplayMode,
    HiresDisplayMode,
    Kawari160DisplayMode,
    Kawari320DisplayMode,
    MCMDisplayMode,
    MultiHiresDisplayMode,
    PETSCIIDisplayMode,
)
from c64cast.video.modes.base import (
    DEFAULT_MOTION_SMOOTHING,
    DMCM_VIDEO_SHARPEN,
    VIDEO_INPUT_SMOOTHING,
    VIDEO_MOTION_SMOOTHING,
    VIDEO_SHARPEN,
)
from c64cast.video.modes.dmcm import DMCM_DITHER
from c64cast.video.modes.kawari_hires import require_kawari_hires
from c64cast.video.palette import (
    CELL_STRATEGIES,
    COLOR_MATCH_MODES,
    HARDWARE_PALETTE_CHOICES,
    resolve_color,
)
from c64cast.video.video import WebcamSource, ensure_pyav
from c64cast.wled.wled_sink import WLEDSource

from . import paths
from .config import (
    _ASPECT_MODE_CHOICES,
    _AUDIO_SOURCE_CHOICES,
    _EFFECT_CHOICES,
    _EFFECT_SCENE_TYPES,
    _GENERATIVE_SOURCE_CHOICES,
    _INPUT_SOURCE_CHOICES,
    _MIDI_ACTION_CHOICES,
    _MIDI_CC_TYPE_CHOICES,
    _MIDI_MMC_COMMAND_CHOICES,
    _MIDI_MOUSE_AXIS_CHOICES,
    _MIDI_MOUSE_DEFAULT_SCALE,
    _MIDI_MOUSE_MAX_SCALE,
    _MIDI_NO_LATCHING_ACTION_CHOICES,
    _MIDI_VOICE_MODE_CHOICES,
    _MIDI_WAVEFORM_CHOICES,
    _MOD_SOURCE_CHOICES,
    FIXED_DISPLAYS,
    LOOPBACK_HOSTS,
    SCENE_TYPES,
    ColorCfg,
    Config,
    ConfigError,
    ControlPlaneCfg,
    MidiControlCfg,
    SceneCfg,
    _is_valid_param_holder,
    scene_and_clip_cfgs,
    scene_color,
)
from .orchestrator import resolve_orchestrator

if TYPE_CHECKING:
    from c64cast.audio.audio import AudioStreamer
    from c64cast.hw.backend import C64Backend

    from .quickcast import ResolvedMedia

log = logging.getLogger(__name__)

# Bitmap modes push a full 8000-byte frame per frame, so staging it in an REU
# bank and swapping $DD00 at vblank removes the single-buffer tearing. dmcm
# redraws a character set in the bitmap's place and tears the same way. Char modes
# are delta-cached small writes where staging is a net regression; mcm cannot stage.
_REU_BITMAP_MODES = frozenset({"hires", "hires_edges", "mhires", "dmcm"})
# Display modes whose REU staging is a host-driven REC transfer
# (modes_irq.push_screen_via_reu) rather than a C64-side IRQ.
_HOST_REC_STAGED_MODES = frozenset({"petscii", "blank"})

# Read ceiling for the load-time SID header check, which runs inside the
# network-reachable validate path (see _check_first_sid_clears_display). A C64
# memory image plus a 118/124-byte PSID header, so 256 KB is ~4x headroom.
MAX_SID_BYTES = 256 * 1024

# A scene name is interpolated into log lines with no args, drawn on the OSD, and
# shipped in the SCENE_CONFIG_JSON snapshot.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

#: Cap on a scene name taken from a media file's own metadata.
MAX_SCENE_NAME_CHARS = 120

# `_DISPLAY_CHOICES` minus "blank" (nothing to paint into), "random" (not a
# mode) and the two that need a Kawari: what `display = "random"` picks from
# and what every "pick a real mode" refusal quotes.
QUANTIZING_DISPLAYS = ("mhires", "hires", "hires_edges", "mcm", "dmcm", "petscii")


@functools.cache
def _warn_host_rec_staging_dropped(display: str) -> None:
    """Once per display per process: the validate and build passes and every
    `display = "random"` re-pick resolve the same scene again."""
    log.warning(
        "[video].use_reu_staged = true is ignored for %s scenes while "
        "[audio].use_reu_pump is on: their screen push and the audio pump "
        "would both drive the REU controller. Using host DMA for the screen "
        "instead.",
        display,
    )


def resolve_use_reu_staged(
    setting: bool | str,
    display: str,
    *,
    reu_available: bool,
    audio_reu_pump_active: bool = False,
) -> bool:
    """Resolve the [video].use_reu_staged tri-state to a concrete bool for one
    scene's display mode.

    "auto" → True only for a bitmap display mode (see _REU_BITMAP_MODES) AND
    only when the hardware probe confirmed the REU is usable (reu_available).
    A buffer-painting (text) overlay does not change the answer: the REU
    dispatchers flip $DD00 inside the same raster window as the host-DMA swap,
    and fine glyphs in the bottom rows render crisply on both.

    Explicit true/false pass straight through. The
    loader guarantees the only legal string is "auto"; any other string is
    treated as auto (False here) rather than silently truthy-True.

    The one exception to explicit true: a char display (_HOST_REC_STAGED_MODES)
    resolves to False, with a warning, while the REU audio pump is on
    (audio_reu_pump_active). Its staging drives the REU controller from the
    host, which the pump drives from the C64, and the two corrupt each other's
    transfers (see modes_irq.REU_VIDEO_SCREEN_BASE)."""
    if audio_reu_pump_active and display in _HOST_REC_STAGED_MODES:
        if setting is True:
            _warn_host_rec_staging_dropped(display)
        return False
    if isinstance(setting, str):
        return reu_available and display in _REU_BITMAP_MODES
    return bool(setting)


def resolve_double_buffer(
    setting: bool | str,
    display: str,
    *,
    use_reu_staged: bool,
    audio_reu_pump_active: bool = False,
) -> bool:
    """Resolve the [video].double_buffer tri-state to a concrete bool for one
    scene's display mode (the host-DMA page-flip path — see modes_irq.py
    HOSTDMA_SWAP_IRQ_HANDLER).

    Only bitmap modes have the two VIC banks to flip. It's mutually exclusive
    with REU staging (both drive $DD00), so a resolved use_reu_staged always
    wins.

    "auto" enables it wherever REU staging resolved off, since the alternative
    is a single buffer that visibly tears. Explicit true/false pass through
    (still scoped to bitmap modes — true on a char mode is a no-op).

    Gated off when the scene runs the REU mic pump (audio_reu_pump_active): the
    host-DMA swap installs a plain $0314 raster IRQ (chains to $EA31) and the
    pump owns $0314 too, with no merged dispatcher for this pair (unlike the REU
    bank-swap path). Two $0314 owners would collide, so we stay single-buffer."""
    if display not in _REU_BITMAP_MODES:
        return False
    if use_reu_staged:
        return False
    if audio_reu_pump_active:
        return False
    if isinstance(setting, str):  # "auto"
        return True
    return bool(setting)


# Display modes whose per-cell color lives in the screen matrix, the only memory
# the field-alternating page flip can re-point ($D018).
_FLICKER_DISPLAY_MODES = ("hires", "mhires")


def resolve_flicker_tolerance(
    setting: str,
    display: str,
    *,
    use_reu_staged: bool,
    has_buffer_overlays: bool = False,
) -> str:
    """Resolve [color].flicker_tolerance for one scene's display mode (the
    page turn every field — see modes_irq._bank_swap_dispatcher), returning
    "off" where blending cannot be honored.

    Opt-in, so there is no "auto" to resolve; this only decides where an
    explicit tolerance can actually be honored. Three gates, all structural:

      * the two bitmap modes only. What alternates is the screen matrix, which
        $D018 re-points every field, so a mode blends exactly the colors it
        keeps there: hires both nibbles of every cell, mhires its c1 and c2.
        mhires' c3 lives in color RAM at $D800 — not VIC-banked, not selected
        by $D018 — and its bg0 is the single $D021 register, so those two stay
        real colors (see modes/mhires.py). The char modes keep all their
        per-cell color in $D800 and so have nothing to alternate. This also
        excludes the fixed-2-color edges styling, which picks no color to
        blend: _build_display_mode reaches it through the separate
        "hires_edges" display name, never through "hires".
      * no buffer-painting text overlay. The second screen page sits at the
        $0C00 offset, which is also where overlays/big_text.py page-flips its
        own strip; the two cannot both own it.
      * REU staging. A host-DMA page flip tears color RAM, which both banks
        share, and waiting for each flip to commit costs it frame rate. The
        validate passes do not know whether there is an REU, so the warning is
        `_warn_if_flicker_is_dropped`'s, at the build."""
    if setting not in FLICKER_TOLERANCES:
        raise ValueError(
            f"[color].flicker_tolerance must be one of {tuple(FLICKER_TOLERANCES)}, got {setting!r}"
        )
    if setting == "off" or display not in _FLICKER_DISPLAY_MODES:
        return "off"
    return setting if use_reu_staged and not has_buffer_overlays else "off"


def resolve_audio_backend(
    setting: str,
    *,
    supports_sampler: bool,
    sampler_available: bool,
    dac_usable: bool = True,
) -> str:
    """Resolve the [audio].backend selector to a concrete ``"sampler"`` or
    ``"dac"`` for video-scene audio (mirrors resolve_use_reu_staged's pattern).

    The sampler is the U64 "Ultimate Audio" FPGA PCM path (sampler.py) — high
    fidelity, entirely off the C64 bus. ``supports_sampler`` is the backend
    capability (True on the Ultimate, False on TeensyROM); ``sampler_available``
    is the startup probe's verdict that the firmware exposes + routes it.

      * ``"auto"`` → ``"sampler"`` iff both are true, else ``"dac"``.
      * ``"sampler"`` → ``"sampler"`` iff both are true; otherwise logs a
        warning and degrades to ``"dac"`` (never silently silent).
      * ``"dac"`` → ``"dac"`` (the lo-fi 4-bit $D418 path).

    ``dac_usable`` False is a scene whose picture the DAC would break
    (`_dac_breaks_the_picture`): every setting resolves to ``"sampler"``, with a
    warning where that overrides ``"dac"``, and without a sampler it raises
    ValueError rather than play the scene silent."""
    if not dac_usable:
        if not (supports_sampler and sampler_available):
            raise ValueError(
                "this Ultimate II+ cannot play the 4-bit DAC beside a bitmap or Kawari "
                "picture (it corrupts the C64), and its Ultimate Audio sampler is not "
                "available. Enable 'Map Ultimate Audio $DF20-DFFF' (F2 -> C64 and "
                "Cartridge Settings) and set Vol Sampler L/R (and Vol Master on "
                "firmware 3.15+) audible (F2 -> Audio Output Settings), or set "
                "display to petscii or mcm, or set audio = false on the scene."
            )
        if setting == "dac":
            log.warning(
                "[audio].backend = 'dac' does not work beside a bitmap or Kawari picture on "
                "an Ultimate II+ (it corrupts the C64) — playing this scene through the "
                "Ultimate Audio sampler instead. Its sound leaves by the Ultimate II+'s "
                "own audio jack, not the C64's audio output."
            )
        return "sampler"
    if setting == "dac":
        return "dac"
    if supports_sampler and sampler_available:
        return "sampler"
    if setting == "sampler":
        log.warning(
            "[audio].backend = 'sampler' but the Ultimate Audio sampler is "
            "unavailable on this system (%s) — falling back to the 4-bit DAC. "
            "Enable 'Map Ultimate Audio $DF20-DFFF' (F2 -> C64 and Cartridge "
            "Settings) and set Vol Sampler L/R (and Vol Master on firmware "
            "3.15+) audible (F2 -> Audio Mixer), or "
            "set [audio].backend = 'dac' to silence this warning.",
            "no sampler support" if not supports_sampler else "feature not enabled",
        )
    return "dac"


def _build_display_mode(
    name: str,
    palette_mode: str = "percell",
    border: int | str = 0,
    background: int | str = 0,
    style: str = "default",
    use_reu_staged: bool = False,
    double_buffer: bool = False,
    audio_reu_pump_active: bool = False,
    color: ColorCfg | None = None,
    text_double_height: bool = False,
    dither_method: str = "none",
    cell_strategy: str = "frequency",
    flicker_tolerance: str = DEFAULT_TOLERANCE,
    motion_smoothing: float = DEFAULT_MOTION_SMOOTHING,
    input_smoothing: float = 0.0,
    sharpen: float = 0.0,
    sharpen_fitted: float = 0.0,
) -> DisplayMode:
    border = resolve_color(border)
    background = resolve_color(background)
    color = color if color is not None else ColorCfg()
    channel_boost = color.channel_boost
    hue_corrections = color.hue_corrections
    hue_corrections_replace = color.hue_corrections_replace_defaults
    force_palette = color.force_palette
    dither_strength = color.dither_strength
    auto_fit_strength = color.auto_fit_strength
    perceptual = resolve_color_match(color.color_match, name)
    if name == "hires_edges":
        return HiresDisplayMode(
            style="edges",
            use_reu_staged=use_reu_staged,
            double_buffer=double_buffer,
            audio_reu_pump_active=audio_reu_pump_active,
        )
    if name == "hires":
        return HiresDisplayMode(
            style="normal",
            use_reu_staged=use_reu_staged,
            double_buffer=double_buffer,
            audio_reu_pump_active=audio_reu_pump_active,
            dither_method=dither_method,
            dither_strength=dither_strength,
            perceptual=perceptual,
            cell_pick=color.hires_cell_pick,
            flicker_tolerance=flicker_tolerance,
            flicker_max_luma_delta=color.flicker_max_luma_delta,
            flicker_score_pairs=color.flicker_score_pairs,
        )
    if name == "petscii":
        return PETSCIIDisplayMode(
            style=style,
            use_reu_staged=use_reu_staged,
            channel_boost=channel_boost,
            hue_corrections=hue_corrections,
            hue_corrections_replace=hue_corrections_replace,
            perceptual=perceptual,
            auto_fit_strength=auto_fit_strength,
            auto_fit_white_level=color.auto_fit_white_level,
        )
    if name == "mcm":
        return MCMDisplayMode(
            palette_mode=palette_mode,
            channel_boost=channel_boost,
            dark_tone_taper=color.dark_tone_taper,
            gray_penalty=color.gray_penalty,
            hue_corrections=hue_corrections,
            hue_corrections_replace=hue_corrections_replace,
            force_palette=force_palette,
            dither_method=dither_method,
            dither_strength=dither_strength,
            perceptual=perceptual,
            auto_fit_strength=auto_fit_strength,
            auto_fit_white_level=color.auto_fit_white_level,
        )
    if name == "mhires":
        return MultiHiresDisplayMode(
            palette_mode=palette_mode,
            use_reu_staged=use_reu_staged,
            double_buffer=double_buffer,
            audio_reu_pump_active=audio_reu_pump_active,
            channel_boost=channel_boost,
            dark_tone_taper=color.dark_tone_taper,
            gray_penalty=color.gray_penalty,
            flat_stickiness=color.flat_stickiness,
            hue_corrections=hue_corrections,
            hue_corrections_replace=hue_corrections_replace,
            force_palette=force_palette,
            text_double_height=text_double_height,
            dither_method=dither_method,
            dither_strength=dither_strength,
            perceptual=perceptual,
            cell_strategy=cell_strategy,
            motion_smoothing=motion_smoothing,
            input_smoothing=input_smoothing,
            sharpen=sharpen,
            sharpen_fitted=sharpen_fitted,
            auto_fit_strength=auto_fit_strength,
            auto_fit_white_level=color.auto_fit_white_level,
            flicker_tolerance=flicker_tolerance,
            flicker_max_luma_delta=color.flicker_max_luma_delta,
            flicker_score_pairs=color.flicker_score_pairs,
        )
    if name == "dmcm":
        return DMCMDisplayMode(
            use_reu_staged=use_reu_staged,
            double_buffer=double_buffer,
            audio_reu_pump_active=audio_reu_pump_active,
            input_smoothing=input_smoothing,
            sharpen=sharpen,
            channel_boost=channel_boost,
            dark_tone_taper=color.dark_tone_taper,
            gray_penalty=color.gray_penalty,
            hue_corrections=hue_corrections,
            hue_corrections_replace=hue_corrections_replace,
            dither_method=dither_method,
            dither_strength=dither_strength,
            perceptual=perceptual,
            auto_fit_strength=auto_fit_strength,
            auto_fit_white_level=color.auto_fit_white_level,
        )
    if name in ("kawari160", "kawari320"):
        kawari_mode = Kawari160DisplayMode if name == "kawari160" else Kawari320DisplayMode
        return kawari_mode(
            channel_boost=channel_boost,
            dark_tone_taper=color.dark_tone_taper,
            gray_penalty=color.gray_penalty,
            hue_corrections=hue_corrections,
            hue_corrections_replace=hue_corrections_replace,
            dither_method=dither_method,
            dither_strength=dither_strength,
            perceptual=perceptual,
            auto_fit_strength=auto_fit_strength,
            auto_fit_white_level=color.auto_fit_white_level,
        )
    if name == "blank":
        return BlankDisplayMode(border=border, background=background, use_reu_staged=use_reu_staged)
    raise ValueError(
        f"unknown display mode {name!r} "
        "(want: hires_edges, hires, petscii, mcm, dmcm, mhires, kawari160, kawari320, "
        "blank)"
    )


_songlengths_cache: dict[str, LengthsDB | None] = {}
_AUTODETECT_SONGLENGTHS_ROOT = "assets/sids"


class _Unset:
    pass


_UNSET: Any = _Unset()
_songlengths_autodetected: str | None | Any = _UNSET


def _autodetect_songlengths_path(root: str = _AUTODETECT_SONGLENGTHS_ROOT) -> str | None:
    """Best-effort discovery of an unpacked HVSC's SongLengths.md5 under
    ``assets/sids`` (see assets/sids/README.md), for when
    ``[playlist].songlengths_file`` is left unset. Checks the two layouts an
    HVSC unpack actually produces before falling back to a full scan for a
    nonstandard placement. Memoized (including the "not found" result) since
    an HVSC tree is tens of thousands of files."""
    global _songlengths_autodetected
    if _songlengths_autodetected is not _UNSET:
        return _songlengths_autodetected
    found: str | None = None
    for candidate in (
        os.path.join(root, "C64Music", "DOCUMENTS", "Songlengths.md5"),
        os.path.join(root, "DOCUMENTS", "Songlengths.md5"),
    ):
        if os.path.isfile(candidate):
            found = candidate
            break
    else:
        if os.path.isdir(root):
            matches = sorted(
                os.path.join(dirpath, name)
                for dirpath, _dirnames, filenames in os.walk(root)
                for name in filenames
                if name.lower() == "songlengths.md5"
            )
            found = matches[0] if matches else None
    _songlengths_autodetected = found
    return found


def reset_songlengths_cache() -> None:
    """Forget every memoized songlengths lookup, including the autodetect
    result and its "not found" answer.

    The memos are process-global and were never invalidated, which is wrong
    for the long-lived host this module serves: `serve.py`'s SessionManager
    starts and stops sessions over the life of one process and
    `session.reload_all` re-runs `scenes_from_config`, so unpacking HVSC or
    fixing `[playlist].songlengths_file` could not take effect without a
    restart — the first miss was cached as `None` forever. Called from the
    config-reload path; a test that reaches `_load_songlengths` should call it
    from `addCleanup` rather than poking the two globals by hand.

    The autodetect memo deliberately ignores its `root` argument (only the
    default-root production caller exists, and re-probing an HVSC tree of tens
    of thousands of files per call is what the memo exists to avoid — see
    `tests/test_config.py::test_result_is_memoized`). This is the invalidation
    hook it was missing, not a change to the key."""
    global _songlengths_autodetected
    _songlengths_cache.clear()
    _songlengths_autodetected = _UNSET


def _load_songlengths(path: str | None) -> LengthsDB | None:
    """Memoized load of the HVSC SongLengths database. If ``path`` is unset
    (None — the field's default), auto-detects an unpacked HVSC under
    ``assets/sids``; an explicit empty string opts out of auto-detection.
    Returns None if no path is configured/detected or the file is
    missing/unreadable."""
    autodetected = False
    if path is None:
        path = _autodetect_songlengths_path()
        if path is None:
            return None
        autodetected = True
    elif not path:
        return None
    else:
        path = paths.expand_user(path)
    if path in _songlengths_cache:
        return _songlengths_cache[path]
    if autodetected:
        log.info("playlist.songlengths_file not set; auto-detected HVSC database at %s", path)
    try:
        db = LengthsDB.load(path)
    except FileNotFoundError:
        log.warning(
            "playlist.songlengths_file %s not found; waveform scenes will use default duration",
            path,
        )
        db = None
    except Exception:
        log.exception("failed to load songlengths %s", path)
        db = None
    _songlengths_cache[path] = db
    return db


def _audio_played_by(scene: Scene) -> SceneAudio | None:
    """The audio object ``scene`` plays through, or None for a silent scene. A
    generative scene with no audio source and a scene the SID plays carry the
    shared streamer but play nothing through it."""
    if isinstance(scene, WaveformScene | MidiScene | AsidScene):
        return None
    if isinstance(scene, SourceScene) and isinstance(scene.audio_source, NullAudioSource):
        return None
    return scene.audio


def _attach_overlays(scene: Scene, overlay_dicts: list[dict[str, Any]]) -> None:
    """Build overlay instances from config dicts and attach to scene.

    Validates that each overlay accepts the scene's display mode (e.g.
    REQUIRES_PETSCII). Raises with a clear error on first failure so
    misconfiguration is caught at load time, not 5 frames into the run."""
    for ov_cfg in overlay_dicts:
        ov = build_overlay(ov_cfg, _audio_played_by(scene))
        validate_for_scene(ov, scene.display_mode)
        scene.overlays.append(ov)


# Truthy stand-in for a scene's audio object so `validate_scene_cfg` can exercise the
# REQUIRES_AUDIO gate; overlay constructors only store the reference.
_AUDIO_SENTINEL: Any = object()


class MediaNotChosen(ValueError):
    """A scene that names no media at all, on a host whose default directory
    for that media is empty or absent.

    Fatal to a run like any other resolve failure — a scene with nothing to
    play cannot play. It carries its own type because it is the one failure
    that means *not yet* rather than *wrong*: it is the exact state a scene is
    in the moment the console adds it, before there is a form to name the file
    on. `config_store` excuses it while a show is being built, and nothing
    else. Anything the user actually typed — a bad glob, a path with a typo —
    stays a plain ValueError and stays fatal everywhere."""


def _resolve_file_spec_or_explain(
    s: SceneCfg,
    default_dir: str,
    exts: tuple[str, ...],
    *,
    label: str,
    drop_hint: str,
    recurse_sid_dir: bool = False,
) -> None:
    """Resolve the scene's `file` spec at validate time, defaulting to
    `default_dir` when unset — and mutating `s.file` to the resolved default
    so `build_scene` downstream (and the doctor/heartbeat) sees it. The scene
    re-resolves at each setup() so a directory's contents can change between
    iterations; resolving here just catches bad globs / empty dirs / typos at
    load time.

    On a resolve failure with the default still in place, raise the friendly
    "no `file =` set / drop one in the dir" guidance; otherwise re-raise
    resolve_file_spec's error verbatim. Shared by the video / waveform /
    slideshow / launcher branches, which differ only in dir, extensions, and
    the file-kind hint."""
    if not s.file:
        s.file = default_dir
        log.info(
            "%s scene: no `file =` set; using the default directory %s",
            label,
            os.path.abspath(paths.expand_user(default_dir)),
        )
    try:
        resolve_file_spec(s.file, exts, label=label, recurse_default_sid_dir=recurse_sid_dir)
    except ValueError as e:
        if s.file == default_dir:
            raise MediaNotChosen(
                f"{label} scene: no `file =` set and the default directory "
                f"{default_dir!r} is missing or empty. Drop {drop_hint} into "
                f'{default_dir}/ or set `file = "path"` on the scene '
                f"(comma-separated paths/dirs/globs accepted)."
            ) from e
        raise


def resolve_scene_display(display: str | None, scene_type: str) -> str:
    """Resolve a SceneCfg `display` value's per-scene-type default.

    Unset (`None`) resolves to `"mhires"` for video and wled scenes (the
    richest bitmap mode, suited to arbitrary film/photo/streamed-pixel content
    — matches quick playback's default, see quickcast._DEFAULT_VIDEO_DISPLAY)
    and `"hires_edges"` everywhere else (tuned for live webcam Canny-edge
    stylization, the historical global default). Any explicit value passes
    through unchanged.

    Slideshow **delegates** to `_resolve_slideshow_display`, which resolves
    both an unset display and the explicit `"hires_edges"` to `"mhires"`
    (stills want per-cell color, not Canny edges). This helper serves
    doctor's uniform per-scene reporting as well as the builders, and doctor
    branches on the answer: it skips the color_match report for
    `"hires_edges"` and the cell_strategy/motion_smoothing reports for
    anything that isn't `"mhires"`. Answering `"hires_edges"` for a
    default-display slideshow therefore dropped the one scene type whose
    "auto" resolutions actually differ (floyd-steinberg + error-min, both
    mhires-per-cell-sensitive) from all three reports, and named a mode the
    build never produces. `"random"` stays as authored — it has no single
    answer, and `_resolve_slideshow_display` would roll a die."""
    if scene_type == "slideshow" and display != "random":
        return _resolve_slideshow_display(display)
    if display is not None:
        return display
    return "mhires" if scene_type in ("video", "wled") else "hires_edges"


@dataclass(frozen=True)
class DisplayWiring:
    """Everything except the display-mode *name* that decides how a scene's
    :class:`DisplayMode` is wired.

    One object so the wiring travels as a unit. `_display_mode_for_scene`
    builds it from a (SceneCfg, Config) pair; `SlideshowScene` stashes it and
    hands it back for the `display = "random"` rebuild. Before this existed
    the slideshow re-derived the whole cluster by hand and had silently
    drifted — it omitted `dither_method` and `cell_strategy` entirely (so a
    random-display slideshow lost the documented static-scene
    floyd-steinberg + error-min on its very first slide) and withheld
    `has_buffer_overlays`/`audio_reu_pump_active` from `resolve_double_buffer`
    while passing both to `resolve_flicker_tolerance` in the same breath.
    `_build_display_mode` has 13 defaulted parameters, so every omission was
    silent. There is one copy of the wiring now, and adding a field to it
    reaches both callers by construction."""

    color: ColorCfg | None = None
    #: The SceneCfg `type`, which is what `[color].dither = "auto"` and
    #: `[color].cell_strategy = "auto"` resolve against (static `slideshow`
    #: resolves differently from a motion scene).
    scene_type: str = "slideshow"
    palette_mode: str = "percell"
    border: int | str = 0
    background: int | str = 0
    style: str = "default"
    text_double_height: bool = False
    #: The raw [video] tri-states, not resolved bools — a random-display
    #: rebuild has to re-decide them against each concrete mode.
    use_reu_staged: bool | str = "auto"
    double_buffer: bool | str = "auto"
    reu_available: bool = False
    audio_reu_pump_active: bool = False
    has_buffer_overlays: bool = False
    force_host_dma: bool = False


def display_wiring_for_scene(
    s: SceneCfg,
    cfg: Config,
    *,
    reu_available: bool = False,
    force_host_dma: bool = False,
) -> DisplayWiring:
    """The :class:`DisplayWiring` for one scene — the (SceneCfg, Config) half
    of `_display_mode_for_scene`, split out so a scene that rebuilds its own
    display mode later can carry the wiring without carrying the config."""
    return DisplayWiring(
        color=scene_color(cfg, s),
        scene_type=s.type,
        palette_mode=s.palette_mode,
        border=s.border,
        background=s.background,
        style=s.style,
        text_double_height=s.text_double_height,
        use_reu_staged=cfg.video.use_reu_staged,
        double_buffer=cfg.video.double_buffer,
        reu_available=reu_available,
        audio_reu_pump_active=cfg.audio.use_reu_pump,
        has_buffer_overlays=any(
            paints_into_buffers(ov.get("type", "")) for ov in s.overlays if isinstance(ov, dict)
        ),
        force_host_dma=force_host_dma,
    )


class FrameDelivery(NamedTuple):
    """How a display mode's frames reach the screen, each setting resolved."""

    use_reu_staged: bool
    double_buffer: bool
    flicker_tolerance: str


def resolve_frame_delivery(display: str, wiring: DisplayWiring) -> FrameDelivery:
    """Resolve `wiring`'s staging, page-flip and flicker settings against the
    concrete mode `display`. Staging and the page flip exclude each other, as
    each needs the $0314 raster IRQ to itself, and flicker rides on staging.

    `wiring.force_host_dma` turns all three off, an explicit `= true` included.
    Used for SID-audio scenes, whose player owns $0314 for PLAY."""
    if wiring.force_host_dma:
        return FrameDelivery(False, False, "off")
    color = wiring.color if wiring.color is not None else ColorCfg()
    use_reu_staged = resolve_use_reu_staged(
        wiring.use_reu_staged,
        display,
        reu_available=wiring.reu_available,
        audio_reu_pump_active=wiring.audio_reu_pump_active,
    )
    double_buffer = resolve_double_buffer(
        wiring.double_buffer,
        display,
        use_reu_staged=use_reu_staged,
        audio_reu_pump_active=wiring.audio_reu_pump_active,
    )
    flicker_tolerance = resolve_flicker_tolerance(
        color.flicker_tolerance,
        display,
        use_reu_staged=use_reu_staged,
        has_buffer_overlays=wiring.has_buffer_overlays,
    )
    return FrameDelivery(use_reu_staged, double_buffer, flicker_tolerance)


def _stages_a_bitmap_scene(s: SceneCfg, cfg: Config) -> bool:
    if s.type not in _EFFECT_SCENE_TYPES:
        return False
    wiring = display_wiring_for_scene(
        s,
        cfg,
        reu_available=True,
        force_host_dma=_plays_a_sid(s),
    )
    return any(
        d in _REU_BITMAP_MODES and resolve_frame_delivery(d, wiring).use_reu_staged
        for d in _displays_a_scene_may_use(s)
    )


def _displays_a_scene_may_use(s: SceneCfg) -> tuple[str, ...]:
    display = resolve_scene_display(s.display, s.type)
    return SLIDESHOW_RANDOM_DISPLAYS if display == "random" else (display,)


def _warn_if_flicker_is_dropped(ctx: _SceneBuildContext) -> None:
    """Say so when a scene asks for flicker blending and only the missing REU
    staging keeps it from getting any."""
    s = ctx.s
    if s.type not in _EFFECT_SCENE_TYPES or _plays_a_sid(s):
        return
    wiring = display_wiring_for_scene(s, ctx.cfg, reu_available=ctx.reu_available)
    for display in _displays_a_scene_may_use(s):
        delivery = resolve_frame_delivery(display, wiring)
        if delivery.use_reu_staged:
            continue
        wanted = resolve_flicker_tolerance(
            ctx.color.flicker_tolerance,
            display,
            use_reu_staged=True,
            has_buffer_overlays=wiring.has_buffer_overlays,
        )
        if wanted != "off":
            log.warning(
                "[%s] [color].flicker_tolerance = %r is ignored: blending needs a "
                "RAM Expansion Unit that is on and big enough to stage frames, and "
                '[video].use_reu_staged at "auto" or true',
                s.name or s.type,
                wanted,
            )
            return


def stages_a_bitmap(cfg: Config) -> bool:
    """Whether a scene, performance clip or interleaved video of `cfg` would
    stage its bitmap in the REU, given one that holds the staging slots."""
    scenes = [s for _, s in scene_and_clip_cfgs(cfg)]
    if cfg.playlist.interleave_videos:
        scenes.append(_interleaved_video_cfg(""))
    return any(_stages_a_bitmap_scene(s, cfg) for s in scenes)


def build_wired_display_mode(display: str, wiring: DisplayWiring) -> DisplayMode:
    """Build the display mode named `display` with `wiring` resolved against
    it — the ONE place the REU-staging / double-buffer / flicker / dither /
    cell-strategy cluster is decided.

    `display` is already concrete: `resolve_scene_display` has run, and a
    slideshow's `"random"` has settled on a pick. Both callers reach here —
    `_display_mode_for_scene` for the build and validate passes, and
    `SlideshowScene._maybe_rebuild_display_mode` for a `display = "random"`
    re-pick at each setup() — so the two cannot drift.

    `wiring.reu_available` resolves the [video].use_reu_staged tri-state (see
    resolve_use_reu_staged). The validate passes leave it False — auto then
    resolves to host-DMA, which is fine because the validation mode is a
    throwaway used only for overlay-compat checks (they don't depend on the
    staging flag). build_scene threads the real probe result.

    REU-staged video push (opt-in via [video].use_reu_staged): PETSCII and
    Blank honor the flag with single-buffer host-triggered REU→main DMAs (no
    IRQ install), except while the REU audio pump is on, which drives the
    same REC registers from the C64 — resolve_use_reu_staged turns it off for
    them then. Hires and
    MultiHires honor it with double-buffer + a C64-side raster IRQ at $0314
    that swaps $DD00 at vblank; when the scene also opts into REU audio, the
    bank-swap install picks a MERGED dispatcher whose non-raster branch JMPs
    the audio pump at $C100 so both IRQ sources (raster vblank + CIA #1
    jiffy) are serviced through one $0314 hook. MCM doesn't yet support
    use_reu_staged (separate future-work)."""
    color = wiring.color if wiring.color is not None else ColorCfg()
    delivery = resolve_frame_delivery(display, wiring)
    sharpen, sharpen_fitted = resolve_sharpen(color.sharpen, wiring.scene_type, display)
    return _build_display_mode(
        display,
        palette_mode=wiring.palette_mode,
        border=wiring.border,
        background=wiring.background,
        style=wiring.style,
        use_reu_staged=delivery.use_reu_staged,
        double_buffer=delivery.double_buffer,
        audio_reu_pump_active=wiring.audio_reu_pump_active,
        color=color,
        text_double_height=wiring.text_double_height,
        dither_method=resolve_dither_method(color.dither, wiring.scene_type, display),
        cell_strategy=resolve_cell_strategy(color.cell_strategy, wiring.scene_type),
        flicker_tolerance=delivery.flicker_tolerance,
        motion_smoothing=resolve_motion_smoothing(color.motion_smoothing, wiring.scene_type),
        input_smoothing=resolve_input_smoothing(color.input_smoothing, wiring.scene_type),
        sharpen=sharpen,
        sharpen_fitted=sharpen_fitted,
    )


def _display_mode_for_scene(
    display: str | None,
    s: SceneCfg,
    cfg: Config,
    *,
    reu_available: bool = False,
    force_host_dma: bool = False,
) -> DisplayMode:
    """The standard video display mode for a scene: resolve the per-type
    `display` default, gather the scene's :class:`DisplayWiring`, and hand
    both to `build_wired_display_mode` (which documents the cluster).

    `display` is passed explicitly because slideshow resolves "random" to a
    concrete mode first; an unset (`None`) `display` is resolved here via
    `resolve_scene_display`."""
    return build_wired_display_mode(
        resolve_scene_display(display, s.type),
        display_wiring_for_scene(
            s,
            cfg,
            reu_available=reu_available,
            force_host_dma=force_host_dma,
        ),
    )


def _reject_non_quantizing_display(s: SceneCfg, label: str, *, frame: str) -> None:
    """Refuse `display = "blank"` and `display = "random"` on a scene type
    that hands a real frame to the display mode.

    Blank paints nothing (its `compose()` ignores the frame argument
    outright), and "random" is slideshow-only — a scene that re-picks its mode
    every setup() must be able to re-validate its overlays against the pick,
    which only SlideshowScene does. Written once here rather than per type:
    it was hand-copied into the generative and wled arms with two different
    wordings and two different mode lists, and the webcam arm — which had no
    validator at all — was simply missing it, so `display = "blank"` on a
    webcam opened the camera, grabbed frames and painted an empty screen with
    no error anywhere."""
    if s.display == "blank":
        raise ValueError(
            f"{label} scene cannot use display = 'blank' (there'd be nothing "
            f"to quantize the {frame} into). Pick "
            f"{'/'.join(QUANTIZING_DISPLAYS)}."
        )
    if s.display == "random":
        raise ValueError(
            f"{label} scene does not support display = 'random' (only "
            f"slideshow does). Pick a concrete mode: "
            f"{'/'.join(QUANTIZING_DISPLAYS)}."
        )


def _validate_webcam(s: SceneCfg, cfg: Config) -> DisplayMode:
    """Live-camera scene. The camera itself is opened in `_build_webcam` (and
    its `source is None` check lives there so doctor mode isn't tripped by
    it), so all there is to check here is that the display mode can actually
    show a camera frame."""
    _reject_non_quantizing_display(s, "webcam", frame="camera frame")
    return _display_mode_for_scene(s.display, s, cfg)


def _validate_blank(s: SceneCfg, cfg: Config) -> DisplayMode:
    # "hires_edges" was SceneCfg's global default before `display` became
    # per-type-resolved, so it is still accepted here; blank ignores the value.
    if s.display not in (None, "blank", "hires_edges"):
        raise ValueError(f"blank scene must use display = 'blank', got {s.display!r}")
    return _build_display_mode(
        "blank",
        border=s.border,
        background=s.background,
        use_reu_staged=resolve_use_reu_staged(
            cfg.video.use_reu_staged,
            "blank",
            reu_available=False,
            audio_reu_pump_active=cfg.audio.use_reu_pump,
        ),
    )


def is_media_url(entry: str) -> bool:
    """True if a `file =` entry names a network media source rather than a
    local path.

    The one predicate. It was written three times with two different
    definitions — `missing_media` and `resolve_file_spec` inlined the bare
    scheme test while `_is_single_url_spec` also required no comma — and
    that extra clause had teeth: a legitimate direct media URL containing a
    comma (the Akamai/Limelight `.../clip_,500,800,.mp4.csmil/master.m3u8`
    shape) was not seen as a URL, so it skipped the offline yt-dlp pre-check
    AND got split on its own commas into fragments that then failed extension
    checks naming paths the user never wrote. Adding or restricting a scheme
    is now one edit."""
    return entry.strip().lower().startswith(("http://", "https://"))


def split_file_spec(spec: str) -> list[str]:
    """The entries of a comma-separated `file =` spec, stripped, with empty
    entries (a trailing comma) dropped.

    The one grammar. It exists as a named function rather than
    `spec.split(",")` because a URL may legitimately contain a literal comma:
    the Akamai/Limelight HLS shape
    `.../mp4:clip_,500,800,.mp4.csmil/master.m3u8` is common, and the stream
    URLs yt-dlp resolves — which this module deliberately writes back into a
    scene's file spec — routinely carry commas in query parameters. Splitting
    on every comma cut such a URL into pieces: the first kept the scheme and
    was admitted truncated (so unplayable), and every later piece was
    reported as a path with the wrong extension, naming something the user
    never typed.

    So after a URL entry a comma only separates when the next fragment
    *announces* a new entry: it begins with whitespace, or is itself a URL. A
    bare `http://h/a.mp4,b.mp4` is therefore one URL — write
    `http://h/a.mp4, b.mp4`, or put the local path first, for two entries.
    Nothing else changes: a spec whose entries are paths, dirs and globs
    splits on every comma exactly as before.

    A whole spec that names an existing file or directory is one entry, the
    same way an existing path wins over glob interpretation in
    :func:`resolve_file_spec`: download tools name a file after its title,
    and titles carry commas."""
    whole = spec.strip()
    if "," in whole and os.path.exists(paths.expand_user(whole)):
        return [whole]
    entries: list[str] = []
    for raw in spec.split(","):
        if (
            entries
            and is_media_url(entries[-1])
            and raw
            and not raw[0].isspace()
            and not is_media_url(raw)
        ):
            entries[-1] = f"{entries[-1]},{raw}"
        else:
            entries.append(raw.strip())
    return [e for e in entries if e]


def _is_single_url_spec(spec: str | None) -> bool:
    """True if a `file =` spec is exactly one http(s) URL. Single URLs are the
    form quick playback and configs resolve via yt-dlp; dir/glob/multi specs
    stay on the local-file path.

    "One URL" is decided by `split_file_spec`, the same grammar
    `resolve_file_spec` uses, so the two cannot disagree — a URL carrying its
    own comma used to be ineligible here *and* fragmented there."""
    if not spec:
        return False
    entries = split_file_spec(spec)
    return len(entries) == 1 and is_media_url(entries[0])


def redact_media_spec(entry: str) -> str:
    """`entry` with any credential removed, for the destinations a media spec
    is quoted into that the operator does not solely read.

    A private asset is legitimately reached with
    `file = "https://user:token@cdn.example/clip.mp4"`, and this module quotes
    the spec into three such places: a resolve failure's `ValueError` (which
    `--log-file` keeps and `config_store._capture_errors` folds into the
    report the web console renders in a browser) and
    `recording_metadata`'s snapshot, which
    `scripts/scene_config_to_description.py` renders as `Source video: <url>`
    in a *published* video description. The repo already refuses a
    `user:pass@` netloc on the connection target for exactly this reason; a
    secret inside a scene `file` value was covered by none of it, because it
    sits in a value rather than in its own field.

    Strips the URL userinfo, then hands the rest to the shared
    :func:`~c64cast._redact.redact_secrets`, whose own docstring names the
    forms it recognizes. A local path is returned unchanged apart from that
    second pass."""
    text = entry
    if is_media_url(entry):
        parts = urlsplit(entry.strip())
        if parts.username or parts.password:
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            text = urlunsplit(parts._replace(netloc=f"{REDACTED}@{host}"))
    return redact_secrets(text)


def _validate_video(s: SceneCfg, cfg: Config) -> DisplayMode:
    _resolve_file_spec_or_explain(
        s, DEFAULT_VIDEO_DIR, VIDEO_EXTS, label="video", drop_hint="a video"
    )
    # Deferred import: quickcast imports this module's *_EXTS at top level, so a
    # top-level import here would be a cycle.
    if s.file is not None:
        from .quickcast import _ytdlp_available, url_needs_ytdlp

        spec = s.file.strip()
        if _is_single_url_spec(spec):
            if url_needs_ytdlp(spec) and not _ytdlp_available():
                raise ValueError(
                    f"video: {redact_media_spec(spec)!r} is a URL that needs yt-dlp "
                    "to resolve, but the `yt` extra isn't installed. Install it "
                    "(`uv tool install --force 'c64cast[all]'`), or use a direct "
                    "media URL / local file."
                )
        else:
            # `_resolve_video_source` resolves a whole-spec URL only, so a page URL mixed into
            # a multi-entry spec would reach PyAV as HTML even with the `yt` extra installed.
            for entry in split_file_spec(spec):
                if is_media_url(entry) and url_needs_ytdlp(entry):
                    raise ValueError(
                        f"video: {redact_media_spec(entry)!r} is a page URL that "
                        "needs yt-dlp, but it is one entry of a multi-entry "
                        "`file =` spec, and only a spec that is just one URL gets "
                        "resolved. Give the URL a scene of its own, or use a "
                        "direct media URL here."
                    )
    if s.start_s is not None and s.start_s < 0:
        raise ValueError(f"video: start_s must be >= 0, got {s.start_s!r}")
    _validate_aspect_mode(s)
    return _display_mode_for_scene(s.display, s, cfg)


def _validate_aspect_mode(s: SceneCfg) -> None:
    if s.aspect_mode not in _ASPECT_MODE_CHOICES:
        raise ValueError(
            f"{s.type}: aspect_mode must be one of {_ASPECT_MODE_CHOICES}, got {s.aspect_mode!r}"
        )


def _validate_scope_knobs(s: SceneCfg, label: str) -> None:
    """Validate the shared VoiceScopeRenderer knobs (time_base / auto_cycles /
    persistence / scroll_columns) used by both waveform and midi scenes. Mirrors
    the constructor checks so doctor mode (no scene instance) catches them too."""
    if s.time_base not in TIME_BASE_NAMES:
        raise ValueError(
            f"{label}: time_base must be one of {tuple(TIME_BASE_NAMES)}, got {s.time_base!r}"
        )
    if s.auto_cycles <= 0:
        raise ValueError(f"{label}: auto_cycles must be > 0, got {s.auto_cycles!r}")
    if s.persistence not in PERSISTENCE_NAMES:
        raise ValueError(
            f"{label}: persistence must be one of {tuple(PERSISTENCE_NAMES)}, got {s.persistence!r}"
        )
    sc = s.scroll_columns
    if isinstance(sc, list):
        if len(sc) != 3 or not all(isinstance(x, int) for x in sc):
            raise ValueError(f"{label}: scroll_columns list must have 3 ints, got {sc!r}")
        if any(x < 0 or x > _SCOPE_BITMAP_W for x in sc):
            raise ValueError(
                f"{label}: scroll_columns entries must be in 0..{_SCOPE_BITMAP_W}, got {sc!r}"
            )
    elif isinstance(sc, int):
        if sc < 0 or sc > _SCOPE_BITMAP_W:
            raise ValueError(f"{label}: scroll_columns must be in 0..{_SCOPE_BITMAP_W}, got {sc!r}")
    else:
        raise ValueError(
            f"{label}: scroll_columns must be an int or list of 3 ints, got {type(sc).__name__}"
        )


def _validate_waveform(s: SceneCfg, cfg: Config) -> DisplayMode:
    _resolve_file_spec_or_explain(
        s,
        DEFAULT_WAVEFORM_DIR,
        SID_EXTS,
        label="waveform",
        drop_hint="a .sid",
        recurse_sid_dir=True,
    )
    _validate_scope_knobs(s, "waveform")
    return _build_display_mode(FIXED_DISPLAYS["waveform"])


def _validate_midi(s: SceneCfg, cfg: Config) -> DisplayMode:
    """Live MIDI-to-SID synth scene: the synth knobs plus the shared
    oscilloscope ones.

    `cfg` is unused — it takes it so every `_validate_<type>` shares one
    signature and `_VALIDATORS` can be a table keyed like `_BUILDERS`."""
    if len(s.midi_adsr) != 4:
        raise ValueError(f"midi scene midi_adsr must have 4 entries, got {s.midi_adsr!r}")
    if s.midi_voice_mode not in _MIDI_VOICE_MODE_CHOICES:
        raise ValueError(
            f"midi scene midi_voice_mode must be one of {_MIDI_VOICE_MODE_CHOICES}, "
            f"got {s.midi_voice_mode!r}"
        )
    if len(s.midi_voice_waveforms) > 3:
        raise ValueError(
            f"midi scene midi_voice_waveforms takes at most 3 entries (one per voice), "
            f"got {len(s.midi_voice_waveforms)}"
        )
    for spec in s.midi_voice_waveforms:
        tokens = [t.strip().lower() for t in str(spec).split("+") if t.strip()]
        if not tokens or any(t not in _MIDI_WAVEFORM_CHOICES for t in tokens):
            raise ValueError(
                f"midi scene midi_voice_waveforms entry {spec!r} must be one or a "
                f"'+'-combo of {_MIDI_WAVEFORM_CHOICES}"
            )
    if s.midi_voice_mode == "multitimbral":
        chans = s.midi_voice_channels[:3]
        if any(not 1 <= c <= 16 for c in chans):
            raise ValueError(
                f"midi scene midi_voice_channels must be MIDI channels 1..16, "
                f"got {s.midi_voice_channels!r}"
            )
        if len(set(chans)) != len(chans):
            raise ValueError(
                f"midi scene midi_voice_channels must be unique, got {s.midi_voice_channels!r}"
            )
    _validate_scope_knobs(s, "midi")
    return _build_display_mode(FIXED_DISPLAYS["midi"])


def _validate_asid(s: SceneCfg, cfg: Config) -> DisplayMode:
    """ASID-over-MIDI client scene. `cfg` is unused — see `_validate_midi`."""
    # AsidScene carries the SID state in the stream, so it has no synth knobs to
    # validate.
    _validate_scope_knobs(s, "asid")
    if not (1 <= s.asid_max_sids <= 8):
        raise ValueError(f"asid: asid_max_sids must be in 1..8, got {s.asid_max_sids!r}")
    if s.asid_buffered_player not in ("auto", "on", "off"):
        raise ValueError(
            f"asid: asid_buffered_player must be auto|on|off, got {s.asid_buffered_player!r}"
        )
    return _build_display_mode(FIXED_DISPLAYS["asid"])


def _validate_slideshow(s: SceneCfg, cfg: Config) -> DisplayMode:
    _resolve_file_spec_or_explain(
        s, DEFAULT_SLIDESHOW_DIR, PICTURE_EXTS, label="slideshow", drop_hint="a .jpg/.png"
    )
    if s.image_duration_s <= 0:
        raise ValueError(f"slideshow: image_duration_s must be > 0, got {s.image_duration_s!r}")
    _validate_aspect_mode(s)
    # The scene re-resolves at every setup(), so single-scene loops get a fresh mode
    # per iteration; this resolution is only for overlay-compat validation.
    display = _resolve_slideshow_display(s.display)
    if display == "blank":
        raise ValueError(
            "slideshow scene cannot use display = 'blank' (no place "
            "to paint the image — pick mhires/hires/hires_edges/mcm/dmcm/"
            "petscii, or use display = 'random')."
        )
    return _display_mode_for_scene(display, s, cfg)


def _validate_generative(s: SceneCfg, cfg: Config) -> DisplayMode:
    if s.source not in _GENERATIVE_SOURCE_CHOICES:
        raise ValueError(
            f"generative scene `source` must be one of {_GENERATIVE_SOURCE_CHOICES}, "
            f"got {s.source!r}"
        )
    _reject_non_quantizing_display(s, "generative", frame="generated frame")
    if s.audio_source not in _AUDIO_SOURCE_CHOICES:
        raise ValueError(
            f"generative scene `audio_source` must be one of {_AUDIO_SOURCE_CHOICES}, "
            f"got {s.audio_source!r}"
        )
    if s.audio_source == "sid":
        if s.audio is not None:
            raise ValueError(
                "generative scene with audio_source = 'sid' must not set `audio` — "
                "the SID plays on the chip regardless of the DAC/mic path. Remove "
                "`audio` (use audio_source = 'mic'/'none' for the live-mic path)."
            )
        # A SID source cannot relocate, so a bitmap display plus a tune that loads over
        # $2000 is a hard conflict; setup() does the authoritative per-pick check.
        # Recursion matters: every real HVSC unpack (assets/sids/C64Music/...) has zero
        # .sid files at the top level.
        _resolve_file_spec_or_explain(
            s,
            DEFAULT_WAVEFORM_DIR,
            SID_EXTS,
            label="generative sid audio",
            drop_hint="a .sid",
            recurse_sid_dir=True,
        )
        display = resolve_scene_display(s.display, s.type)
        _reject_kawari_beside_a_sid_player(s, display)
        mode = _display_mode_for_scene(display, s, cfg, force_host_dma=True)
        _check_first_sid_clears_display(s, mode, display)
        return mode
    if s.audio_source == "file":
        if not s.file:
            raise ValueError(
                'generative scene with audio_source = "file" needs `file = "..."` '
                "(an audio file, or a directory/glob of them)."
            )
        resolve_file_spec(s.file, AUDIO_EXTS, label="generative file audio")
        if not cfg.audio.enabled or s.audio is False:
            log.warning(
                "generative scene: audio_source = 'file' but audio is off "
                "(%s) — the file won't play or drive the visuals. Enable [audio] to "
                "hear the track and make the visuals react.",
                "this scene sets audio = false" if s.audio is False else "[audio].enabled is false",
            )
    if s.audio_source == "mic" and s.reactive and (not cfg.audio.enabled or s.audio is False):
        log.warning(
            "generative scene: audio_source = 'mic' with reactive = true, but the "
            "mic never runs (%s) — the visuals will stay time-driven. Enable "
            "[audio] to make them react to the input.",
            "this scene sets audio = false" if s.audio is False else "[audio].enabled is false",
        )
    if s.audio_source == "listen":
        if not s.reactive:
            log.warning(
                "generative scene: audio_source = 'listen' with reactive = false — "
                "listen captures the input only to drive the visuals, so with "
                "reactive off it opens nothing (silent, time-driven). Use "
                "audio_source = 'none' for a plain silent scene."
            )
        elif not cfg.audio.enabled:
            log.warning(
                "generative scene: audio_source = 'listen' with reactive = true, "
                "but [audio].enabled is false — the capture subsystem is off, so "
                "the visuals will stay time-driven. Enable [audio] (listen still "
                "produces no C64 audio) to make them react to the input."
            )
    return _display_mode_for_scene(s.display, s, cfg)


def _plays_a_sid(s: SceneCfg) -> bool:
    return s.type == "generative" and s.audio_source == "sid"


def _reject_kawari_beside_a_sid_player(s: SceneCfg, display: str) -> None:
    if _plays_a_sid(s) and display in KAWARI_PICTURE_MODES:
        raise ValueError(
            "generative scene with audio_source = 'sid' cannot use display = "
            f"{display!r}: the SID player and the picture's flip both need the "
            "C64's IRQ vector. Use mhires, or another audio_source."
        )


def _check_first_sid_clears_display(s: SceneCfg, mode: DisplayMode, display: str) -> None:
    """Load-time guard: confirm the first resolvable .sid candidate's payload
    clears the (fixed bank-0) display regions. Best-effort fast-fail — a
    multi-entry pool may have other candidates, so this only raises when the
    first one parses and demonstrably conflicts (setup() does the authoritative
    per-pick check with bounded retry). Missing/unparseable files are left for
    setup() to surface."""
    assert s.file is not None  # set by _resolve_file_spec_or_explain above
    candidates = resolve_file_spec(
        s.file, SID_EXTS, label="generative sid audio", recurse_default_sid_dir=True
    )
    if not candidates:
        return
    path = candidates[0]
    try:
        # Bounded: this runs inside the network-reachable validate path (`config_store` ->
        # `session.validate_configs` -> `validate_scene_cfg`) on a config-named path whose
        # extension is the only thing checked, so an unbounded read of a FIFO named
        # `x.sid` blocks the request thread and a multi-gigabyte one exhausts memory.
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_SID_BYTES:
            return
        with open(path, "rb") as f:
            sid_bytes = f.read(MAX_SID_BYTES)
        parse_sid_header(sid_bytes)  # magic / length
    except (OSError, ValueError):
        return  # let setup() report a real load error
    conflict = payload_overlaps_display_ram(sid_bytes, mode.bank0_ram)
    if conflict is not None:
        # Past every region the display reserves, not only the one that
        # conflicted, or following the advice lands the tune in the next.
        clear_above = max(region.end for region in mode.bank0_ram)
        raise ValueError(
            f"generative sid audio: {os.path.basename(path)}'s payload overlaps the "
            f"{display} display's {conflict.label} (${conflict.base:04X}-${conflict.end:04X}); "
            f"a SID source can't relocate the bank-0 display. Use petscii (it "
            f"reserves only $0400) or a SID that loads above ${clear_above:04X} "
            f"(clear of every region {display} reserves)."
        )


def _validate_wled(s: SceneCfg, cfg: Config) -> DisplayMode:
    """WLED pixel-sink scene: a virtual LED matrix streamed to over the LAN.

    Needs a quantizing display (there's a real BGR frame to render), so reject
    blank/random exactly like generative. Bounds the matrix dimensions — a sink
    presents `sink_width`×`sink_height` pixels the sender must match; absurd
    sizes are a config error, not a runtime surprise."""
    _reject_non_quantizing_display(s, "wled", frame="streamed frame")
    for label, value in (("sink_width", s.sink_width), ("sink_height", s.sink_height)):
        if not 1 <= value <= 1024:
            raise ValueError(f"wled scene {label} must be 1..1024, got {value!r}")
    for label, port in (("sink_ddp_port", s.sink_ddp_port), ("sink_wled_port", s.sink_wled_port)):
        if not 1 <= port <= 65535:
            raise ValueError(f"wled scene {label} must be 1..65535, got {port!r}")
    if s.sink_ddp_port == s.sink_wled_port:
        raise ValueError(
            f"wled scene sink_ddp_port and sink_wled_port must differ, both are {s.sink_ddp_port!r}"
        )
    for addr in s.sink_allow:
        try:
            parsed = ipaddress.ip_address(addr)
        except ValueError:
            raise ValueError(
                f"wled scene sink_allow entry {addr!r} is not a valid IP address"
            ) from None
        if parsed.version != 4:
            # The sink binds AF_INET only (wled_sink._bind), so the peer address it compares
            # against is always a dotted quad and an IPv6 entry can never match.
            raise ValueError(
                f"wled scene sink_allow entry {addr!r} is IPv6, but the sink "
                "listens on IPv4 only — an IPv6 entry can never match, so the "
                "allowlist would drop every sender. Use the sender's IPv4 "
                "address."
            )
    return _display_mode_for_scene(s.display, s, cfg)


def _validate_launcher(s: SceneCfg, cfg: Config) -> None:
    """Self-contained launcher validation. The launched program owns the
    whole machine (VIC/SID/CIAs), so a launcher carries no display mode and
    no overlays — this validates and resolves any orchestrator itself, and
    returning `None` is what tells `validate_scene_cfg` to stop there (the
    shared overlay-compat loop assumes a real `mode`, which this scene never
    has). `cfg` is unused — see `_validate_midi`."""
    _resolve_file_spec_or_explain(
        s, DEFAULT_PROGRAM_DIR, PROGRAM_EXTS, label="launcher", drop_hint="a .prg/.crt"
    )
    if s.input_source not in _INPUT_SOURCE_CHOICES:
        raise ValueError(
            f"launcher: input_source must be one of {_INPUT_SOURCE_CHOICES}, got {s.input_source!r}"
        )
    if s.max_duration_s is not None and s.max_duration_s <= 0:
        raise ValueError(f"launcher: max_duration_s must be > 0, got {s.max_duration_s!r}")
    if s.min_duration_s < 0:
        raise ValueError(f"launcher: min_duration_s must be >= 0, got {s.min_duration_s!r}")
    if s.display is not None:
        raise ValueError(
            "launcher scene does not use `display` — the launched "
            "program owns the VIC. Remove the field from the scene."
        )
    if s.overlays:
        raise ValueError(
            "launcher scene cannot carry overlays — the launched program "
            "owns screen + color RAM, so overlays would be overwritten."
        )
    if s.orchestrate:
        resolve_orchestrator(s)


def validate_nmi_sample_rate(cfg: Config) -> None:
    """Guard [audio].sample_rate against the NMI handler's cycle budget.

    Raises ConfigError for a rate the $D418 DAC NMI timer will not arm on the
    target system: one that overruns the handler or lets a nested NMI land
    ahead of its $D418 store, or is too slow for the 16-bit timer. Thin pass-through to
    `c64.nmi_rate_safety` so the rule lives in one place (shared with --doctor).
    No-op when audio is disabled or the rate is unset (the backend's default).

    Runs before hardware opens (see `validate_configs`'s docstring), so
    `[ultimate64].system` may still be the unresolved "auto" — assume NTSC,
    matching that field's own documented fallback and `hw_provision.
    resolve_system`'s convention, rather than falling through to PAL the way
    `c64.py`'s helpers used to for any non-"NTSC" string. `session.
    _open_backend` runs it again once the system has resolved, which is what
    catches a rate only PAL refuses."""
    if not cfg.audio.enabled or cfg.audio.sample_rate is None:
        return
    system = "NTSC" if cfg.ultimate64.system.upper() == "AUTO" else cfg.ultimate64.system
    level, message = nmi_rate_safety(system, cfg.audio.sample_rate)
    if level == "error":
        raise ConfigError(f"[audio].sample_rate: {message}")


#: Accepted [audio].sampler_clock_hz: ±20 % around the 6.25 MHz design clock,
#: so any plausible firmware change passes while a unit
#: slip (6160, 61600000) or a zero, which leaves the sampler a 0 Hz rate to
#: divide by, is refused at load.
SAMPLER_CLOCK_HZ_RANGE = (5_000_000, 7_500_000)

#: The default through v0.8.1, and written out in its example config: a stand-in
#: for the ticks sampler.py's `sample_overhead_ticks` now counts, right near
#: 44.1 kHz only.
OLD_DEFAULT_SAMPLER_CLOCK_HZ = 6_160_000


def sampler_clock_hz(cfg: Config) -> int:
    """The reference clock to play the sampler by: [audio].sampler_clock_hz,
    or today's default for the old one, which would have the voice outrun its
    stop position and fall silent."""
    clock = cfg.audio.sampler_clock_hz
    return SAMPLER_REF_CLOCK if clock == OLD_DEFAULT_SAMPLER_CLOCK_HZ else clock


def validate_sampler_cfg(cfg: Config) -> None:
    """Guard the Ultimate Audio sampler settings ([audio].sampler_bits /
    sampler_sample_rate / sampler_clock_hz). Raises ConfigError on an unusable value. No-op when
    audio is disabled; the rate is only *used* when [audio].backend resolves to
    the sampler, but validating unconditionally keeps a typo from lurking until
    the backend is selected. The ring is length-independent (streaming), so
    there is no per-clip overflow check — see sampler.py."""
    if not cfg.audio.enabled:
        return
    bits = cfg.audio.sampler_bits
    if bits != SAMPLER_FORMAT_AUTO and bits not in (8, 16):
        raise ConfigError(f'[audio].sampler_bits must be 8, 16 or "auto", got {bits!r}')
    rate = cfg.audio.sampler_sample_rate
    if rate != SAMPLER_FORMAT_AUTO and not (isinstance(rate, int) and 1000 <= rate <= 48000):
        raise ConfigError(
            f'[audio].sampler_sample_rate must be 1000..48000 Hz or "auto", got {rate!r}'
        )
    lo, hi = SAMPLER_CLOCK_HZ_RANGE
    if not lo <= cfg.audio.sampler_clock_hz <= hi:
        raise ConfigError(
            f"[audio].sampler_clock_hz must be {lo}..{hi} Hz, got "
            f"{cfg.audio.sampler_clock_hz} (the default is {SAMPLER_REF_CLOCK})"
        )


def validate_dac_curve_cfg(cfg: Config) -> None:
    """Guard [audio].dac_curve: reject an unknown curve name and the
    dac_curve + digi_boost combination (both commandeer the 3 SID voices for
    different DAC schemes). No-op when audio is disabled."""
    if not cfg.audio.enabled:
        return
    if cfg.audio.dac_curve not in DAC_CURVE_CHOICES:
        raise ConfigError(
            f"[audio].dac_curve must be one of {', '.join(DAC_CURVE_CHOICES)}, "
            f"got {cfg.audio.dac_curve!r}"
        )
    # Both park the 3 SID voices as DC sources for different DAC schemes. "auto" is
    # not a conflict: it yields to digi_boost by resolving to linear (see
    # dac_curve_resolve.resolve_dac_curve_for_backend).
    if cfg.audio.dac_curve in ("mahoney_ultisid", "calibrated") and cfg.audio.digi_boost:
        raise ConfigError(
            "[audio].dac_curve and [audio].digi_boost are mutually exclusive "
            "(both park the SID voices as DC sources for different DAC schemes). "
            "Set digi_boost = false to use the Mahoney curve."
        )


def validate_sid_model_cfg(cfg: Config) -> None:
    """Guard [ultimate64].sid_model: reject an unknown value."""
    if cfg.ultimate64.sid_model not in SID_MODEL_CHOICES:
        raise ConfigError(
            f"[ultimate64].sid_model must be one of {', '.join(SID_MODEL_CHOICES)}, "
            f"got {cfg.ultimate64.sid_model!r}"
        )


def validate_dac_bitmap_tempo_cfg(cfg: Config) -> None:
    """Guard the bitmap+DAC tempo-compensation fractions ([audio].
    dac_bitmap_tempo_hires / _mhires): each must be 0.5..1.0. The lower bound is
    atempo's single-stage floor — content is time-compressed by 1/value, and
    atempo only spans 0.5..2.0 per stage, so value < 0.5 → factor > 2.0 can't be
    realized in one filter. 1.0 = compensation off. No-op when audio is
    disabled."""
    if not cfg.audio.enabled:
        return
    for name, value in (
        ("dac_bitmap_tempo_hires", cfg.audio.dac_bitmap_tempo_hires),
        ("dac_bitmap_tempo_mhires", cfg.audio.dac_bitmap_tempo_mhires),
    ):
        if value is not None and not 0.5 <= value <= 1.0:
            raise ConfigError(
                f"[audio].{name} must be 0.5..1.0 (observed playback-speed "
                f"fraction; 1.0 = off), got {value}"
            )


DITHER_CHOICES: tuple[str, ...] = ("auto", *DITHER_METHODS)

# Scene types whose source is static once composed, so the per-pixel
# floyd-steinberg/atkinson loop is a one-time cost. Everything else is motion.
_STATIC_DITHER_SCENE_TYPES = frozenset({"slideshow"})


def resolve_dither_method(dither_setting: str, scene_type: str, display: str = "") -> str:
    """Resolve [color].dither's `"auto"` to a concrete dither.DITHER_METHODS
    value for a given scene type; an explicit non-auto value passes through
    unchanged (a user may force floyd-steinberg/atkinson, or the older
    'ordered' Bayer method, on a motion scene and accept the caveats — see
    docs/caveats.md).

    `"auto"` picks the best method that's actually USEFUL for the scene, not
    merely a safe default: static scenes (slideshow) get floyd-steinberg,
    the highest-quality method, since it's composed once and cost is a
    non-issue; everything else (video/webcam/generative — anything that
    recomposes every frame) gets blue_noise, the best method that stays
    realtime (vectorized) and temporally stable (its fixed tiling means the
    same pixel position always dithers the same way, so it doesn't add
    frame-to-frame shimmer the way independently-diffused frames would) —
    strictly better than 'ordered' (Bayer) at the same cost, since it drops
    Bayer's visible cross-hatch/grid structure without giving up either
    property (see dither.py's module docstring).

    dmcm always gets 'ordered', the one method whose pattern its 256
    characters can hold (see dmcm.py)."""
    if display == "dmcm" and dither_setting != "none":
        return DMCM_DITHER
    if dither_setting != "auto":
        return dither_setting
    return "floyd-steinberg" if scene_type in _STATIC_DITHER_SCENE_TYPES else "blue_noise"


def effective_colors(cfg: Config) -> list[tuple[str, ColorCfg]]:
    """Every distinct effective [color] section `cfg` resolves to: the global
    section, plus one per scene or performance clip whose ``color`` overrides
    it — each labeled for use in a ConfigError/report message. A clip whose
    scene spec does not build is left to build time, which reports it.

    The four ``validate_*_cfg`` guards below (and doctor's per-aspect probes)
    loop this instead of reading ``cfg.color`` directly, so a bad value inside
    a scene override surfaces the same as a bad global value, naming the scene
    it came from. `scene_color` raises a plain `ValueError` for a bad
    `force_palette_colors` override (it's also called at load time, outside
    any ConfigError-only handler); re-raised here as `ConfigError` so the
    session/doctor callers that only catch `ConfigError` around these guards
    don't see an unhandled exception."""
    out: list[tuple[str, ColorCfg]] = [("[color]", cfg.color)]
    for owner, s in scene_and_clip_cfgs(cfg):
        if s.color:
            label = f"{owner}.color"
            try:
                out.append((label, scene_color(cfg, s)))
            except ValueError as e:
                raise ConfigError(f"{label}: {e}") from e
    return out


def dither_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Range-check one resolved [color] section's dither/dither_strength;
    returns the ConfigError message, or None if `color` is fine.

    Split out of `validate_dither_cfg` so doctor's per-scene report can check
    one scene at a time (via `effective_colors`) without a bad override in
    scene N hiding the resolution report for every other scene — see
    `validate_dither_cfg` for the fail-fast form of the same check."""
    if color.dither not in DITHER_CHOICES:
        return f"{label}.dither must be one of {', '.join(DITHER_CHOICES)}, got {color.dither!r}"
    if not 0.0 <= color.dither_strength <= 2.0:
        return f"{label}.dither_strength must be 0..2.0, got {color.dither_strength}"
    return None


def validate_dither_cfg(cfg: Config) -> None:
    """Guard dither/dither_strength on [color] and every scene override:
    reject an unknown method name or an out-of-range strength."""
    for label, color in effective_colors(cfg):
        err = dither_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def resolve_motion_smoothing(setting: str | float, scene_type: str) -> float:
    """Resolve [color].motion_smoothing's `"auto"` for a scene type; an explicit
    number passes through unchanged."""
    if setting != "auto":
        return float(setting)
    return VIDEO_MOTION_SMOOTHING if scene_type == "video" else DEFAULT_MOTION_SMOOTHING


def resolve_input_smoothing(setting: str | float, scene_type: str) -> float:
    """Resolve [color].input_smoothing's `"auto"` for a scene type; an explicit
    number passes through unchanged."""
    if setting != "auto":
        return float(setting)
    return VIDEO_INPUT_SMOOTHING if scene_type == "video" else 0.0


def resolve_sharpen(setting: str | float, scene_type: str, display: str) -> tuple[float, float]:
    """Resolve [color].sharpen for a scene type and display into its strength
    on the stock palette and on a palette fitted to the source; an explicit
    number is both."""
    if setting != "auto":
        return float(setting), float(setting)
    if scene_type != "video":
        return 0.0, 0.0
    if display == "dmcm":
        return DMCM_VIDEO_SHARPEN, DMCM_VIDEO_SHARPEN
    return VIDEO_SHARPEN, 0.0


def _auto_or_unit_error(label: str, name: str, value: str | float) -> str | None:
    if value == "auto":
        return None
    if isinstance(value, str) or not 0.0 <= value <= 1.0:
        return f'{label}.{name} must be "auto" or 0..1.0, got {value!r}'
    return None


def motion_smoothing_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's motion_smoothing ("auto" or 0..1);
    returns the ConfigError message, or None if `color` is fine. See
    `dither_cfg_error` for why this is split from `validate_motion_smoothing_cfg`."""
    return _auto_or_unit_error(label, "motion_smoothing", color.motion_smoothing)


def input_smoothing_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's input_smoothing ("auto" or 0..1)."""
    return _auto_or_unit_error(label, "input_smoothing", color.input_smoothing)


def validate_input_smoothing_cfg(cfg: Config) -> None:
    """Guard input_smoothing on [color] and every scene override."""
    for label, color in effective_colors(cfg):
        err = input_smoothing_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def sharpen_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's sharpen ("auto" or 0..1)."""
    return _auto_or_unit_error(label, "sharpen", color.sharpen)


def validate_sharpen_cfg(cfg: Config) -> None:
    """Guard sharpen on [color] and every scene override."""
    for label, color in effective_colors(cfg):
        err = sharpen_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def validate_motion_smoothing_cfg(cfg: Config) -> None:
    """Guard motion_smoothing on [color] and every scene override: reject
    anything but "auto" or a number in 0..1."""
    for label, color in effective_colors(cfg):
        err = motion_smoothing_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def auto_fit_shot_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Range-check one resolved [color] section's auto_fit_shot_max_rise
    (>= 1.0: below it a cut could only weaken the fit, and 0 divides by zero
    in `ColorFit.held_to`) and auto_fit_shot_relax (0..1: outside it the
    blend extrapolates past one of the two fits), auto_fit_white_level
    (128..255: 0 divides by zero in `ColorFit.with_white_level`, and below 128
    the fit would halve contrast rather than leave headroom) and gray_penalty
    (>= 0: a negative one pulls pixels onto the grays it exists to hold back);
    returns the ConfigError message, or None."""
    if not color.auto_fit_shot_max_rise >= 1.0:
        return f"{label}.auto_fit_shot_max_rise must be >= 1.0, got {color.auto_fit_shot_max_rise}"
    if not 0.0 <= color.auto_fit_shot_relax <= 1.0:
        return f"{label}.auto_fit_shot_relax must be in 0..1, got {color.auto_fit_shot_relax}"
    if color.auto_fit_white_level is not None and not 128.0 <= color.auto_fit_white_level <= 255.0:
        return f"{label}.auto_fit_white_level must be in 128..255, got {color.auto_fit_white_level}"
    if not color.gray_penalty >= 0.0:
        return f"{label}.gray_penalty must be >= 0, got {color.gray_penalty}"
    return None


def validate_auto_fit_shot_cfg(cfg: Config) -> None:
    """Guard the auto_fit_shot_cfg_error fields on [color] and every scene and clip override."""
    for label, color in effective_colors(cfg):
        err = auto_fit_shot_cfg_error(label, color)
        if err:
            raise ConfigError(err)


COLOR_MATCH_CHOICES: tuple[str, ...] = ("auto", *COLOR_MATCH_MODES)

# Display modes whose "auto" color_match resolves to perceptual (CIE-Lab): the
# modes that make a genuine nearest-of-16 decision. The others pick no colors, so
# the setting is a no-op and auto resolves to rgb.
_COLOR_MATCH_AUTO_PERCEPTUAL: frozenset[str] = frozenset(
    {"mcm", "dmcm", "mhires", "hires", "petscii", "kawari160", "kawari320"}
)


def resolve_color_match(color_match_setting: str, display_mode_name: str) -> bool:
    """Resolve [color].color_match to a perceptual bool for a display mode.

    An explicit 'perceptual'/'rgb' passes through; 'auto' picks perceptual for
    the quantizing modes (see _COLOR_MATCH_AUTO_PERCEPTUAL) and rgb otherwise."""
    if color_match_setting == "perceptual":
        return True
    if color_match_setting == "rgb":
        return False
    return display_mode_name in _COLOR_MATCH_AUTO_PERCEPTUAL


def color_match_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's color_match choice; returns the
    ConfigError message, or None if `color` is fine. See `dither_cfg_error`
    for why this is split from `validate_color_match_cfg`."""
    if color.color_match not in COLOR_MATCH_CHOICES:
        return (
            f"{label}.color_match must be one of {', '.join(COLOR_MATCH_CHOICES)}, "
            f"got {color.color_match!r}"
        )
    return None


def validate_color_match_cfg(cfg: Config) -> None:
    """Guard color_match on [color] and every scene override: reject an
    unknown value."""
    for label, color in effective_colors(cfg):
        err = color_match_cfg_error(label, color)
        if err:
            raise ConfigError(err)


CELL_STRATEGY_CHOICES: tuple[str, ...] = ("auto", *CELL_STRATEGIES)

# Scene types whose composed frame is static, so the costlier error-min cell
# strategy is a one-time cost. Everything else recomposes every frame, where
# frequency's temporal stability avoids per-frame slot churn. Mirrors
# _STATIC_DITHER_SCENE_TYPES.
_STATIC_CELL_STRATEGY_SCENE_TYPES = frozenset({"slideshow"})


def resolve_cell_strategy(cell_strategy_setting: str, scene_type: str) -> str:
    """Resolve [color].cell_strategy's `"auto"` to a concrete CELL_STRATEGIES
    value for a scene type; an explicit value passes through unchanged.

    `"auto"` picks error-min for static scenes (slideshow — composed once, so the
    C(K,3)-per-cell search cost is paid once for the best reconstruction) and
    frequency for motion scenes (video/webcam/generative), whose per-frame
    recompose makes frequency's temporal stability the right default."""
    if cell_strategy_setting != "auto":
        return cell_strategy_setting
    return "error-min" if scene_type in _STATIC_CELL_STRATEGY_SCENE_TYPES else "frequency"


def cell_strategy_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's cell_strategy choice; returns the
    ConfigError message, or None if `color` is fine. See `dither_cfg_error`
    for why this is split from `validate_cell_strategy_cfg`."""
    if color.cell_strategy not in CELL_STRATEGY_CHOICES:
        return (
            f"{label}.cell_strategy must be one of {', '.join(CELL_STRATEGY_CHOICES)}, "
            f"got {color.cell_strategy!r}"
        )
    return None


def validate_cell_strategy_cfg(cfg: Config) -> None:
    """Guard cell_strategy on [color] and every scene override: reject an
    unknown value."""
    for label, color in effective_colors(cfg):
        err = cell_strategy_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def flicker_tolerance_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's flicker_tolerance choice and its
    luma cap; returns the ConfigError message, or None if `color` is fine. See
    `dither_cfg_error` for why this is split from `validate_flicker_cfg`."""
    if color.flicker_tolerance not in FLICKER_TOLERANCES:
        return (
            f"{label}.flicker_tolerance must be one of {tuple(FLICKER_TOLERANCES)}, "
            f"got {color.flicker_tolerance!r}"
        )
    if math.isnan(color.flicker_max_luma_delta):
        return f"{label}.flicker_max_luma_delta must be a number, got nan"
    return None


def validate_flicker_cfg(cfg: Config) -> None:
    """Guard flicker_tolerance on [color] and every scene override: reject an
    unknown value.

    It was the one [color] field outside this family. A typo raised a plain
    `ValueError` out of `resolve_flicker_tolerance`, deep inside the display
    build — a different exit code (3 rather than 5) from the same class of
    config typo, with a message naming only `[color]` and never the scene the
    override came from. Worse, that raise is only reachable from a
    frame-bearing scene: the waveform/midi/asid/blank validators build their
    display mode with `color=None`, so a bad global flicker_tolerance in a
    SID-only or blank-only playlist was never checked at all — including by
    `--doctor --skip-probe`, which is documented as the offline collect-all
    config check. `resolve_flicker_tolerance`'s own raise stays as the
    belt-and-braces backstop."""
    for label, color in effective_colors(cfg):
        err = flicker_tolerance_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def hardware_palette_cfg_error(label: str, color: ColorCfg) -> str | None:
    """Check one resolved [color] section's hardware_palette; returns the
    ConfigError message, or None if `color` is fine.

    The two refusals are the two stages that already decide a scene's colors
    against the machine's fixed 16: force_palette maps the source onto them,
    and flicker_tolerance's fusion pairs are a table of which of them blend
    without visible flicker. Neither means anything once the 16 move."""
    if color.hardware_palette not in HARDWARE_PALETTE_CHOICES:
        return (
            f"{label}.hardware_palette must be one of "
            f"{', '.join(HARDWARE_PALETTE_CHOICES)}, got {color.hardware_palette!r}"
        )
    if color.hardware_palette != "source":
        return None
    if color.force_palette:
        return (
            f"{label}.hardware_palette = {color.hardware_palette!r} cannot be "
            "combined with force_palette: both re-choose the scene's colors"
        )
    if color.flicker_tolerance != "off":
        return (
            f"{label}.hardware_palette = {color.hardware_palette!r} cannot be "
            "combined with flicker_tolerance: its blend pairs are measured "
            "against the machine's fixed palette"
        )
    return None


def validate_hardware_palette_cfg(cfg: Config) -> None:
    """Guard hardware_palette on [color] and every scene override."""
    for label, color in effective_colors(cfg):
        err = hardware_palette_cfg_error(label, color)
        if err:
            raise ConfigError(err)


def validate_control_cfg(control_cfg: ControlPlaneCfg) -> None:
    """Guard [control]: refuse an unauthenticated plane on a network address.

    Takes the already-resolved ControlPlaneCfg (`loaded.master_control` — the
    section is process-wide like [midi_control], not per-system-cascaded), so
    what is checked is what `session.start_services` will actually bind.
    No-op when disabled, and on loopback, where the port is reachable only by
    someone who already has a shell on this machine.

    [web] needs no equivalent: that surface generates a token rather than
    offering an open mode at all."""
    if not control_cfg.enabled or control_cfg.token or control_cfg.allow_unauthenticated:
        return
    if control_cfg.host in LOOPBACK_HOSTS:
        return
    raise ConfigError(
        f"[control].host is {control_cfg.host!r} with no token — anything that can "
        "reach the port could drive the run (pause, skip, launch clips, reload "
        "configs). Set C64CAST_CONTROL_TOKEN in the environment, or [control].token "
        "in the config; on a network you trust, set "
        "[control].allow_unauthenticated = true to keep it open."
    )


def validate_midi_control_cfg(midi_cfg: MidiControlCfg) -> None:
    """Guard [midi_control]: jump_transition choice, broadcast_channel
    range, and every cc_map entry's shape. Takes the already-resolved
    MidiControlCfg (loaded.master_midi_control in ensemble mode, else
    cfgs[0].midi_control — see cli.py) rather than a whole Config, since
    [midi_control] is process-wide like [control], not per-system-cascaded.
    No-op when disabled."""
    if not midi_cfg.enabled:
        return
    if midi_cfg.jump_transition not in ("cut", "interstitial"):
        raise ConfigError(
            "[midi_control].jump_transition must be 'cut' or 'interstitial', "
            f"got {midi_cfg.jump_transition!r}"
        )
    if midi_cfg.osd not in ("bottom", "top", "off"):
        raise ConfigError(
            f"[midi_control].osd must be 'bottom', 'top', or 'off', got {midi_cfg.osd!r}"
        )
    if midi_cfg.loop_audio not in ("on", "mute"):
        raise ConfigError(
            f"[midi_control].loop_audio must be 'on' or 'mute', got {midi_cfg.loop_audio!r}"
        )
    if not 1 <= midi_cfg.broadcast_channel <= 16:
        raise ConfigError(
            f"[midi_control].broadcast_channel must be 1..16, got {midi_cfg.broadcast_channel}"
        )
    if not isinstance(midi_cfg.controller_profile, str) or not midi_cfg.controller_profile:
        raise ConfigError(
            "[midi_control].controller_profile must be a non-empty string "
            f"('auto', 'off', or a profile name), got {midi_cfg.controller_profile!r}"
        )
    for i, entry in enumerate(midi_cfg.cc_map):
        if not isinstance(entry, dict):
            raise ConfigError(f"[midi_control].cc_map[{i}] must be a table, got {entry!r}")
        kind = entry.get("type")
        if kind not in _MIDI_CC_TYPE_CHOICES:
            raise ConfigError(
                f"[midi_control].cc_map[{i}].type must be one of "
                f"{', '.join(_MIDI_CC_TYPE_CHOICES)}, got {kind!r}"
            )
        number = entry.get("number")
        if not isinstance(number, int) or not 0 <= number <= 127:
            raise ConfigError(f"[midi_control].cc_map[{i}].number must be 0..127, got {number!r}")
        if kind == "mmc" and number not in _MIDI_MMC_COMMAND_CHOICES:
            raise ConfigError(
                f"[midi_control].cc_map[{i}] type 'mmc' number must be one of "
                f"{sorted(_MIDI_MMC_COMMAND_CHOICES)} (an MMC command byte), got {number!r}"
            )
        action = entry.get("action")
        if action not in _MIDI_ACTION_CHOICES:
            raise ConfigError(
                f"[midi_control].cc_map[{i}].action must be one of "
                f"{', '.join(_MIDI_ACTION_CHOICES)}, got {action!r}"
            )
        scene = entry.get("scene")
        if action == "jump" and (
            not isinstance(scene, int) or isinstance(scene, bool) or scene < 0
        ):
            raise ConfigError(
                f"[midi_control].cc_map[{i}] action 'jump' needs an int 'scene' >= 0, got {scene!r}"
            )
        if action == "param":
            target = entry.get("target")
            if (
                not isinstance(target, str)
                or "." not in target
                or not _is_valid_param_holder(target.split(".", 1)[0])
            ):
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'param' needs a string 'target' "
                    "of the form 'effect.<name>', 'source.<name>', 'scene.<name>', "
                    "'mode.<name>', or a layer-addressed 'fx<N>.<name>' / "
                    f"'effect[<N>].<name>', got {target!r}"
                )
        if action == "transport.jog":
            mode = entry.get("mode")
            if mode is not None and mode not in ("abs", "rel"):
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'transport.jog' mode must be "
                    f"'abs' or 'rel', got {mode!r}"
                )
        if action in ("loop_slot", "clip_launch", "look_save", "look_recall"):
            slot = entry.get("slot")
            if not isinstance(slot, int) or isinstance(slot, bool) or slot < 1:
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action {action!r} needs an int 'slot' "
                    f">= 1, got {slot!r}"
                )
        if action == "fx_toggle":
            slot = entry.get("slot")
            if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'fx_toggle' needs an int 'slot' "
                    f">= 0 (0-based effect layer index), got {slot!r}"
                )
        if action == "joystick":
            if kind not in ("note", "cc"):
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'joystick' needs type 'note' or "
                    f"'cc', which can release what they press, got {kind!r}"
                )
            port = entry.get("port")
            if port is not None and not is_joystick_port(port):
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'joystick' port must be 1 or 2, "
                    f"got {port!r}"
                )
            if entry.get("input") not in JOYSTICK_INPUTS:
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'joystick' needs an 'input', one of "
                    f"{', '.join(JOYSTICK_INPUTS)}, got {entry.get('input')!r}"
                )
        if action == "mouse_button":
            if kind not in ("note", "cc"):
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'mouse_button' needs type 'note' or "
                    f"'cc', which can release what they press, got {kind!r}"
                )
            if entry.get("input") not in MOUSE_BUTTONS:
                raise ConfigError(
                    f"[midi_control].cc_map[{i}] action 'mouse_button' needs an 'input', one "
                    f"of {', '.join(MOUSE_BUTTONS)}, got {entry.get('input')!r}"
                )
        if action == "mouse_move":
            _validate_mouse_move_entry(i, kind, entry)
        _validate_latching(i, kind, action, entry.get("latching", False))
    _reject_joystick_port_1_with_mouse(midi_cfg.cc_map)


def _validate_mouse_move_entry(i: int, kind: object, entry: dict[str, Any]) -> None:
    if kind != "cc":
        raise ConfigError(
            f"[midi_control].cc_map[{i}] action 'mouse_move' needs type 'cc', got {kind!r}"
        )
    if entry.get("axis") not in _MIDI_MOUSE_AXIS_CHOICES:
        raise ConfigError(
            f"[midi_control].cc_map[{i}] action 'mouse_move' needs an 'axis', 'x' or 'y', "
            f"got {entry.get('axis')!r}"
        )
    scale = entry.get("scale", _MIDI_MOUSE_DEFAULT_SCALE)
    if (
        not isinstance(scale, (int, float))
        or isinstance(scale, bool)
        or not 0 < scale <= _MIDI_MOUSE_MAX_SCALE
    ):
        raise ConfigError(
            f"[midi_control].cc_map[{i}] action 'mouse_move' scale must be a number in "
            f"(0, {_MIDI_MOUSE_MAX_SCALE:g}], got {scale!r}"
        )
    if not isinstance(entry.get("invert", False), bool):
        raise ConfigError(
            f"[midi_control].cc_map[{i}] action 'mouse_move' invert must be true or false, "
            f"got {entry.get('invert')!r}"
        )


def _validate_latching(i: int, kind: object, action: str, latching: object) -> None:
    if not isinstance(latching, bool):
        raise ConfigError(
            f"[midi_control].cc_map[{i}].latching must be true or false, got {latching!r}"
        )
    if not latching:
        return
    if kind != "cc":
        raise ConfigError(
            f"[midi_control].cc_map[{i}] latching = true needs type 'cc', got {kind!r}"
        )
    if action in _MIDI_NO_LATCHING_ACTION_CHOICES:
        raise ConfigError(
            f"[midi_control].cc_map[{i}] action {action!r} does not take latching = true: it "
            "follows the cc's value, or lasts until a release that latching would discard. "
            "Leave latching out"
        )


def _reject_joystick_port_1_with_mouse(cc_map: list[dict[str, Any]]) -> None:
    actions = {entry.get("action") for entry in cc_map}
    joystick_on_port_1 = any(
        entry.get("action") == "joystick" and entry.get("port") == 1 for entry in cc_map
    )
    if joystick_on_port_1 and actions & {"mouse_button", "mouse_move"}:
        raise ConfigError(
            "[midi_control].cc_map maps both a 'joystick' on port 1 and the mouse, which "
            "the firmware drives on port 1 too; move the joystick to port 2"
        )


def has_sid_scene(cfg: Config) -> bool:
    """True if a scene or performance clip plays a SID file: a waveform scene,
    or a generative scene whose audio_source is one."""
    return any(
        s.type == "waveform" or (s.type == "generative" and s.audio_source == "sid")
        for _, s in scene_and_clip_cfgs(cfg)
    )


# Broadcast targets WLED's Audio Sync multicast group; listen binds the Mode-1
# JSON API on all interfaces (the mDNS SRV record carries the real port).
WLED_BROADCAST_DEFAULT_HOST = "239.0.0.1"
WLED_BROADCAST_DEFAULT_PORT = 11988
WLED_LISTEN_DEFAULT_HOST = "0.0.0.0"
WLED_LISTEN_DEFAULT_PORT = 8080

_WLED_DISABLED_TOKENS = frozenset({"", "disabled"})
_WLED_ENABLED_TOKEN = "enabled"


def parse_wled_endpoint(
    value: str | None, default_host: str, default_port: int, *, field_name: str
) -> tuple[bool, str, int]:
    """Decode a combined `[wled]` on/off+endpoint value into (enabled, host, port).

    Grammar (see WledCfg): None / "disabled" → off; "enabled" → on with the
    passed defaults; otherwise "[host][:port]" → on, where a bare "HOST" (no
    colon) sets only the host and a leading ":PORT" sets only the port. Missing
    parts fall back to the defaults. Raises ConfigError on a non-integer or
    out-of-range port. Pure — safe to call from resolvers and doctor."""
    if value is None:
        return (False, default_host, default_port)
    token = value.strip()
    low = token.lower()
    if low in _WLED_DISABLED_TOKENS:
        return (False, default_host, default_port)
    if low == _WLED_ENABLED_TOKEN:
        return (True, default_host, default_port)
    host, sep, port_str = token.rpartition(":")
    if not sep:
        return (True, token, default_port)
    host = host or default_host
    if not port_str:
        return (True, host, default_port)
    try:
        port = int(port_str)
    except ValueError as e:
        raise ConfigError(f"{field_name}: bad port {port_str!r} in {value!r}") from e
    if not 1 <= port <= 65535:
        raise ConfigError(f"{field_name}: port must be 1..65535, got {port}")
    return (True, host, port)


def resolve_wled_broadcast(cfg: Config) -> tuple[bool, str, int]:
    """(enabled, host, port) for the Mode 3 audio-sync broadcast target."""
    return parse_wled_endpoint(
        cfg.wled.broadcast,
        WLED_BROADCAST_DEFAULT_HOST,
        WLED_BROADCAST_DEFAULT_PORT,
        field_name="[wled].broadcast",
    )


def resolve_wled_listen(cfg: Config) -> tuple[bool, str, int]:
    """(enabled, host, port) for the Mode 1 virtual-WLED-device JSON API bind."""
    return parse_wled_endpoint(
        cfg.wled.listen,
        WLED_LISTEN_DEFAULT_HOST,
        WLED_LISTEN_DEFAULT_PORT,
        field_name="[wled].listen",
    )


def validate_wled_cfg(cfg: Config) -> None:
    """Guard [wled] (both directions). Refuse an unauthenticated Mode 1 bind on
    a network address, parse each endpoint (raising on a bad host:port), bound
    the broadcast rate, and warn — don't fail — when broadcast is enabled with
    no SID-driven scene to source features from (nothing would go out). Mode 1
    (listen) needs no SID scene. No-op when both are off."""
    broadcast_on, _, _ = resolve_wled_broadcast(cfg)
    listen_on, listen_host, listen_port = resolve_wled_listen(cfg)
    if listen_on and listen_host not in LOOPBACK_HOSTS and not cfg.wled.allow_unauthenticated:
        # Mode 1 is a strictly larger capability than the control plane's four verbs —
        # `on=false` pauses, `seg[].fx` jumps scenes, `sx`/`ix` sweep live params,
        # `pal`/`col` force the palette, preset saves write the data dir — and it carries
        # no token while being advertised over mDNS.
        raise ConfigError(
            f"[wled].listen binds the virtual WLED device's JSON/WebSocket API to "
            f"{listen_host}:{listen_port} with no authentication, and wled_device "
            "advertises it over mDNS — any host that can reach it could pause the "
            "run, jump scenes, sweep live params, force the palette and write "
            'presets. Bind it to a loopback host (listen = "127.0.0.1:8080"), or '
            "on a network you trust set [wled].allow_unauthenticated = true."
        )
    if not 1.0 <= cfg.wled.rate_hz <= 120.0:
        raise ConfigError(f"[wled].rate_hz must be 1..120, got {cfg.wled.rate_hz}")
    if not isinstance(cfg.wled.broadcast_tempo_fallback, bool):
        raise ConfigError(
            "[wled].broadcast_tempo_fallback must be true/false, got "
            f"{cfg.wled.broadcast_tempo_fallback!r}"
        )
    if broadcast_on and cfg.wled.broadcast_tempo_fallback:
        return
    if broadcast_on and not has_sid_scene(cfg):
        log.warning(
            "[wled] broadcast enabled but no SID-driven scene (waveform, or "
            "generative with audio_source = 'sid') configured — nothing "
            "will be broadcast."
        )


# Every whole-Config validator in this module, in apply order;
# `session.validate_configs` iterates this rather than naming them one by one.
# tests/test_session.py holds the tuple to a partition of the
# module's `validate_*(cfg: Config)` callables. The two section-level validators
# (`validate_control_cfg`, `validate_midi_control_cfg`) are excluded: [control]
# and [midi_control] are process-wide, checked once against the master.
PER_SYSTEM_VALIDATORS: tuple[Callable[[Config], None], ...] = (
    validate_nmi_sample_rate,
    validate_sampler_cfg,
    validate_dac_curve_cfg,
    validate_dac_bitmap_tempo_cfg,
    validate_sid_model_cfg,
    validate_dither_cfg,
    validate_color_match_cfg,
    validate_cell_strategy_cfg,
    validate_motion_smoothing_cfg,
    validate_input_smoothing_cfg,
    validate_sharpen_cfg,
    validate_auto_fit_shot_cfg,
    validate_flicker_cfg,
    validate_hardware_palette_cfg,
    validate_wled_cfg,
)


# The per-type validators, keyed the same way `_BUILDERS` is.
# tests/test_scene_factory_seams.py holds this to config.SCENE_TYPES and to
# _BUILDERS. `None` means "no display mode" — launcher owns the VIC.
_VALIDATORS: dict[str, Callable[[SceneCfg, Config], DisplayMode | None]] = {
    "webcam": _validate_webcam,
    "blank": _validate_blank,
    "video": _validate_video,
    "waveform": _validate_waveform,
    "midi": _validate_midi,
    "asid": _validate_asid,
    "slideshow": _validate_slideshow,
    "launcher": _validate_launcher,
    "generative": _validate_generative,
    "wled": _validate_wled,
}


def _overlay_check_modes(s: SceneCfg, cfg: Config, mode: DisplayMode) -> list[DisplayMode]:
    """Every display mode this scene's overlays have to be compatible with.

    One mode for every scene type except a `display = "random"` slideshow,
    which re-picks from `QUANTIZING_DISPLAYS` at every setup() and never
    re-validates. Checking the single pick the validator happened to roll made
    the answer a die roll: `validate_for_scene` rejects a text/big_text
    overlay on `mcm` (MCMDisplayMode is neither PETSCII- nor
    bitmap-text-compatible), so the same unchanged config loaded on about four
    runs in five and `--doctor` returned a different verdict from one
    invocation to the next — and when it did load, the runtime re-pick could
    still land on the rejected mode with no check at all. Requiring every pick
    to accept the overlay makes the answer deterministic and true for the
    whole run."""
    if s.type != "slideshow" or s.display != "random":
        return [mode]
    wiring = display_wiring_for_scene(s, cfg)
    return [build_wired_display_mode(name, wiring) for name in QUANTIZING_DISPLAYS]


# The scene types whose audio can run the REU pump: the ones a per-scene
# `audio` override applies to.
_AUDIO_SCENE_TYPES: tuple[str, ...] = next(
    f.metadata["applies_to"] for f in fields(SceneCfg) if f.name == "audio"
)


# The scene types whose builder takes its audio from `_resolve_live_audio`
# whatever else the scene sets. Generative goes there only for some
# `audio_source` values, so it is not listed.
_LIVE_AUDIO_SCENE_TYPES: tuple[str, ...] = ("webcam", "blank")


def _live_audio_suppressed(s: SceneCfg, *, is_ensemble: bool) -> bool:
    """Whether `_resolve_live_audio` hands scene `s` no audio: the scene opted
    out, or it runs in an ensemble, where live scenes never hold the audio."""
    return s.audio is False or is_ensemble


def _scene_runs_reu_pump(
    s: SceneCfg, cfg: Config, *, audio_enabled: bool, is_ensemble: bool
) -> bool:
    """Whether scene `s` will start the REU audio pump and its $0314 IRQ."""
    if not (cfg.audio.use_reu_pump and audio_enabled):
        return False
    # A backend with no REU has the pump coerced off once it connects, which is
    # after this check runs. An unknown token keeps the refusal.
    profile = BASE_PROFILES.get(cfg.hardware.backend)
    if profile is not None and not profile.supports_reu:
        return False
    if s.type not in _AUDIO_SCENE_TYPES or s.audio is False:
        return False
    if s.type == "generative":
        if s.audio_source != "mic":
            return False
    elif s.type not in _LIVE_AUDIO_SCENE_TYPES:
        return True
    return not _live_audio_suppressed(s, is_ensemble=is_ensemble)


def reject_irq_hook_conflict(
    overlay: Overlay,
    display_mode: DisplayMode,
    s: SceneCfg,
    cfg: Config,
    *,
    audio_enabled: bool,
    is_ensemble: bool = False,
) -> None:
    """Raise ValueError when `overlay` would take the $0314 IRQ vector and mask
    CIA #1 on a scene whose audio runs the REU pump.

    The pump's refill IRQ is CIA #1 Timer A through $0314, and overlays set up
    after the scene has started its audio: the overlay's mask silences the pump,
    and the ring replays stale audio for the rest of the scene."""
    mode_name = getattr(display_mode, "name", "?")
    if mode_name not in overlay.HOOKS_IRQ_ON_MODES:
        return
    if not _scene_runs_reu_pump(s, cfg, audio_enabled=audio_enabled, is_ensemble=is_ensemble):
        return
    raise ValueError(
        f"overlay {overlay.name!r} on a {mode_name!r} display installs its own "
        "$0314 IRQ handler and masks CIA #1, the REU audio pump's interrupt, so "
        "it cannot run while [audio].use_reu_pump is on. Set "
        "[audio].use_reu_pump = false, or give this scene `audio = false`."
    )


def reject_kawari_reu_pump_conflict(
    display_mode: DisplayMode,
    s: SceneCfg,
    cfg: Config,
    *,
    audio_enabled: bool,
    is_ensemble: bool = False,
) -> None:
    """Raise ValueError when a Kawari display would share its scene with the
    REU audio pump.

    Both Kawari IRQs, the TeensyROM+ flip and the Ultimate sequencer, take the
    $0314 vector without handing off to the pump, so whichever installs second
    stops the other: frames stop flipping, or the ring replays stale audio."""
    if not isinstance(display_mode, (Kawari160DisplayMode, Kawari320DisplayMode)):
        return
    if not _scene_runs_reu_pump(s, cfg, audio_enabled=audio_enabled, is_ensemble=is_ensemble):
        return
    raise ValueError(
        f"display {display_mode.name!r} cannot run while [audio].use_reu_pump is "
        "on: the Kawari's IRQ and the REU audio pump both need the $0314 vector. "
        "Set [audio].use_reu_pump = false, or give this scene `audio = false`."
    )


def _check_the_scene_fits(
    modes: Sequence[DisplayMode],
    s: SceneCfg,
    cfg: Config,
    *,
    audio_enabled: bool,
    is_ensemble: bool,
) -> None:
    """Raise ValueError when the scene's sound or one of its overlays cannot go
    with any one of `modes`."""
    for mode in modes:
        reject_kawari_reu_pump_conflict(
            mode, s, cfg, audio_enabled=audio_enabled, is_ensemble=is_ensemble
        )
    audio_proxy = _AUDIO_SENTINEL if audio_enabled else None
    for ov_cfg in s.overlays:
        ov = build_overlay(ov_cfg, audio_proxy)
        for mode in modes:
            validate_for_scene(ov, mode)
            reject_irq_hook_conflict(
                ov, mode, s, cfg, audio_enabled=audio_enabled, is_ensemble=is_ensemble
            )


def validate_scene_cfg(
    s: SceneCfg, cfg: Config, *, audio_enabled: bool, is_ensemble: bool = False
) -> None:
    """Pre-construction validation for a SceneCfg.

    Runs every check that `build_scene` would surface at load time, without
    instantiating a Scene. Safe to call without api/audio/source — used by
    `doctor.validate_load_result` to collect all configuration errors in one
    pass instead of failing fast on the first one.

    Raises ValueError (display-mode parse, required fields, overlay
    compatibility) or OrchestratorError (orchestrate=true with no
    claiming subclass). The constructor-only webcam check (`source is None`)
    lives in `_build_webcam` — doctor mode runs without a source and must
    not be tripped by it.

    Per-type checks live in `_validate_<type>` helpers, each returning the
    display mode the scene will paint (so the shared overlay-compat loop can
    validate against it). Launcher is the exception — it owns the VIC, so it
    self-validates (including its orchestrator) and we return immediately."""
    # Validated before the launcher early return so it is caught on every type.
    # `effect` and `effects` are mutually exclusive: one authoring style per scene.
    if s.effect is not None and s.effects:
        raise ValueError(
            "set either `effect` (single) or `effects` (chain), not both — got "
            f"effect={s.effect!r} and effects={s.effects!r}"
        )
    effect_layers = s.effects if s.effects else ([s.effect] if s.effect is not None else [])
    if effect_layers:
        for name in effect_layers:
            if name not in _EFFECT_CHOICES:
                raise ValueError(f"effect must be one of {_EFFECT_CHOICES} or unset, got {name!r}")
        if s.type not in _EFFECT_SCENE_TYPES:
            raise ValueError(
                f"effect is not supported on {s.type!r} scenes (they don't render a "
                f"video frame). Supported: {tuple(sorted(_EFFECT_SCENE_TYPES))}."
            )
    if s.mod_source not in _MOD_SOURCE_CHOICES:
        raise ValueError(f"mod_source must be one of {_MOD_SOURCE_CHOICES}, got {s.mod_source!r}")

    if s.color and s.type not in _EFFECT_SCENE_TYPES:
        raise ValueError(
            f"color is not supported on {s.type!r} scenes (they don't render a "
            f"video frame). Supported: {tuple(sorted(_EFFECT_SCENE_TYPES))}."
        )

    if s.start_s is not None and s.type != "video":
        raise ValueError(
            f"start_s is only supported on video scenes, not {s.type!r}. "
            "Remove the field (it would be a silent no-op here)."
        )

    if s.duration_s is not None and s.duration_s < 0:
        raise ValueError(f"duration_s must be >= 0 (0 = run forever), got {s.duration_s!r}")

    validate = _VALIDATORS.get(s.type)
    if validate is None:
        raise ValueError(
            f"unknown scene type {s.type!r} (known: {', '.join(SCENE_TYPES)}). "
            "Note: scrolling_text is now an overlay — attach it via "
            "[[scenes.overlays]]."
        )
    mode = validate(s, cfg)
    if mode is None:
        # Launcher: the launched program owns the VIC, so there is no display mode and no
        # overlays for the shared compat loop below to check.
        return
    _check_the_scene_fits(
        _overlay_check_modes(s, cfg, mode),
        s,
        cfg,
        audio_enabled=audio_enabled,
        is_ensemble=is_ensemble,
    )

    if s.orchestrate:
        resolve_orchestrator(s)


def _half_system_rate(system: str) -> float:
    """Half the VIC refresh rate (25 PAL / 30 NTSC) — the default frame-push
    cap for a bitmap scene without digitized audio."""
    return 25.0 if system.upper() == "PAL" else 30.0


def _frame_push_default_fps(
    mode: DisplayMode,
    has_digitized_audio: bool,
    system: str,
    *,
    off_bus_audio: bool = False,
    always_fresh: bool = False,
) -> float | None:
    """Default ``target_fps`` for a frame-pushing scene that can stream the
    4-bit ``$D418`` digitized-audio DAC (video / live webcam / generative-mic).

    Bitmap modes (hires/mhires) push a full ~9-10 KB frame every frame; each
    DMA write halts the C64 bus, and when the digitized-audio DAC is *also*
    streaming, the combined halt load tears the picture at the system rate.
    So a bitmap scene streaming digitized audio caps at **20 fps** (both NTSC
    and PAL), and a bitmap scene without it at **half** the system rate
    (30 NTSC / 25 PAL).

    ``always_fresh`` marks a source that renders a NEW frame every tick and so
    has no dedup to fall back on — generative (the generator runs per tick) and
    live webcam (every grab differs), as against ``VideoScene``, which re-pushes
    only on a new source frame. For those, "char modes are cheap" stops holding
    once the DAC is streaming: mcm rewrites screen + color RAM every tick, and
    at the system rate that traffic shares the one DMA socket with the audio
    ring writes and jitters the NMI service. Audibly: an mcm generative scene
    with DAC audio at 60 fps is a noisy mess and is clean at 20 (HW 2026-07-25).
    So an always-fresh scene streaming digitized audio takes the same **20 fps**
    cap in char modes as in bitmap ones. Without the DAC there is nothing to
    protect, and off-bus sampler audio does not contend at all — both keep the
    playlist system default.

    A mode whose push holds frames back itself (``paces_its_pushes``, the
    Kawari ones) plays a video at half the system rate with the DAC too: at
    30 fps on NTSC its audio ring writes were late no more often than at 20.

    Otherwise char modes (petscii/mcm/blank) are cheap — a ~1 KB delta-cached
    screen — so they keep the playlist system default; this returns ``None``
    for them and the caller leaves ``target_fps`` unset.

    ``off_bus_audio`` is the Ultimate Audio FPGA PCM sampler (see sampler.py):
    audio streams straight from REU with zero SID/``$D418``/NMI/CPU, so it does
    NOT compete with frame uploads for the bus, and its presence forces the
    tear-free REU-staged (bank-swap) video path — whose frame uploads are
    bus-clean REUWRITEs, not CPU-halting host DMA. Both the audio-competition
    cap (20) and the host-DMA tear cap (half-rate) therefore lift, so this
    returns the **system rate** (60 NTSC / 50 PAL) as the poll *ceiling* only.
    Because ``VideoScene`` dedups (it re-pushes only on a new source frame —
    see scenes.py), this ceiling makes the *effective* push rate equal the
    source video's own fps: a 24 fps clip pushes 24/s (every frame, none
    dropped, no wasted re-pushes), a 30 fps clip 30/s, a 60 fps clip 60/s.
    I.e. sampler bitmap video plays at the source rate, capped at the VIC
    refresh — no artificial cap. HW-verified on .64 (audio stayed clean at a
    real 60/s push; see ``reference_ultimate_audio_sampler`` fps A/B).

    ``has_digitized_audio`` and ``off_bus_audio`` are contractually mutually
    exclusive — a scene's audio is on the ``$D418`` DAC or off-bus in the
    sampler, never both, and every caller constructs the pair that way. Should
    a future caller pass both anyway, ``has_digitized_audio`` wins: the 20 fps
    cap protects the on-bus stream, which is the one that can tear.

    Worth revisiting the DAC/muted caps once the firmware no longer halts the
    CPU on DMA writes (see ``u64ii_firmware_build`` / ``u64_zero_halt_dma_path``).
    """
    if has_digitized_audio and (always_fresh or mode.is_bitmapped):
        if mode.paces_its_pushes and not always_fresh:
            return _half_system_rate(system)
        return 20.0
    if not mode.is_bitmapped:
        return None
    if off_bus_audio:
        return 50.0 if system.upper() == "PAL" else 60.0
    return _half_system_rate(system)


@dataclass(frozen=True)
class _SceneBuildContext:
    """Everything ``build_scene`` hands a per-type ``_build_<type>`` helper.

    One frozen bundle instead of threading eight parameters through ten
    builders. ``s`` is the scene being built; the rest is the run-wide
    context (build_scene's docstring says what each field means)."""

    s: SceneCfg
    cfg: Config
    api: C64Backend
    audio: AudioStreamer | None
    source: WebcamSource | None
    is_ensemble: bool
    reu_available: bool
    sampler_available: bool

    @property
    def color(self) -> ColorCfg:
        """The effective [color] section for ``s`` — the global section with
        ``s.color``'s authored overrides applied. What every builder passes
        to its Scene/DisplayMode constructors instead of ``cfg.color``."""
        return scene_color(self.cfg, self.s)

    def display_mode(self, display: str | None) -> DisplayMode:
        """The scene's display mode for ``display``, with the probe verdicts
        threaded through — the call every frame-bearing builder makes."""
        return _display_mode_for_scene(
            display,
            self.s,
            self.cfg,
            reu_available=self.reu_available,
        )


@dataclass(frozen=True)
class LinkCompany:
    """What shares the link and the C64's bus with a scene's frames, in the
    terms :func:`_frame_push_default_fps` takes."""

    dac_audio: bool = False
    sampler_audio: bool = False
    always_fresh: bool = False


#: The order the display modes are stepped through, from the least detailed.
#: "hires" stands for "hires_edges" too: SHIFT moves between those.
DISPLAY_CYCLE = ("petscii", "mcm", "dmcm", "hires", "mhires", "kawari160", "kawari320")


def _live_settings(mode: DisplayMode) -> dict[str, Any]:
    settings: dict[str, Any] = {name: getattr(mode, name) for name in mode.LIVE_PARAMS}
    settings.update((name, mode.get_live_choice(name)) for name in mode.LIVE_CHOICES)
    if "palette_mode" in settings:
        settings["palette_mode"] = (settings["palette_mode"], mode._force_palette)
    return settings


def _change_live_settings(api: C64Backend, mode: DisplayMode, settings: dict[str, Any]) -> None:
    for name, value in settings.items():
        if name in mode.LIVE_PARAMS:
            setattr(mode, name, value)
        elif name not in mode.LIVE_CHOICES:
            continue
        elif name == "palette_mode":
            palette_mode, forced = value
            cast(Any, mode).set_palette_mode(api, palette_mode, force_palette=forced)
        else:
            mode.set_live_choice(api, name, value)


class DisplaySwitch:
    """The other display modes a built scene can move to on this machine, and
    what each of them needs. `build_scene` gives one to every scene that shows
    frames in one of the `DISPLAY_CYCLE` modes."""

    def __init__(self, ctx: _SceneBuildContext, company: LinkCompany | None):
        """`company` is None for a scene of still pictures, which plays no
        sound and paints too seldom to need a frame-rate cap."""
        self._ctx = ctx
        self._company = company or LinkCompany()
        self._stills = company is None
        self._changed_live: dict[str, Any] = {}
        # A mode can refuse a value (flicker blending pins the color match), so
        # a change is told by what the mode held, not by what it was given.
        self._settings_seen: WeakKeyDictionary[DisplayMode, dict[str, Any]] = WeakKeyDictionary()

    def displays(self, scene: Scene) -> tuple[str, ...]:
        """The names the scene can show now, in `DISPLAY_CYCLE` order from the
        one it is showing, which is always the first."""
        assert scene.display_mode is not None
        current = scene.display_mode.name
        at = DISPLAY_CYCLE.index(current)
        others = DISPLAY_CYCLE[at + 1 :] + DISPLAY_CYCLE[:at]
        return (
            current,
            *(d for d in others if d in self._allowed and self._tune_leaves_room(scene, d)),
        )

    def next_mode(self, scene: Scene) -> DisplayMode | None:
        """A new display mode of the next of `displays()`, or None when there
        is no other. What was changed live (a MIDI fader, SHIFT) in any mode
        the scene has shown is changed in this one too, where it has it."""
        _, *others = self.displays(scene)
        if not others:
            return None
        self._note_live_changes(scene)
        mode = self.build(others[0])
        _change_live_settings(self._ctx.api, mode, self._changed_live)
        self._settings_seen[mode] = _live_settings(mode)
        return mode

    def _note_live_changes(self, scene: Scene) -> None:
        shown = scene.display_mode
        assert shown is not None
        now = _live_settings(shown)
        before = self._settings_seen.get(shown)
        if before is None:
            before = _live_settings(self.build(shown.name))
        self._changed_live.update({n: v for n, v in now.items() if v != before[n]})
        self._settings_seen[shown] = now

    def build(self, display: str) -> DisplayMode:
        """A new display mode for the scene, `display` being one of
        `displays()`. "hires" comes back with the edges the scene is configured
        with."""
        s = self._ctx.s
        if display == "hires" and resolve_scene_display(s.display, s.type) == "hires_edges":
            display = "hires_edges"
        return build_wired_display_mode(
            display,
            display_wiring_for_scene(
                s,
                self._ctx.cfg,
                reu_available=self._ctx.reu_available,
                force_host_dma=_plays_a_sid(s),
            ),
        )

    def target_fps(self, mode: DisplayMode) -> float | None:
        """`Scene.target_fps` for the scene in `mode`."""
        if self._ctx.s.target_fps is not None:
            return float(self._ctx.s.target_fps)
        if self._stills:
            return None
        return _frame_push_default_fps(
            mode,
            self._company.dac_audio,
            self._ctx.cfg.ultimate64.system,
            off_bus_audio=self._company.sampler_audio and not self._company.always_fresh,
            always_fresh=self._company.always_fresh,
        )

    @functools.cached_property
    def _allowed(self) -> frozenset[str]:
        """The modes this scene could be configured with here. Worked out on
        first use, so a scene nobody switches pays nothing for it, and kept,
        because the Kawari's part of it reads an Ultimate's settings."""
        return frozenset(
            d
            for d in DISPLAY_CYCLE
            if self._config_allows(d) and self._sound_allows(d) and self._machine_shows(d)
        )

    def _config_allows(self, display: str) -> bool:
        s, cfg = self._ctx.s, self._ctx.cfg
        try:
            _reject_kawari_beside_a_sid_player(s, display)
            _check_the_scene_fits(
                [self.build(display)],
                s,
                cfg,
                audio_enabled=self._ctx.audio is not None,
                is_ensemble=self._ctx.is_ensemble,
            )
        except ValueError:
            return False
        return True

    def _sound_allows(self, display: str) -> bool:
        ctx = self._ctx
        if self._company.dac_audio:
            shown = replace(ctx, s=replace(ctx.s, display=display))
            return not _dac_breaks_the_picture(shown)
        if self._company.sampler_audio:
            # The format is fixed once the file is open.
            playing = _sampler_format(ctx, resolve_scene_display(ctx.s.display, ctx.s.type))
            return playing.link_share <= _sampler_format(ctx, display).link_share
        return True

    def _machine_shows(self, display: str) -> bool:
        if display not in KAWARI_PICTURE_MODES:
            return True
        try:
            require_kawari_hires(self._ctx.api, display)
        except RuntimeError:
            return False
        return True

    def _tune_leaves_room(self, scene: Scene, display: str) -> bool:
        source = getattr(scene, "audio_source", None)
        if not isinstance(source, SidFileAudioSource):
            return True
        return source.leaves_room_for(self.build(display).bank0_ram)


def _make_switchable(ctx: _SceneBuildContext, scene: Scene, company: LinkCompany | None) -> None:
    """Give a frame-bearing scene its :class:`DisplaySwitch` and the default
    frame rate for the display mode it starts in. A video on the blank display
    shows no frames, so it gets only the rate."""
    assert scene.display_mode is not None
    switch = DisplaySwitch(ctx, company)
    scene.target_fps = switch.target_fps(scene.display_mode)
    if scene.display_mode.name in DISPLAY_CYCLE:
        scene.display_switch = switch


def _dac_breaks_the_picture(ctx: _SceneBuildContext) -> bool:
    return not ctx.api.profile.supports_dac_in_bitmap_modes and draws_a_bitmap(ctx.s)


def _resolve_live_audio(ctx: _SceneBuildContext, name: str, label: str) -> AudioStreamer | None:
    """The DAC streamer a live-input scene (webcam / blank / generative mic)
    should carry, or None for silence.

    Default: follow global [audio].enabled. When ``ctx.audio`` is None the
    streamer wasn't constructed (global is off) so the scene runs silent;
    when it's a real streamer, the scene picks it up. Set ``audio = false``
    per-scene to opt out even when the global is on. In ensemble mode live
    scenes never hold the audio spotlight, so audio is always suppressed —
    with a log line when the scene explicitly opted in. A microphone plays
    only through the DAC, so where that would break the picture the scene
    runs silent too, with a warning."""
    if ctx.audio is None or not _live_audio_suppressed(ctx.s, is_ensemble=ctx.is_ensemble):
        plays_a_microphone = ctx.s.type != "generative" or ctx.s.audio_source == "mic"
        if ctx.audio is not None and plays_a_microphone and _dac_breaks_the_picture(ctx):
            log.warning(
                "[%s] %s: no microphone sound beside a bitmap or Kawari picture on an "
                "Ultimate II+: the 4-bit DAC it plays through corrupts the C64 there. "
                "display = 'petscii' or 'mcm' plays it, and a generative scene can "
                "still follow the microphone with audio_source = 'listen'.",
                name,
                label,
            )
            return None
        return ctx.audio
    if ctx.is_ensemble and ctx.s.audio is True:
        log.info(
            "[%s] %s: audio suppressed in ensemble mode "
            "(live scenes never hold the audio spotlight)",
            name,
            label,
        )
    return None


def _sampler_format(ctx: _SceneBuildContext, display: str) -> SamplerFormat:
    """The format the sampler plays beside a picture in `display`."""
    return resolve_sampler_format(
        ctx.api.profile,
        bits=ctx.cfg.audio.sampler_bits,
        sample_rate=ctx.cfg.audio.sampler_sample_rate,
        ref_clock_hz=sampler_clock_hz(ctx.cfg),
        budget=(
            KAWARI_SAMPLER_LINK_BUDGET if display in KAWARI_PICTURE_MODES else SAMPLER_LINK_BUDGET
        ),
    )


def _resolve_sampler_audio(ctx: _SceneBuildContext) -> UltimateAudioSampler | None:
    """A per-scene Ultimate Audio sampler when [audio].backend resolves to
    it, else None (the caller keeps the shared 4-bit DAC streamer).

    On a sampler-capable U64 with the Ultimate Audio sampler available, video
    and generative-file scenes swap the shared ``$D418`` DAC for a per-scene
    UltimateAudioSampler (high fidelity, off the C64 bus — see sampler.py).
    It satisfies the same scene-facing audio contract (sample_rate /
    position_seconds / push_samples / stop), so scenes drive it
    polymorphically; mic/webcam scenes keep the shared DAC."""
    backend = resolve_audio_backend(
        ctx.cfg.audio.backend,
        supports_sampler=ctx.api.profile.supports_sampler,
        sampler_available=ctx.sampler_available,
        dac_usable=not _dac_breaks_the_picture(ctx),
    )
    if backend != "sampler":
        return None
    fmt = _sampler_format(ctx, resolve_scene_display(ctx.s.display, ctx.s.type))
    log.info("Ultimate Audio sampler: %s", fmt.describe())
    return UltimateAudioSampler(
        ctx.api,
        sample_rate=fmt.sample_rate,
        bits=fmt.bits,
        ref_clock_hz=sampler_clock_hz(ctx.cfg),
    )


def _video_tempo_scale(cfg: Config, mode: DisplayMode, *, dac_audio: bool) -> float | None:
    """Bitmap + ``$D418``-DAC tempo compensation factor (1.0 = none), or None
    for the link's figure, which VideoScene takes at setup.

    On the host-DMA 4-bit DAC path over a bitmap mode, the frame writes and
    REU copies play the content ~1/s SLOW. Pre-compress it by 1/s (audio +
    video PTS × s) so it nets to real time. Gated OFF (1.0) for the off-bus
    sampler, char modes, and muted scenes — none of which stretch
    (``dac_audio`` False covers sampler and muted). A soundtrack streamed
    through the REU pump follows its own measured drain instead
    (VideoScene._take_tempo)."""
    if not dac_audio or not isinstance(mode, BitmapDisplayMode):
        return 1.0
    return _video_tempo_configured(cfg, mode)


def _file_drain_start(mode: DisplayMode, api: C64Backend) -> float | None:
    """The measured drain an audio file on the ``$D418`` DAC starts from over
    ``mode``, or None to leave the start to the drain follower's prediction."""
    if not (isinstance(mode, BitmapDisplayMode) and mode.use_reu_staged):
        return None
    return api.profile.staged_bitmap_drain(mode.name)


def _video_tempo_configured(cfg: Config, mode: DisplayMode) -> float | None:
    """The ``[audio].dac_bitmap_tempo_*`` value set for ``mode``, or None when
    unset: then the scene starts from the backend's figure and follows the
    drain it measures (VideoScene._follow_drain)."""
    if isinstance(mode, DMCMDisplayMode):
        return None
    if isinstance(mode, MultiHiresDisplayMode):
        return cfg.audio.dac_bitmap_tempo_mhires
    return cfg.audio.dac_bitmap_tempo_hires


def _clean_scene_name(title: str) -> str:
    """A resolved media title, made safe to use as a scene name.

    The title comes from the page or container the operator pointed at — i.e.
    from whoever controls it — and lands in `scene.name`, which reaches
    `control_plane`'s `current_scene`, the SCENE_CONFIG_JSON snapshot, the
    interstitial card and `log.info` calls that interpolate it with no args.
    An interior newline there is enough to forge a second `--log-file` record
    (the shape `profiler` was hardened against), so collapse every control
    character and whitespace run to single spaces and cap the length."""
    return " ".join(_CONTROL_CHARS.sub(" ", title).split())[:MAX_SCENE_NAME_CHARS]


#: What would end a URL's entry in the playlist
#: `c64cast.video.video.split_stream_playlist` writes it into.
_PLAYLIST_ENTRY_END = re.compile(r'["\x00-\x1f\x7f]')


def _check_stream_urls(spec: str, resolved: ResolvedMedia) -> None:
    """Refuse a stream URL that must not reach FFmpeg. yt-dlp's come from the
    remote site, for its generic extractor from the fetched page's own markup."""
    split = resolved.audio_url is not None
    for url in filter(None, (resolved.stream_url, resolved.audio_url)):
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            # `resolve_file_spec`'s literal-path branch gates on the suffix alone, so a
            # `file://` or `udp://` value would reach PyAV/ffmpeg, which honors both.
            raise ValueError(
                f"video: {redact_media_spec(spec)!r} resolved to a "
                f"{scheme or 'scheme-less'} stream URL; only http/https "
                "media streams are played."
            )
        if split and _PLAYLIST_ENTRY_END.search(url):
            raise ValueError(
                f"video: {redact_media_spec(spec)!r} resolved to a stream URL that is "
                "not a valid URL: it contains a quote or a control character."
            )


def _resolve_video_source(
    s: SceneCfg,
) -> tuple[str, float | None, str | None, ResolvedMedia | None]:
    """The video scene's (file_spec, start_s, title, resolved) after URL
    resolution. `resolved` is the full ResolvedMedia (None for a local file) —
    the caller stashes its uploader/license/webpage_url onto the scene for
    recording_metadata to read.

    A single media URL (YouTube et al.) is resolved here — the ONE resolution
    path shared with quick playback — so config-driven videos accept URLs
    too. Its t=/start= timestamp folds into start_s (an explicit start_s
    wins), and the resolved title names the scene (an explicit name
    wins). Local files / dir / glob / multi specs are untouched."""
    assert s.file is not None  # narrowed by validate_scene_cfg
    file_spec = s.file
    start_s = s.start_s
    title = None
    resolved = None
    if _is_single_url_spec(s.file):
        # Deferred: cycle with quickcast (see _validate_video).
        from .quickcast import resolve_video_url

        log.info("video: resolving %s", redact_media_spec(s.file))
        resolved = resolve_video_url(s.file.strip())
        _check_stream_urls(s.file, resolved)
        file_spec = resolved.stream_url
        if start_s is None:
            start_s = resolved.start_s
        if resolved.title:
            title = _clean_scene_name(resolved.title)
    return file_spec, start_s, title, resolved


def _build_webcam(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    if ctx.source is None:
        raise ValueError(
            "webcam scene declared but no WebcamSource was provided — "
            "this should have been caught at cli.py startup"
        )
    display = resolve_scene_display(s.display, s.type)
    mode = ctx.display_mode(display)
    name = s.name or f"Webcam {display}"
    scene_audio = _resolve_live_audio(ctx, name, "live webcam scene")
    scene = WebcamScene(
        ctx.api,
        scene_audio,
        mode,
        ctx.source,
        cfg.audio,
        name,
        color=ctx.color,
        pixel_aspect=cfg.hardware.pixel_aspect,
    )
    # always_fresh: every camera grab differs, so there is no dedup and even a char
    # mode repaints the whole screen each tick.
    _make_switchable(ctx, scene, LinkCompany(dac_audio=scene_audio is not None, always_fresh=True))
    return scene


def _build_blank(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    mode = _build_display_mode(
        "blank",
        border=s.border,
        background=s.background,
        use_reu_staged=resolve_use_reu_staged(
            cfg.video.use_reu_staged,
            "blank",
            reu_available=ctx.reu_available,
            audio_reu_pump_active=cfg.audio.use_reu_pump,
        ),
    )
    name = s.name or "Blank"
    scene_audio = _resolve_live_audio(ctx, name, "live blank scene")
    return BlankScene(ctx.api, scene_audio, mode, cfg.audio, name)


def _build_video(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    mode = ctx.display_mode(s.display)
    video_audio: AudioStreamer | UltimateAudioSampler | None = (
        None if s.audio is False else ctx.audio
    )
    using_sampler = False
    if video_audio is not None:
        sampler = _resolve_sampler_audio(ctx)
        if sampler is not None:
            video_audio = sampler
            using_sampler = True
    has_dac_audio = video_audio is not None and not using_sampler
    file_spec, start_s, url_title, resolved = _resolve_video_source(s)
    scene = VideoScene(
        ctx.api,
        video_audio,
        mode,
        file_spec,
        prepend_alignment_marker=(cfg.audio.source_alignment_marker and cfg.audio.use_reu_pump),
        color=ctx.color,
        start_s=start_s or 0.0,
        tempo_scale=_video_tempo_scale(cfg, mode, dac_audio=has_dac_audio),
        loop_audio=cfg.midi_control.loop_audio,
        setup_progress=cfg.video.setup_progress_bar,
        pixel_aspect=cfg.hardware.pixel_aspect,
        aspect_mode=s.aspect_mode,
        audio_url=resolved.audio_url if resolved else None,
    )
    if url_title:
        scene.use_url_title(url_title)
    scene.tempo_for_mode = functools.partial(_video_tempo_scale, cfg, dac_audio=has_dac_audio)
    # Read only by recording_metadata._video_source for the SCENE_CONFIG_JSON snapshot.
    scene.source_info = resolved
    # The sampler plays off the C64 bus, so it imposes neither the 4-bit DAC's bitmap
    # fps cap nor the muted half-rate cap (its REU-staged uploads are bus-clean), and
    # sampler bitmap video uncaps to the system rate. VideoScene dedups, so the
    # effective push rate is then the source video's own fps.
    _make_switchable(ctx, scene, LinkCompany(dac_audio=has_dac_audio, sampler_audio=using_sampler))
    return scene


def _resolve_sid_play_rate(cfg: Config) -> str | float | None:
    """`[ultimate64].sid_play_rate`, forced off when something else in the run
    owns CIA #1 Timer A.

    The REU audio pump reprograms Timer A to its own matched rate
    (audio.py's `_arm_reu_pump`). Retuning the same timer for the SID's PLAY
    rate would have the two overwrite each other, so the pump — which is
    load-bearing for audio continuity — wins and the tempo correction is
    dropped with a note rather than left to fight."""
    if cfg.ultimate64.sid_play_rate in (None, "off"):
        return None
    if cfg.audio.use_reu_pump:
        log.info(
            "[ultimate64].sid_play_rate is ignored while [audio].use_reu_pump "
            "is on — the REU pump owns CIA #1 Timer A. Vsync tunes play at the "
            "kernal jiffy rate (PAL tunes ~20%% fast)."
        )
        return None
    return cfg.ultimate64.sid_play_rate


def _build_waveform(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    db = _load_songlengths(cfg.playlist.songlengths_file)
    assert s.file is not None  # narrowed by validate_scene_cfg
    return WaveformScene(
        ctx.api,
        ctx.audio,
        file=s.file,
        song=s.song,
        duration_s=s.duration_s,
        target_fps=s.target_fps,
        system=cfg.ultimate64.system,
        color_mode=s.color_mode,
        voice_colors=s.voice_colors or None,
        waveform_colors=s.waveform_colors or None,
        time_base=s.time_base,
        auto_cycles=s.auto_cycles,
        persistence=s.persistence,
        scroll_columns=s.scroll_columns,
        songlengths_db=db,
        sid_model=resolve_sid_model_cfg(cfg),
        sid_panning=cfg.ultimate64.sid_panning,
        sid_volume=cfg.ultimate64.sid_volume,
        sid_play_rate=_resolve_sid_play_rate(cfg),
    )


def _build_slideshow(ctx: _SceneBuildContext) -> Scene:
    s = ctx.s
    display = _resolve_slideshow_display(s.display)
    wiring = display_wiring_for_scene(
        s,
        ctx.cfg,
        reu_available=ctx.reu_available,
    )
    assert s.file is not None  # narrowed by validate_scene_cfg
    # Pass the *original* display spec (may be "random") so the scene can re-resolve at
    # each setup(), and the same DisplayWiring so the re-pick goes back through
    # `build_wired_display_mode` instead of re-deriving the cluster.
    scene = SlideshowScene(
        ctx.api,
        build_wired_display_mode(display, wiring),
        s.file,
        image_duration_s=s.image_duration_s,
        display_spec=s.display,
        wiring=wiring,
        color=wiring.color,
        aspect_mode=s.aspect_mode,
        pixel_aspect=ctx.cfg.hardware.pixel_aspect,
    )
    _make_switchable(ctx, scene, None)
    return scene


def _build_generative(ctx: _SceneBuildContext) -> Scene:
    s = ctx.s
    gen = build_generator(s.source)
    name = s.name or f"Generative {s.source}"
    if s.audio_source == "sid":
        return _build_generative_sid(ctx, gen, name)
    if s.audio_source == "listen":
        return _build_generative_listen(ctx, gen, name)
    return _build_generative_live(ctx, gen, name)


def _build_generative_sid(ctx: _SceneBuildContext, gen: GenerativeSource, name: str) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    # Force host-DMA: the SID player owns the $0314 IRQ for PLAY, so the display must
    # not install the REU bank-swap raster IRQ. The SID drives the chip directly, so
    # the scene carries no DAC streamer and holds the ensemble audio lock rather than
    # being live-mic suppressed.
    mode = _display_mode_for_scene(s.display, s, cfg, force_host_dma=True)
    assert s.file is not None  # narrowed by _validate_generative
    audio_src = SidFileAudioSource(
        ctx.api,
        s.file,
        song=s.song,
        display_mode=mode,
        system=cfg.ultimate64.system,
        reactive=s.reactive,
        sid_model=resolve_sid_model_cfg(cfg),
        sid_panning=cfg.ultimate64.sid_panning,
        sid_volume=cfg.ultimate64.sid_volume,
        sid_play_rate=_resolve_sid_play_rate(cfg),
    )
    scene = SourceScene(ctx.api, None, mode, gen, audio_src, name, color=ctx.color)
    # A bitmap display pushes a full ~9-10 KB frame via host DMAWRITE, which at full
    # system rate competes with the SID player's per-frame PLAY IRQ for the bus.
    _make_switchable(ctx, scene, LinkCompany())
    return scene


def _build_generative_listen(ctx: _SceneBuildContext, gen: GenerativeSource, name: str) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    mode = ctx.display_mode(s.display)
    # Listen-only drives neither the DAC nor the SID, so it is never ensemble-
    # suppressed and ignores the per-scene `audio` toggle; it needs the shared streamer
    # only to own the input and the analysis sink. The analyzer taps pre-DSP, so
    # per-scene pre-emphasis is irrelevant and the SourceScene gets no DAC audio.
    audio_src: AudioSource
    if ctx.audio is not None and s.reactive:
        audio_src = MicAudioSource(
            ctx.audio,
            cfg.audio,
            display_mode=mode,
            reactive=True,
            listen_only=True,
            features_cfg=cfg.audio_features,
        )
    else:
        audio_src = NullAudioSource()
    scene = SourceScene(ctx.api, None, mode, gen, audio_src, name, color=ctx.color)
    # A bitmap display still pushes a full ~9-10 KB frame per tick over host DMA, and a
    # generator renders a fresh frame every tick with no dedup — the half-rate tear cap
    # is about host-DMA tear, not about the DAC.
    _make_switchable(ctx, scene, LinkCompany(always_fresh=True))
    return scene


def _build_generative_live(ctx: _SceneBuildContext, gen: GenerativeSource, name: str) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    mode = ctx.display_mode(s.display)
    scene_audio = _resolve_live_audio(ctx, name, "generative scene")
    audio_src: AudioSource
    file_audio_src: AudioFileSource | None = None
    scene_base_audio: AudioStreamer | UltimateAudioSampler | None = scene_audio
    file_uses_sampler = False
    if s.audio_source == "mic" and scene_audio is not None:
        audio_src = MicAudioSource(
            scene_audio,
            cfg.audio,
            display_mode=mode,
            reactive=s.reactive,
            features_cfg=cfg.audio_features,
        )
    elif s.audio_source == "file" and scene_audio is not None:
        # On a sampler-capable U64 (backend = auto/sampler) the file decodes into the
        # off-bus 16-bit sampler instead of the 4-bit $D418 DAC, whose NMI service is
        # jittered by every host-DMA RAM write and which quantizes to ~6-7 bits, leaving a
        # decoded track barely recognizable (HW-measured 2026-07-24). Falls back to the
        # DAC on TeensyROM, when the sampler is unavailable, or backend = "dac".
        assert s.file is not None  # narrowed by _validate_generative
        file_audio_obj: AudioStreamer | UltimateAudioSampler = scene_audio
        sampler = _resolve_sampler_audio(ctx)
        if sampler is not None:
            file_audio_obj = sampler
            file_uses_sampler = True
        scene_base_audio = file_audio_obj
        file_audio_src = AudioFileSource(
            file_audio_obj,
            s.file,
            reactive=s.reactive,
            features_cfg=cfg.audio_features,
            measured_drain=_file_drain_start(mode, ctx.api),
        )
        audio_src = file_audio_src
    else:
        audio_src = NullAudioSource()
    scene = SourceScene(ctx.api, scene_base_audio, mode, gen, audio_src, name, color=ctx.color)
    if file_audio_src is not None and s.duration_s is None:
        scene.duration_follows_audio = True
        scene.sync_duration_to_audio()
    # A mic/file-source generative scene is digitized-audio-capable like webcam/video,
    # so a bitmap display caps its frame push: 20 fps while the 4-bit DAC streams, half
    # the system rate (30/25) otherwise. A sampler-routed file scene keeps the muted
    # 30/25 cap rather than uncapping: the generator renders a fresh frame every tick,
    # and 60 mhires frames/s of REU bank-swap traffic starves the sampler's own REU
    # writes (audible static) and overloads the bus (C64-side visual crash, HW
    # 2026-07-24). always_fresh is also why the DAC's 20 fps cap applies in char modes
    # here — the repaint goes over the socket the audio ring shares.
    #
    # `audio_src`, not `scene_audio`, decides whether digitized audio is on the bus:
    # `_resolve_live_audio` hands back the shared streamer whenever [audio] is on,
    # including for `audio_source = "none"`, which pushes nothing to it.
    on_bus_digi = not isinstance(audio_src, NullAudioSource) and not file_uses_sampler
    _make_switchable(
        ctx,
        scene,
        LinkCompany(dac_audio=on_bus_digi, sampler_audio=file_uses_sampler, always_fresh=True),
    )
    return scene


def _build_wled(ctx: _SceneBuildContext) -> Scene:
    s = ctx.s
    mode = ctx.display_mode(s.display)
    wled_source = WLEDSource(
        s.sink_width,
        s.sink_height,
        ddp_port=s.sink_ddp_port,
        wled_port=s.sink_wled_port,
        sender_allowlist=frozenset(s.sink_allow) if s.sink_allow else None,
    )
    name = s.name or "WLED sink"
    scene = SourceScene(ctx.api, None, mode, wled_source, NullAudioSource(), name, color=ctx.color)
    # Bitmap displays push a full ~9-10 KB frame per update; default to half rate like
    # the other frame scenes. Through _frame_push_default_fps rather than a hand-coded
    # _half_system_rate so the cap policy has one home.
    _make_switchable(ctx, scene, LinkCompany())
    return scene


def _build_launcher(ctx: _SceneBuildContext) -> Scene:
    s = ctx.s
    assert s.file is not None  # narrowed by validate_scene_cfg
    # No audio streamer and no display mode: the launched program drives the real SID
    # and owns the VIC.
    return LauncherScene(
        ctx.api,
        s.file,
        input_source=s.input_source,
        reset_before_launch=s.reset_before_launch,
        min_duration_s=s.min_duration_s,
        max_duration_s=(math.inf if s.max_duration_s is None else s.max_duration_s),
        bypass_audio_lock=s.bypass_audio_lock,
    )


def _build_midi(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    a, d, sus, r = s.midi_adsr
    return MidiScene(
        ctx.api,
        ctx.audio,
        port=s.midi_port,
        waveform=s.midi_waveform,
        voice_waveforms=s.midi_voice_waveforms or None,
        voice_mode=s.midi_voice_mode,
        voice_channels=s.midi_voice_channels or None,
        program_change=s.midi_program_change,
        adsr=(a, d, sus, r),
        pulse_width=s.midi_pulse_width,
        filter_cutoff=s.midi_filter_cutoff,
        filter_resonance=s.midi_filter_resonance,
        filter_mode=s.midi_filter_mode,
        master_volume=s.midi_master_volume,
        voice_colors=s.voice_colors or None,
        color_mode=s.color_mode,
        waveform_colors=s.waveform_colors or None,
        time_base=s.time_base,
        auto_cycles=s.auto_cycles,
        persistence=s.persistence,
        scroll_columns=s.scroll_columns,
        target_fps=s.target_fps,
        system=cfg.ultimate64.system,
        name=s.name or "MIDI",
    )


def _build_asid(ctx: _SceneBuildContext) -> Scene:
    s, cfg = ctx.s, ctx.cfg
    return AsidScene(
        ctx.api,
        ctx.audio,
        port=s.asid_port,
        voice_colors=s.voice_colors or None,
        color_mode=s.color_mode,
        waveform_colors=s.waveform_colors or None,
        time_base=s.time_base,
        auto_cycles=s.auto_cycles,
        persistence=s.persistence,
        scroll_columns=s.scroll_columns,
        target_fps=s.target_fps,
        system=cfg.ultimate64.system,
        multi_sid=s.asid_multi_sid,
        max_sids=s.asid_max_sids,
        buffered_player=s.asid_buffered_player,
        sid_panning=cfg.ultimate64.sid_panning,
        sid_volume=cfg.ultimate64.sid_volume,
        name=s.name or "ASID",
    )


# One builder per scene type. validate_scene_cfg (always called first in
# build_scene) rejects unknown types, so the lookup cannot miss. Keep in sync with
# config.SCENE_TYPES — tests/test_config.py holds the two to the same set.
_BUILDERS: dict[str, Callable[[_SceneBuildContext], Scene]] = {
    "webcam": _build_webcam,
    "blank": _build_blank,
    "video": _build_video,
    "waveform": _build_waveform,
    "midi": _build_midi,
    "asid": _build_asid,
    "slideshow": _build_slideshow,
    "launcher": _build_launcher,
    "generative": _build_generative,
    "wled": _build_wled,
}

_LIVE_INPUT_TYPES = ("webcam", "blank", "midi", "asid")


def build_scene(
    s: SceneCfg,
    cfg: Config,
    api: C64Backend,
    audio: AudioStreamer | None,
    source: WebcamSource | None,
    *,
    is_ensemble: bool = False,
    reu_available: bool = False,
    sampler_available: bool = False,
) -> Scene:
    """Build a single Scene from a SceneCfg.

    Extracted from `scenes_from_config` so the playlist's broadcast
    interrupt machinery (see Playlist.EnsembleCoordinator.handle_broadcast_interrupt) can
    spin up follower scenes one at a time without re-iterating cfg.scenes.

    Needs the surrounding `Config` for context fields (ultimate64.system
    for SID timing, audio for streamer defaults, playlist.songlengths_file
    for waveform durations) that aren't on SceneCfg itself.

    `is_ensemble=True` forces live-scene (webcam, blank) audio off so the
    mic capture can't compete with the one system holding the ensemble
    audio lock for that scheduling window. Audio-bearing scene types
    (video, waveform, midi) still receive the streamer — the lock
    arbitrates which one actually drives the SID at any moment.

    `reu_available` is the startup probe's verdict on whether the U64's REU
    is enabled; it resolves the [video].use_reu_staged "auto" setting (see
    resolve_use_reu_staged). Callers that build scenes without a live probe
    (validation, doctor) leave it False so auto degrades to host-DMA.

    `sampler_available` is the probe's verdict on whether the U64's Ultimate
    Audio sampler is exposed + routed; it resolves [audio].backend for video
    scenes (see resolve_audio_backend). False without a probe → DAC.

    Per-type construction lives in the `_build_<type>` helpers dispatched
    through `_BUILDERS`, mirroring the `_validate_<type>` split; the epilogue
    below applies what every scene gets — an explicit name, duration
    resolution, an explicit target_fps, the effect chain, overlays, and the debug/OSD/pre-emphasis
    stamps."""
    validate_scene_cfg(s, cfg, audio_enabled=audio is not None, is_ensemble=is_ensemble)

    ctx = _SceneBuildContext(
        s=s,
        cfg=cfg,
        api=api,
        audio=audio,
        source=source,
        is_ensemble=is_ensemble,
        reu_available=reu_available,
        sampler_available=sampler_available,
    )
    _warn_if_flicker_is_dropped(ctx)
    scene = _BUILDERS[s.type](ctx)
    if s.name:
        scene.pin_name(s.name)

    # `scene.duration_s = math.inf` means "run until stopped":
    #   * explicit duration_s == 0 -> that sentinel (any type);
    #   * explicit duration_s  > 0 -> honored verbatim;
    #   * unset: a live-input type goes infinite in a SINGLE-scene playlist but keeps the base
    #     30 s in a multi-scene one, since an infinite live scene never becomes
    #     is_done and would wedge the rotation. Every other type keeps the default
    #     already set above.
    # The count has to be of scenes that actually reach the playlist: `scenes_from_config`
    # skips every `follower_only` scene and `Playlist.single_scene` counts what it was
    # handed, so one live scene plus a follower-only sibling is a single-scene playlist.
    single_scene_playlist = sum(1 for x in cfg.scenes if not x.follower_only) <= 1
    if s.duration_s is not None:
        scene.duration_s = math.inf if s.duration_s == 0 else s.duration_s
    elif s.type in _LIVE_INPUT_TYPES and single_scene_playlist:
        scene.duration_s = math.inf
    if s.target_fps is not None:
        scene.target_fps = float(s.target_fps)
    # Validated frame-bearing and mutually exclusive in validate_scene_cfg; applied in
    # order in scenes._render_with_overlays. Each layer inherits the scene's mod_source
    # so a clock/audio choice drives the whole stack uniformly.
    effect_names = s.effects if s.effects else ([s.effect] if s.effect is not None else [])
    if effect_names:
        chain = []
        for name in effect_names:
            eff = build_effect(name)
            eff.mod_source = s.mod_source
            chain.append(eff)
        scene.effects = chain
    _attach_overlays(scene, s.overlays)
    scene.show_frame_numbers = cfg.debug.frame_numbers
    scene.osd.enabled = cfg.midi_control.osd != "off"
    scene.osd.position = (
        cfg.midi_control.osd if cfg.midi_control.osd in ("top", "bottom") else "bottom"
    )
    scene.pre_emphasis = s.pre_emphasis if s.pre_emphasis is not None else cfg.dsp.pre_emphasis
    # Stamped on the instance so the playlist's orchestrator wiring can find the source
    # SceneCfg without re-iterating cfg.scenes.
    scene._cfg = s
    return scene


#: The display mode an auto-interleaved video plays in. Not configurable — an
#: interleaved clip is a filler between the configured scenes, so it takes the
#: historical hires-edges look rather than a `[[scenes]]` entry's choice.
_INTERLEAVED_VIDEO_DISPLAY = "hires_edges"


def _interleaved_video_cfg(path: str) -> SceneCfg:
    """The synthetic SceneCfg an auto-interleaved video is built from, so it
    goes through `build_scene` like every other scene.

    It used to construct `VideoScene` directly and re-derive one of the six
    things `_build_video` does — the frame-push cap — by hand. Everything else
    was silently absent: `tempo_scale` stayed at 1.0, which switched off the
    documented bitmap+DAC tempo compensation for exactly the combination
    (hires_edges over the $D418 DAC) it exists to correct;
    `_resolve_sampler_audio` never ran, so a sampler-capable U64 played
    interleaved clips on the lo-fi 4-bit DAC while every configured video
    scene got the off-bus sampler; and `color`, `loop_audio` and the whole
    build_scene epilogue (`osd`, `pre_emphasis`, `show_frame_numbers`, the
    effect chain, overlays) never applied. Scene defaults kept it from
    crashing, which is why it went unnoticed for so long."""
    return SceneCfg(type="video", file=path, display=_INTERLEAVED_VIDEO_DISPLAY)


def falls_back_to_webcam(cfg: Config) -> bool:
    """Whether :func:`scenes_from_config` will build its live-camera fallback
    scene, which the session has to open the camera for."""
    return all(s.follower_only for s in cfg.scenes)


def scenes_from_config(
    cfg: Config,
    api: C64Backend,
    audio: AudioStreamer | None,
    source: WebcamSource | None,
    *,
    is_ensemble: bool = False,
    reu_available: bool = False,
    sampler_available: bool = False,
) -> list[Scene]:
    """Build the playlist scene list from cfg.scenes.

    Interleaves videos between scenes when ``cfg.playlist.interleave_videos``
    is true and the videos directory contains video files (and PyAV is available).

    Scenes marked `follower_only = true` are skipped here — they exist only
    to be picked up as follower overrides during a cross-system broadcast
    (via `Orchestrator.follower_scene_cfg_for`, which reads `cfg.scenes`
    directly and still finds them by name).

    `is_ensemble` propagates to `build_scene` so live scenes (webcam,
    blank) are forced silent under ensemble coordination — see
    `build_scene` for the rationale.

    `reu_available` propagates to `build_scene` to resolve the
    [video].use_reu_staged "auto" setting (see resolve_use_reu_staged).

    `sampler_available` propagates to `build_scene` to resolve the
    [audio].backend selector for video scenes (see resolve_audio_backend)."""
    # Follower-only scenes build lazily at broadcast time via `build_follower_scene`, so
    # without this call a bad cfg would only surface mid-broadcast.
    for s in cfg.scenes:
        if s.follower_only:
            validate_scene_cfg(s, cfg, audio_enabled=audio is not None, is_ensemble=is_ensemble)

    base: list[Scene] = []
    for index, s in enumerate(cfg.scenes):
        if s.follower_only:
            continue
        scene = build_scene(
            s,
            cfg,
            api,
            audio,
            source,
            is_ensemble=is_ensemble,
            reu_available=reu_available,
            sampler_available=sampler_available,
        )
        # The scene's address in the *file*, so a live-tune save-back can write a per-scene
        # knob into the block it came from. Counted over cfg.scenes so a follower-only scene
        # earlier in the file doesn't shift everything after it; left None on every scene the
        # config did not name.
        scene.cfg_index = index
        base.append(scene)

    if falls_back_to_webcam(cfg):
        if source is None:
            raise ValueError(
                "no scenes configured and no WebcamSource available — "
                "configure at least one scene or attach a webcam"
            )
        base.append(
            WebcamScene(
                api,
                None,
                HiresDisplayMode(style="edges"),
                source,
                cfg.audio,
                "Live Hi-Res Edges",
                pixel_aspect=cfg.hardware.pixel_aspect,
            )
        )
        base[-1].duration_s = math.inf

    if not cfg.playlist.interleave_videos:
        return base
    if len(base) <= 1:
        # Single-scene playlists run in Playlist's single-scene mode; interleaving a video
        # would silently promote it to a multi-scene playlist.
        if _gather_videos(cfg.playlist.videos_dir):
            log.info(
                "interleave_videos skipped: single-scene playlist "
                "(loops the one scene; no place to insert videos)"
            )
        return base

    video_files = _gather_videos(cfg.playlist.videos_dir)
    if not video_files:
        return base
    if not ensure_pyav():
        log.warning(
            "Found %d video files but PyAV is not installed; skipping videos.", len(video_files)
        )
        return base

    interleaved: list[Scene] = []
    video_idx = 0
    for built in base:
        interleaved.append(built)
        if not isinstance(built, VideoScene):
            interleaved.append(
                build_scene(
                    _interleaved_video_cfg(video_files[video_idx]),
                    cfg,
                    api,
                    audio,
                    source,
                    is_ensemble=is_ensemble,
                    reu_available=reu_available,
                    sampler_available=sampler_available,
                )
            )
            video_idx = (video_idx + 1) % len(video_files)
    return interleaved


# The tuples live with the scene classes (scenes.scenes MediaFileMixin subclasses
# carry them as MEDIA_EXTS) and are re-exported here, the app layer's scene surface.
VIDEO_EXTS = _scenes.VIDEO_EXTS
SID_EXTS = _scenes.SID_EXTS
PICTURE_EXTS = _scenes.PICTURE_EXTS
PROGRAM_EXTS = _scenes.PROGRAM_EXTS
AUDIO_EXTS = _scenes.AUDIO_EXTS

# Default `file =` value for scenes that don't set one. The scene random-picks from
# the directory at each setup(), as it does for an explicit directory spec.
DEFAULT_VIDEO_DIR = "assets/videos"
DEFAULT_WAVEFORM_DIR = "assets/sids"
DEFAULT_SLIDESHOW_DIR = "assets/pictures"
DEFAULT_PROGRAM_DIR = "assets/programs"

# Blank is excluded (no video source); bitmap and char modes all accept a BGR frame.
SLIDESHOW_RANDOM_DISPLAYS = ("mhires", "hires", "hires_edges", "mcm", "dmcm", "petscii")


def _resolve_slideshow_display(spec: str | None) -> str:
    """Resolve a slideshow scene's `display` config value:

    * Unset (`None`) or the explicit value `"hires_edges"` (tuned for live
      webcam Canny-edge stylization, not stills) resolves to `"mhires"` —
      stills benefit most from per-cell color picking. Users wanting plain
      bitmap output can set `display = "hires"` explicitly.
    * `"random"` picks one of `SLIDESHOW_RANDOM_DISPLAYS` at random; this
      runs at every setup() so single-scene loops get fresh variety.
    * Any other value passes through unchanged.
    """
    if spec is None or spec == "hires_edges":
        return "mhires"
    if spec == "random":
        return random.choice(SLIDESHOW_RANDOM_DISPLAYS)
    return spec


def _gather_videos(directory: str) -> list[str]:
    """The interleave pool for `[playlist].videos_dir`.

    A thin wrapper over `resolve_file_spec` so one lister decides what counts
    as a media file in a directory. This used to be a second near-identical
    lister that filtered on the extension alone with no `isfile` guard, so a
    *directory* named `clips.mp4` became an interleaved video path that only
    failed once PyAV tried to open it — while the same entry under a scene's
    `file =` was filtered out.

    An absent or empty directory is the ordinary "nothing to interleave" case
    for every caller, so the resolve failure comes back as `[]` rather than
    propagating as a config error."""
    try:
        return resolve_file_spec(directory, VIDEO_EXTS, label="video")
    except ValueError:
        return []


_GLOB_CHARS = re.compile(r"[*?\[]")

# An absolute glob whose FIRST path segment is itself a pattern. Combined with a
# `**` anywhere in the entry that is a walk of every mounted volume, which
# `glob.glob(recursive=True)` will attempt inside one network-reachable validate
# request (`config_store` -> `session.validate_configs` -> `validate_scene_cfg`).
_ROOTED_GLOB = re.compile(r"^/+[*?\[]")


def missing_media(spec: str) -> list[str]:
    """The entries of a `file =` spec that name a local path which isn't there.

    :func:`resolve_file_spec` lets a literal path through unchecked on purpose
    — media can appear between load and playback, and a spec may legitimately
    name a file on another machine in an ensemble — so nothing notices until
    the scene builds, seconds into a run with the link open and the C64 already
    reset. A caller that would rather say so first asks here and *warns*;
    turning this into a refusal would break the two cases the pass-through
    exists for.

    URLs are skipped (not local), and so are globs and empty entries, which
    ``resolve_file_spec`` already fails loudly on."""
    out: list[str] = []
    for entry in split_file_spec(spec):
        if is_media_url(entry):
            continue
        expanded = paths.expand_user(entry)
        if _GLOB_CHARS.search(expanded):
            continue
        if not os.path.exists(expanded):
            out.append(entry)
    return out


def _expand_glob_entry(entry: str, extensions: tuple[str, ...], *, label: str) -> list[str]:
    """The glob branch of :func:`resolve_file_spec`."""
    if "**" in entry and _ROOTED_GLOB.match(entry):
        raise ValueError(
            f"{label}: refusing to expand {redact_media_spec(entry)!r} — a `**` "
            "pattern rooted at the filesystem root walks every mounted volume. "
            "Root the pattern at the directory the media is in."
        )
    # recursive=True only changes behavior for `**` segments.
    hits = [
        p
        for p in glob.glob(entry, recursive=True)
        if os.path.isfile(p) and p.lower().endswith(extensions)
    ]
    if not hits:
        raise ValueError(
            f"{label}: glob {redact_media_spec(entry)!r} matched no files with "
            f"extension {extensions}"
        )
    return hits


def _list_dir_entry(
    entry: str, extensions: tuple[str, ...], *, label: str, recurse: bool
) -> list[str]:
    """The directory branch of :func:`resolve_file_spec`."""
    if recurse:
        hits = [
            os.path.join(dirpath, f)
            for dirpath, _dirnames, filenames in os.walk(entry)
            for f in filenames
            if f.lower().endswith(extensions)
        ]
    else:
        hits = [
            os.path.join(entry, f)
            for f in os.listdir(entry)
            if os.path.isfile(os.path.join(entry, f)) and f.lower().endswith(extensions)
        ]
    if not hits:
        raise ValueError(
            f"{label}: directory {redact_media_spec(entry)!r} contains no files "
            f"with extension {extensions}"
        )
    return hits


def resolve_file_spec(
    spec: str,
    extensions: tuple[str, ...],
    *,
    label: str,
    recurse_default_sid_dir: bool = False,
) -> list[str]:
    """Resolve a comma-separated `file =` spec to a sorted, unique list of
    concrete file paths.

    :func:`split_file_spec` decides where one entry ends and the next begins,
    which is not a plain comma split — a URL may carry its own commas.

    Each entry is one of:
      * a literal file path — included as-is (extension-checked).
      * a directory path — every file inside whose extension is in
        `extensions` is included (non-recursive; mirrors `_gather_videos`).
        Exception: with `recurse_default_sid_dir=True` the default SID
        directory (`DEFAULT_WAVEFORM_DIR`, `assets/sids`) is walked
        recursively instead — an unpacked HVSC archive is a deep tree, and
        this is the directory the SID scenes fall back to when `file` is
        unset, so it should work out of the box. Any other directory (or a
        non-default entry mixed into the same spec) stays shallow; write
        `**/*.sid` explicitly for recursion elsewhere. It is an explicit
        keyword rather than a sniff at `label`, which is message text:
        keying the recursion to `label == "waveform"` meant a
        `generative`/`audio_source = "sid"` scene sharing the same default
        directory silently stayed shallow (and every real HVSC unpack has
        zero .sid files at the top level), and rewording an error message
        could switch HVSC discovery off.
      * a glob pattern (containing `*`, `?`, or `[`) — expanded via
        `glob.glob`; matches whose extension is in `extensions` are kept.
        A `**` segment recurses into subdirectories (e.g.
        `assets/sids/**/*.sid` finds a whole HVSC tree), matching zero or
        more directory levels.

    An existing path wins over glob interpretation for a **directory** as
    well as a file: `os.path.isdir` is tested before the glob branch, so a
    real directory named `Clips [2024]` (the yt-dlp `%(title)s [%(id)s]`
    convention, which produces such directories for playlist downloads) is
    listed instead of being read as a character class that matches nothing.

    Whitespace around commas is stripped. Empty entries (e.g. a trailing
    comma) are ignored. Raises ValueError when the spec resolves to zero
    files or when a literal-path entry has the wrong extension — the
    `label` (e.g. "video" / "waveform") is woven into the message so
    `validate_scene_cfg` surfaces an actionable error, with any credential in
    the entry redacted (see :func:`redact_media_spec`).

    Returns paths sorted lexically for stable test/log output. The
    *random* pick across the returned list is the caller's responsibility
    (done at scene setup so re-setup re-picks)."""
    if not spec:
        raise ValueError(f"{label}: file spec is empty")

    matches: set[str] = set()
    for entry in split_file_spec(spec):
        if is_media_url(entry):
            # A URL has no meaningful local extension and must not be globbed or
            # existence-checked; AVFileSource opens http(s) directly via PyAV.
            matches.add(entry)
            continue
        # A TOML file has no shell to expand a leading `~/...`, and glob/os.path treat `~` as
        # a literal directory name. URLs are kept off the path helpers entirely.
        entry = paths.expand_user(entry)
        if os.path.isfile(entry):
            # An existing file wins over glob interpretation: filenames with `[`/`]`/`*`/`?`
            # (e.g. YouTube-style `name [videoid].mp4`) would otherwise be read as patterns.
            if not entry.lower().endswith(extensions):
                raise ValueError(
                    f"{label}: {redact_media_spec(entry)!r} doesn't match expected "
                    f"extension {extensions}"
                )
            matches.add(entry)
        elif os.path.isdir(entry):
            matches.update(
                _list_dir_entry(
                    entry,
                    extensions,
                    label=label,
                    recurse=(
                        recurse_default_sid_dir
                        and os.path.normpath(entry) == os.path.normpath(DEFAULT_WAVEFORM_DIR)
                    ),
                )
            )
        elif _GLOB_CHARS.search(entry):
            matches.update(_expand_glob_entry(entry, extensions, label=label))
        else:
            # Don't require a literal path to exist yet — setup() reports a clear "file not
            # found". Extension mismatches are typos, not transient, so catch those now.
            if not entry.lower().endswith(extensions):
                raise ValueError(
                    f"{label}: {redact_media_spec(entry)!r} doesn't match expected "
                    f"extension {extensions}"
                )
            matches.add(entry)

    if not matches:
        raise ValueError(f"{label}: file spec {redact_media_spec(spec)!r} resolved to no files")
    return sorted(matches)
