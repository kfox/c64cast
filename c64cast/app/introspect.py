"""Introspection layer — the single rendering surface over config metadata.

Everything an author needs to know to write a config (what sections/scenes/
overlays exist, what options each takes, valid values, defaults, and which
overlay works on which display mode) is already declared in code:

  * `config.py` dataclass fields carry ``metadata={"help", "choices",
    "applies_to"}``.
  * Overlay classes carry ``HELP`` / ``PARAM_HELP`` plus the restriction
    attributes (``REQUIRES_PETSCII`` / ``REQUIRES_AUDIO`` /
    ``COMPATIBLE_MODES``) and typed ``__init__`` signatures.
  * Display-mode classes carry ``is_bitmapped`` / ``is_petscii_compatible``.

This module reads all of that into one model (`config_sections`,
`scene_types`, `overlay_docs`, `display_modes`, `compat_matrix`) and renders
the terminal views (`render_list_*`, `render_describe`, `render_compat`). The
JSON-schema generator in `schema.py` consumes the same model, so the editor
schema, the `--describe` output, and the matrix can never disagree with the
code.

Kept deliberately import-light: it imports `config` (no numpy) and the overlay
registry, but NOT `modes` (which pulls in cv2/numpy) — the display modes
are described by a small static table here, with `tests/test_introspect.py`
asserting that table stays in sync with the real `video/modes/` classes.
"""

from __future__ import annotations

import inspect
import re
import textwrap
import tomllib
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from c64cast.scenes import overlays as ovmod

from . import config as cfgmod
from . import paths as pathsmod

if TYPE_CHECKING:
    from c64cast.audio.dac_calibration_store import StoredSid


@dataclass(frozen=True)
class FieldDoc:
    name: str
    type: str
    default: object
    help: str
    choices: tuple[str, ...] = ()
    applies_to: tuple[str, ...] = ()
    # On-C64 menu hint: "live" = the running scene applies a change in place,
    # "rebuild" = the menu shows it read-only. Internal to the menu — never
    # emitted to the schema, the serializer or example.toml.
    apply: str = "rebuild"
    # The named set a field's *string* values are drawn from ("c64color" is the
    # sixteen palette entries by name); "" is free text. Not `choices`, because
    # these fields also accept an index and a picker would refuse it.
    vocabulary: str = ""


@dataclass(frozen=True)
class SectionDoc:
    name: str  # TOML section name, e.g. "ultimate64"
    help: str
    fields: tuple[FieldDoc, ...]
    #: Whether a running session's *reload* picks this section up, or it takes a
    #: restart. `FieldDoc.apply` answers the narrower question of whether a
    #: change lands without even a scene rebuild; this is the one a console has
    #: to answer at the moment somebody saves.
    reload: bool = False


@dataclass(frozen=True)
class ParamDoc:
    name: str
    type: str
    default: object  # `REQUIRED` sentinel when no default
    required: bool
    help: str


@dataclass(frozen=True)
class OverlayDoc:
    name: str
    help: str
    params: tuple[ParamDoc, ...]
    requires_petscii: bool
    requires_audio: bool
    compatible_modes: tuple[str, ...]
    supports_bitmap_text: bool
    irq_hook_modes: tuple[str, ...]


@dataclass(frozen=True)
class ModeDoc:
    name: str  # config `display` value, e.g. "hires_edges"
    runtime_name: str  # DisplayMode.name (what COMPATIBLE_MODES matches)
    is_bitmapped: bool
    is_petscii_compatible: bool
    help: str
    is_bitmap_text_compatible: bool = False


@dataclass(frozen=True)
class SceneTypeDoc:
    name: str
    help: str
    displays: tuple[str, ...]  # supported `display` values ("" = N/A / fixed)
    fields: tuple[FieldDoc, ...]
    # Which media_store.py kind(s) this type's `file =` field browses; empty for
    # a type with no `file =`. On the type and not on the field's `vocabulary`,
    # because the same field means videos here and .sid files there.
    media_kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveTargetDoc:
    """One live-tunable ``param`` target (a knob/pad binding for
    ``[midi_control].cc_map`` and the ``--midi-setup`` wizard's target picker).

    The single source of truth over the ``LIVE_PARAMS`` / ``LIVE_CHOICES`` class
    attributes scattered across ``effects`` / ``generators`` / ``voice_scope`` /
    ``modes`` — :func:`live_targets` collects them so the wizard and a drift test
    can't fall behind the registries."""

    target: str  # the cc_map "target" string, e.g. "mode.dither_strength"
    holder: str  # "mode" | "effect" | "source" | "scene"
    group: str  # picker section: "Color pipeline" | "Effect" | "Generator" | "Scope"
    kind: str  # "scalar" (LIVE_PARAMS) | "choice" (LIVE_CHOICES)
    lo: float | None = None  # scalar range low (informational; runtime uses the live holder's)
    hi: float | None = None  # scalar range high
    choices: tuple[str, ...] = ()  # choice values
    owners: tuple[str, ...] = ()  # which registered classes declare it (for display)
    # Mirrors `FieldDoc.vocabulary`: "c64color" tells a console to render
    # swatches instead of a <select>, "" every scalar and most choices.
    vocabulary: str = ""


@dataclass(frozen=True)
class MidiFieldDoc:
    """One key a ``cc_map`` entry takes beside its type, number and action."""

    name: str
    kind: str  # "int" | "number" | "choice" | "bool" | "target"
    help: str
    required: bool = False
    choices: tuple[object, ...] = ()
    lo: float | None = None
    hi: float | None = None
    default: object = None


@dataclass(frozen=True)
class MidiActionDoc:
    """One ``[midi_control].cc_map`` action: what it does, which message types
    may carry it, and the keys it takes."""

    name: str
    group: str  # picker section
    help: str
    types: tuple[str, ...]
    fields: tuple[MidiFieldDoc, ...]
    accepts_latching: bool  # on a cc entry
    hint: str = ""


@dataclass(frozen=True)
class MidiTypeDoc:
    """One kind of MIDI message a ``cc_map`` entry can match."""

    name: str
    help: str
    numbers: tuple[int, ...] = ()  # empty = 0..127
    number_names: tuple[str, ...] = ()


class _Required:
    def __repr__(self) -> str:
        return "<required>"


REQUIRED = _Required()


# TOML section name -> (dataclass, one-line section help). Mirrors the section
# list in config.load(); excludes [[scenes]] (see scene_types) and [ensemble].
_SECTIONS: tuple[tuple[str, type, str], ...] = (
    ("hardware", cfgmod.HardwareCfg, "Hardware backend selection."),
    ("teensyrom", cfgmod.TeensyromCfg, "TeensyROM+ backend connection."),
    ("ultimate64", cfgmod.Ultimate64Cfg, "Ultimate 64 target + transport."),
    ("video", cfgmod.VideoCfg, "Webcam input + experimental video paths."),
    ("audio", cfgmod.AudioCfg, "SID audio streaming."),
    ("vision", cfgmod.VisionCfg, "Webcam hand-gesture control (extra)."),
    ("interstitial", cfgmod.InterstitialCfg, "The 'UP NEXT' card shown between scenes."),
    ("playlist", cfgmod.PlaylistCfg, "Playlist behavior + video interleaving."),
    ("debug", cfgmod.DebugCfg, "Logging, heartbeat, profiling."),
    ("preview", cfgmod.PreviewCfg, "Local mirror window of the C64 display."),
    ("recording", cfgmod.RecordingCfg, "Record the rendered display to a file."),
    (
        "color",
        cfgmod.ColorCfg,
        "Global pre-quantize color shaping for mcm/mhires/petscii: static channel boost + hue corrections, plus per-source adaptive auto_fit (video/slideshow). Any field here is a show-wide default a scene's own [scenes.color] table may override — see `scene:` field `color` under --describe.",
    ),
    (
        "dsp",
        cfgmod.DSPCfg,
        "Host-side audio DSP before the 4-bit DAC: compressor/limiter, expander (replaces the hard gate), pre-emphasis, and mic AGC.",
    ),
    (
        "audio_features",
        cfgmod.AudioFeaturesCfg,
        "Analyzer that turns live audio input into reactive-visual features "
        "(level / bands / transients / tempo) for a generative scene with "
        "audio_source = 'mic' and reactive = true.",
    ),
    ("control", cfgmod.ControlPlaneCfg, "HTTP control plane (extra)."),
    (
        "web",
        cfgmod.WebCfg,
        "Web console host (--serve): a long-lived server that owns the hardware "
        "and starts/stops sessions on request (extra).",
    ),
    (
        "midi_control",
        cfgmod.MidiControlCfg,
        "MIDI CC control surface for live performance: scene jumps, style "
        "cycling, transport, live effect params (extra).",
    ),
    (
        "performance",
        cfgmod.PerformanceCfg,
        "Live-performance tempo/beat grid: follow an external MIDI clock or "
        "free-run at a static/tapped BPM (drives launch quantization + "
        "tempo-locked effects).",
    ),
    ("menu", cfgmod.MenuCfg, "On-C64 SPACE-key menu for live scene tweaks."),
    (
        "wled",
        cfgmod.WledCfg,
        "Two-directional WLED bridge: broadcast SID audio-sync out (Mode 3) and/or "
        "act as a virtual WLED device the app can control (Mode 1).",
    ),
)

# Display modes. `runtime_name` is DisplayMode.name (hires_edges and hires both
# build HiresDisplayMode whose name is "hires"). Sync-tested in tests.
_MODES: tuple[ModeDoc, ...] = (
    ModeDoc(
        "hires_edges",
        "hires",
        True,
        False,
        "320×200 bitmap, Canny edges (white on black). Default for live webcam.",
        is_bitmap_text_compatible=True,
    ),
    ModeDoc(
        "hires",
        "hires",
        True,
        False,
        "320×200 monochrome bitmap (luma-quantized per cell).",
        is_bitmap_text_compatible=True,
    ),
    ModeDoc(
        "mhires",
        "mhires",
        True,
        False,
        "160×200 4-color MCBM bitmap; per-cell palette (best for photos/video).",
        is_bitmap_text_compatible=True,
    ),
    ModeDoc(
        "kawari160",
        "kawari160",
        True,
        False,
        "160×200, any of the 16 colors at every pixel; needs a VIC-II Kawari on a TeensyROM+.",
    ),
    ModeDoc(
        "kawari320",
        "kawari320",
        True,
        False,
        "320×200, any of the 16 colors at every pixel; same hardware, half the frame rate.",
    ),
    ModeDoc("mcm", "mcm", False, False, "80×50 multicolor character mode (uploaded 2×2 charset)."),
    ModeDoc(
        "dmcm",
        "dmcm",
        True,
        False,
        "160×200 multicolor characters, the 256 of them redrawn every frame.",
    ),
    ModeDoc("petscii", "petscii", False, True, "40×25 PETSCII char mode (luma→glyph, hue→color)."),
    ModeDoc(
        "blank",
        "blank",
        False,
        True,
        "Solid char canvas with no video input — a base for overlays/title cards.",
    ),
)

# Scene type -> (help, supported `display` values). Mirrors validate_scene_cfg
# in config.py, which remains the authority. "" displays = the scene type fixes
# or ignores the display field.
_SCENE_TYPES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "webcam",
        "Live webcam feed stylized through a display mode.",
        (
            "hires_edges",
            "hires",
            "mhires",
            "mcm",
            "dmcm",
            "petscii",
            "blank",
            "kawari160",
            "kawari320",
        ),
    ),
    ("blank", "Empty canvas (no video) — a foundation for overlays.", ("blank", "hires_edges")),
    (
        "video",
        "Play a video file with synced audio until it ends.",
        (
            "mhires",
            "hires_edges",
            "hires",
            "mcm",
            "dmcm",
            "petscii",
            "blank",
            "kawari160",
            "kawari320",
        ),
    ),
    ("waveform", "3-voice SID oscilloscope playing a .sid file (bitmap-only).", ()),
    ("midi", "Live MIDI input → SID synth + 3-voice oscilloscope (bitmap-only).", ()),
    (
        "asid",
        "Play an incoming ASID MIDI stream on the real SID + 3-voice oscilloscope (bitmap-only).",
        (),
    ),
    (
        "slideshow",
        "Cycle through still images, each stylized through a display mode.",
        (
            "mhires",
            "hires",
            "hires_edges",
            "mcm",
            "dmcm",
            "petscii",
            "random",
            "kawari160",
            "kawari320",
        ),
    ),
    (
        "launcher",
        "Launch a native C64 program (.prg/.crt) and hand the "
        "machine over; idle timeout resets on player input.",
        (),
    ),
    (
        "generative",
        "Procedural video (plasma/tunnel/…) rendered to any display mode.",
        ("mhires", "hires", "hires_edges", "mcm", "dmcm", "petscii", "kawari160", "kawari320"),
    ),
    (
        "wled",
        "Virtual WLED LED matrix — receive a realtime pixel stream (DDP / WLED "
        "UDP from LedFx/xLights) and render it to any display mode.",
        ("mhires", "hires", "hires_edges", "mcm", "dmcm", "petscii", "kawari160", "kawari320"),
    ),
)

# Scene type -> media_store.py kind(s) its `file =` field browses. Keys must
# equal the `file` FieldDoc's own `applies_to` (config.py's SceneCfg.file) —
# tests/test_introspect.py pins the two together so they can't drift.
# `generative` gets both kinds because which one applies depends on its own
# `audio_source` field, not on anything scene_types() can see; offering both is
# harmless since the loader (not the picker) is what actually enforces the
# match.
_SCENE_MEDIA_KINDS: dict[str, tuple[str, ...]] = {
    "video": ("video",),
    "waveform": ("sid",),
    "slideshow": ("picture",),
    "launcher": ("program",),
    "generative": ("sid", "audio"),
}


def _field_docs(dc: type) -> list[FieldDoc]:
    """Build FieldDocs for a config dataclass, reading defaults off a fresh
    instance (so default_factory fields resolve to concrete values)."""
    blank = dc()
    out: list[FieldDoc] = []
    for f in fields(dc):
        md = f.metadata
        if md.get("internal"):
            # A non-config tracking field, never emitted to --describe, the
            # schema or the serialized TOML.
            continue
        out.append(
            FieldDoc(
                name=f.name,
                type=str(f.type),
                default=getattr(blank, f.name),
                help=md.get("help", ""),
                choices=tuple(md.get("choices", ())),
                applies_to=tuple(md.get("applies_to", ())),
                apply=md.get("apply", "rebuild"),
                vocabulary=md.get("vocabulary", ""),
            )
        )
    return out


def config_sections() -> list[SectionDoc]:
    return [
        SectionDoc(
            name=name,
            help=help_,
            fields=tuple(_field_docs(dc)),
            reload=name in cfgmod.RELOADABLE_SECTIONS,
        )
        for name, dc, help_ in _SECTIONS
    ]


def display_modes() -> list[ModeDoc]:
    return list(_MODES)


# Live-tune target holders in picker display order: a cc_map "holder" prefix
# (the string before the "." in a param target) and the section it lands in.
_LIVE_TARGET_GROUPS: tuple[tuple[str, str], ...] = (
    ("mode", "Color pipeline"),
    ("effect", "Effect"),
    ("source", "Generator"),
    ("scene", "Scope"),
)


def palette_swatches() -> list[dict[str, Any]]:
    """The sixteen C64 colors as ``{index, name, label, hex}``.

    ``name`` is the spelling a config should be written with and ``label`` the
    one to show; both round-trip through ``palette.resolve_color``. ``hex`` is
    read from the *live* table rather than the import-time constant, so a host that
    has matched the machine's own palette offers swatches in the colors that
    machine actually emits. Imported lazily — palette pulls in numpy/cv2, and
    the ``--describe`` path never asks for this."""
    from c64cast.video.palette import C64_COLOR_NAMES, C64_COLORS, C64_PALETTE_BGR

    write_names = {index: name for name, index in C64_COLORS.items()}
    out: list[dict[str, Any]] = []
    for index, label in enumerate(C64_COLOR_NAMES):
        blue, green, red = (int(c) for c in C64_PALETTE_BGR[index])
        out.append(
            {
                "index": index,
                "name": write_names[index],
                "label": label,
                "hex": f"#{red:02x}{green:02x}{blue:02x}",
            }
        )
    return out


def _iter_live_holders() -> list[tuple[str, str, type]]:
    """Yield ``(holder, owner_name, cls)`` for every class that declares a
    ``LIVE_PARAMS``/``LIVE_CHOICES`` live-tune surface. Imported lazily (modes /
    effects / generators / voice_scope pull in numpy/cv2) so this module stays
    import-light for the schema / --describe path, which never calls it."""
    from c64cast.scenes import effects, generators
    from c64cast.sid import voice_scope
    from c64cast.video import modes as modesmod

    out: list[tuple[str, str, type]] = []

    def _walk(cls: type) -> None:
        for sub in cls.__subclasses__():
            name = getattr(sub, "name", None)
            if isinstance(name, str) and name:
                out.append(("mode", name, sub))
            _walk(sub)

    _walk(modesmod.DisplayMode)
    for reg_name, cls in effects.REGISTRY.items():
        out.append(("effect", reg_name, cls))
    for reg_name, cls in generators.REGISTRY.items():
        out.append(("source", reg_name, cls))
    # The scope scenes (WaveformScene/MidiScene) mix in VoiceScopeRenderer, whose
    # LIVE_PARAMS live on the scene itself → the "scene." holder.
    out.append(("scene", "voice_scope", voice_scope.VoiceScopeRenderer))
    return out


# Choice targets whose values are C64 color names rather than a mode keyword,
# keyed by the bare param name. See `LiveTargetDoc.vocabulary`.
_LIVE_CHOICE_VOCAB: dict[str, str] = {"border": "c64color", "background": "c64color"}


def live_targets() -> list[LiveTargetDoc]:
    """Every live-tunable ``param`` target, deduped by ``holder.name`` and grouped
    for the ``--midi-setup`` target picker. Single source of truth over the
    ``LIVE_PARAMS`` (scalars) + ``LIVE_CHOICES`` (choices) class attributes on the
    effect / generator / mode / scope registries — a drift test pins this to those
    attrs (same spirit as the ``LIVE_CHOICES`` ↔ ``[color]`` metadata pin)."""
    group_of = dict(_LIVE_TARGET_GROUPS)
    # target -> accumulator: kind/range/choices from the first declarer, owners
    # unioned across every class declaring the same holder.name.
    acc: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for holder, owner, cls in _iter_live_holders():
        params: dict[str, tuple[float, float]] = getattr(cls, "LIVE_PARAMS", {}) or {}
        choices_map: dict[str, tuple[str, ...]] = getattr(cls, "LIVE_CHOICES", {}) or {}
        for pname, (lo, hi) in params.items():
            target = f"{holder}.{pname}"
            if target not in acc:
                acc[target] = {
                    "holder": holder,
                    "kind": "scalar",
                    "lo": float(lo),
                    "hi": float(hi),
                    "choices": (),
                    "owners": [],
                }
                order.append(target)
            acc[target]["owners"].append(owner)
        for pname, values in choices_map.items():
            target = f"{holder}.{pname}"
            if target not in acc:
                acc[target] = {
                    "holder": holder,
                    "kind": "choice",
                    "lo": None,
                    "hi": None,
                    "choices": tuple(values),
                    "owners": [],
                    "vocabulary": _LIVE_CHOICE_VOCAB.get(pname, ""),
                }
                order.append(target)
            acc[target]["owners"].append(owner)

    out: list[LiveTargetDoc] = []
    for target in order:
        a = acc[target]
        holder = str(a["holder"])
        out.append(
            LiveTargetDoc(
                target=target,
                holder=holder,
                group=group_of.get(holder, holder),
                kind=str(a["kind"]),
                lo=a["lo"],
                hi=a["hi"],
                choices=a["choices"],
                owners=tuple(dict.fromkeys(a["owners"])),  # dedup, preserve order
                vocabulary=str(a.get("vocabulary", "")),
            )
        )
    # Group order for the picker, then insertion order within a group.
    group_rank = {g: i for i, (_, g) in enumerate(_LIVE_TARGET_GROUPS)}
    out.sort(key=lambda t: group_rank.get(t.group, len(group_rank)))
    return out


def _scene_field_docs() -> list[FieldDoc]:
    return _field_docs(cfgmod.SceneCfg)


def scene_types() -> list[SceneTypeDoc]:
    """SceneCfg fields filtered per type via each field's `applies_to`
    metadata. A field with no `applies_to` applies to every scene type."""
    all_fields = _scene_field_docs()
    out: list[SceneTypeDoc] = []
    for name, help_, displays in _SCENE_TYPES:
        relevant = tuple(
            fd
            for fd in all_fields
            if fd.name == "type" or not fd.applies_to or name in fd.applies_to
        )
        out.append(
            SceneTypeDoc(
                name=name,
                help=help_,
                displays=displays,
                fields=relevant,
                media_kinds=_SCENE_MEDIA_KINDS.get(name, ()),
            )
        )
    return out


def scene_type_names() -> list[str]:
    return [name for name, _, _ in _SCENE_TYPES]


def _merged_param_help(cls: type) -> dict[str, str]:
    """Merge PARAM_HELP across the MRO so a subclass inherits shared
    parameter docs (e.g. CornerTextOverlay's corner/fg_color) and only needs
    to declare the params it adds. Most-derived wins."""
    merged: dict[str, str] = {}
    for klass in reversed(cls.__mro__):
        ph = klass.__dict__.get("PARAM_HELP")
        if isinstance(ph, dict):
            merged.update(ph)
    return merged


def _overlay_params(cls: type) -> list[ParamDoc]:
    help_map = _merged_param_help(cls)
    sig = inspect.signature(cls.__init__)
    out: list[ParamDoc] = []
    for pname, p in sig.parameters.items():
        if pname in ("self", "audio") or p.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        has_default = p.default is not inspect.Parameter.empty
        # With `from __future__ import annotations`, the annotation is a string.
        ann = p.annotation
        type_str = (
            ann
            if isinstance(ann, str)
            else (getattr(ann, "__name__", str(ann)) if ann is not inspect.Parameter.empty else "")
        )
        out.append(
            ParamDoc(
                name=pname,
                type=type_str,
                default=p.default if has_default else REQUIRED,
                required=not has_default,
                help=help_map.get(pname, ""),
            )
        )
    return out


def overlay_docs() -> list[OverlayDoc]:
    out: list[OverlayDoc] = []
    overlay_classes = ovmod.overlay_types()
    for name in sorted(overlay_classes):
        cls = overlay_classes[name]
        out.append(
            OverlayDoc(
                name=name,
                help=getattr(cls, "HELP", ""),
                params=tuple(_overlay_params(cls)),
                requires_petscii=bool(getattr(cls, "REQUIRES_PETSCII", False)),
                requires_audio=bool(getattr(cls, "REQUIRES_AUDIO", False)),
                compatible_modes=tuple(getattr(cls, "COMPATIBLE_MODES", ())),
                supports_bitmap_text=bool(getattr(cls, "SUPPORTS_BITMAP_TEXT", False)),
                irq_hook_modes=tuple(getattr(cls, "HOOKS_IRQ_ON_MODES", ())),
            )
        )
    return out


def overlay_names() -> list[str]:
    return ovmod.known_overlays()


def overlay_mode_ok(ov: OverlayDoc, mode: ModeDoc) -> tuple[bool, str]:
    """Mirror overlays.validate_for_scene against a ModeDoc. Returns
    (ok, reason-when-not-ok)."""
    if ov.requires_petscii:
        petscii_ok = mode.is_petscii_compatible
        bitmap_ok = ov.supports_bitmap_text and mode.is_bitmap_text_compatible
        if not (petscii_ok or bitmap_ok):
            if ov.supports_bitmap_text:
                return False, "needs a text-capable mode (petscii/blank/hires/mhires)"
            return False, "needs PETSCII-compatible mode (petscii/blank)"
    if ov.compatible_modes and mode.runtime_name not in ov.compatible_modes:
        allowed = "/".join(ov.compatible_modes)
        return False, f"only on {allowed}"
    return True, ""


def compat_matrix() -> tuple[list[ModeDoc], list[tuple[OverlayDoc, list[bool]]]]:
    """Return (modes, rows) where each row is (overlay, [ok per mode])."""
    modes = display_modes()
    rows = [(ov, [overlay_mode_ok(ov, m)[0] for m in modes]) for ov in overlay_docs()]
    return modes, rows


def _jsonable(val: object) -> object:
    """Coerce a default to something `json` can carry. Only two shapes need it:
    the ``REQUIRED`` sentinel, and the tuples/lists a list-valued field
    defaults to."""
    if val is REQUIRED:
        return None
    if isinstance(val, (tuple, list)):
        return [_jsonable(v) for v in val]
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


_MIDI_ACTION_HELP: dict[str, tuple[str, str]] = {
    "pause": ("Show", "Pause the show"),
    "resume": ("Show", "Resume the show"),
    "toggle_pause": ("Show", "Pause or resume the show"),
    "skip": ("Show", "Skip to the next scene"),
    "cycle_style": ("Show", "Step to the next display style"),
    "jump": ("Show", "Jump to a scene"),
    "param": ("Live parameters", "Change a parameter while the scene plays"),
    "fx_toggle": ("Live parameters", "Switch an effect layer on or off"),
    "transport.play_pause": ("Video", "Play or pause the video"),
    "transport.stop": ("Video", "Stop the video, or finish recording a loop"),
    "transport.loop_toggle": ("Video", "Mark loop start, then its end, then release it"),
    "transport.rw": ("Video", "Rewind the video"),
    "transport.ff": ("Video", "Fast-forward the video"),
    "transport.jog": ("Video", "Scrub through the video with a knob"),
    "transport.record": ("Video", "Start recording a loop"),
    "loop_slot": ("Video", "Recall a saved loop; with Stop held, save it"),
    "clip_launch": ("Performance", "Launch a clip on the beat"),
    "tempo_tap": ("Performance", "Tap the tempo"),
    "look_save": ("Performance", "Save the current look"),
    "look_recall": ("Performance", "Recall a saved look"),
    "osd.position": ("On-screen display", "Move the on-screen display; press twice to hide it"),
    "joystick": ("The C64's inputs", "Hold a joystick direction or button"),
    "mouse_button": ("The C64's inputs", "Hold a mouse button"),
    "mouse_move": ("The C64's inputs", "Move the mouse along one axis of an XY pad"),
}

_MIDI_TYPE_HELP = {
    "cc": "Control change: a knob, a fader or some buttons",
    "note": "Note: a key or a pad",
    "pc": "Program change",
    "mmc": "MMC: a transport button",
}

_MIDI_MMC_NAMES = {
    0x01: "Stop",
    0x02: "Play",
    0x04: "Fast-forward",
    0x05: "Rewind",
    0x06: "Record",
    0x09: "Pause",
}

_NEEDS_A_HOLD = (
    "Holding it to save or clear a loop needs a note or a momentary button, "
    "since the others never say they were let go."
)
_SCRUBS_WHILE_HELD = (
    "Runs while the control is held. From a latching button, a program change or MMC, "
    "one press starts it and the next stops it."
)
_MIDI_ACTION_HINTS = {
    "transport.rw": _SCRUBS_WHILE_HELD,
    "transport.ff": _SCRUBS_WHILE_HELD,
    "transport.stop": _NEEDS_A_HOLD,
    "transport.record": _NEEDS_A_HOLD,
    "clip_launch": (
        "A gate clip plays while the control is held. From a latching button, "
        "a program change or MMC, one press starts it and the next ends it."
    ),
    "joystick": "Reaches a program that a launcher scene is running.",
    "mouse_button": "Reaches a program that a launcher scene is running.",
    "mouse_move": "Reaches a program that a launcher scene is running.",
}


def _midi_action_fields() -> dict[str, tuple[MidiFieldDoc, ...]]:
    from c64cast.hw.machine_input import JOYSTICK_INPUTS, MOUSE_BUTTONS

    return {
        "jump": (MidiFieldDoc("scene", "int", "Scene, counting from 0", required=True, lo=0.0),),
        "param": (MidiFieldDoc("target", "target", "What the control changes", required=True),),
        "fx_toggle": (
            MidiFieldDoc("slot", "int", "Effect layer, counting from 0", required=True, lo=0.0),
        ),
        "transport.jog": (
            MidiFieldDoc(
                "mode",
                "choice",
                "rel for an endless encoder, abs for a knob that stops at both ends",
                choices=("rel", "abs"),
                default="rel",
            ),
        ),
        "loop_slot": (MidiFieldDoc("slot", "int", "Loop, counting from 1", required=True, lo=1.0),),
        "clip_launch": (
            MidiFieldDoc("slot", "int", "Clip, counting from 1", required=True, lo=1.0),
        ),
        "look_save": (MidiFieldDoc("slot", "int", "Look, counting from 1", required=True, lo=1.0),),
        "look_recall": (
            MidiFieldDoc("slot", "int", "Look, counting from 1", required=True, lo=1.0),
        ),
        "joystick": (
            MidiFieldDoc(
                "input", "choice", "Direction or button", required=True, choices=JOYSTICK_INPUTS
            ),
            MidiFieldDoc("port", "choice", "Control port", choices=(1, 2), default=2),
        ),
        "mouse_button": (
            MidiFieldDoc("input", "choice", "Button", required=True, choices=MOUSE_BUTTONS),
        ),
        "mouse_move": (
            MidiFieldDoc(
                "axis",
                "choice",
                "Axis of the pad",
                required=True,
                choices=cfgmod._MIDI_MOUSE_AXIS_CHOICES,
            ),
            MidiFieldDoc(
                "scale",
                "number",
                "Pointer movement for each step of the pad",
                lo=0.0,
                hi=cfgmod._MIDI_MOUSE_MAX_SCALE,
                default=cfgmod._MIDI_MOUSE_DEFAULT_SCALE,
            ),
            MidiFieldDoc("invert", "bool", "Reverse the direction", default=False),
        ),
    }


#: Actions that take fewer than every message type.
_MIDI_ACTION_TYPES: dict[str, tuple[str, ...]] = {
    "joystick": ("cc", "note"),
    "mouse_button": ("cc", "note"),
    "mouse_move": ("cc",),
}


def midi_actions() -> list[MidiActionDoc]:
    """Every action a ``cc_map`` entry can name, for a mapping form to offer.
    ``validate_midi_control_cfg`` decides what an entry may hold; a test builds
    entries from these docs and holds the two to each other."""
    fields_of = _midi_action_fields()
    docs = [
        MidiActionDoc(
            name=name,
            group=_MIDI_ACTION_HELP[name][0],
            help=_MIDI_ACTION_HELP[name][1],
            types=_MIDI_ACTION_TYPES.get(name, cfgmod._MIDI_CC_TYPE_CHOICES),
            fields=fields_of.get(name, ()),
            accepts_latching=name not in cfgmod._MIDI_NO_LATCHING_ACTION_CHOICES,
            hint=_MIDI_ACTION_HINTS.get(name, ""),
        )
        for name in cfgmod._MIDI_ACTION_CHOICES
    ]
    groups = list(dict.fromkeys(group for group, _ in _MIDI_ACTION_HELP.values()))
    return sorted(docs, key=lambda doc: groups.index(doc.group))


def midi_types() -> list[MidiTypeDoc]:
    commands = cfgmod._MIDI_MMC_COMMAND_CHOICES
    return [
        MidiTypeDoc(
            name=name,
            help=_MIDI_TYPE_HELP[name],
            numbers=commands if name == "mmc" else (),
            number_names=tuple(_MIDI_MMC_NAMES[c] for c in commands) if name == "mmc" else (),
        )
        for name in cfgmod._MIDI_CC_TYPE_CHOICES
    ]


def _doc_dict(doc: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(doc):
        val = getattr(doc, f.name)
        if isinstance(val, tuple) and val and is_dataclass(val[0]):
            out[f.name] = [_doc_dict(v) for v in val]
        else:
            out[f.name] = _jsonable(val)
    if isinstance(doc, FieldDoc):
        out["required"] = doc.default is REQUIRED
    return out


def as_dict() -> dict[str, Any]:
    """The whole introspection model as JSON-serializable data.

    The web console renders this rather than the committed JSON Schema because
    the schema deliberately drops the three things a UI needs most: ``apply``
    (does changing this take effect live, or does it need a rebuild?),
    ``applies_to`` (which scene types is this field even meaningful for), and
    ``vocabulary`` (what a free-text field's strings are drawn from). A plain
    ``dataclasses.asdict`` would carry them, but it would also emit the
    ``REQUIRED`` sentinel, which `json` can't encode.

    ``palette`` rides along for the same reason: a swatch picker over the C64
    colors needs the colors, and a browser deriving them from a copy of the
    palette would be a second one to keep in step."""

    return {
        "sections": [_doc_dict(s) for s in config_sections()],
        "scene_types": [_doc_dict(s) for s in scene_types()],
        "overlays": [_doc_dict(o) for o in overlay_docs()],
        "modes": [_doc_dict(m) for m in display_modes()],
        "live_targets": [_doc_dict(t) for t in live_targets()],
        "midi_actions": [_doc_dict(a) for a in midi_actions()],
        "midi_types": [_doc_dict(t) for t in midi_types()],
        "palette": palette_swatches(),
    }


def _fmt_default(val: object) -> str:
    if val is REQUIRED:
        return "(required)"
    return repr(val)


def render_list_scenes() -> str:
    lines = ['Scene types (use `type = "<name>"` in a [[scenes]] block):', ""]
    for sd in scene_types():
        lines.append(f"  {sd.name:<11} {sd.help}")
    lines.append("")
    lines.append(
        "Run `--describe scene:<name>` for options, "
        "`--describe section:<name>` for a config section."
    )
    return "\n".join(lines)


def render_list_overlays() -> str:
    lines = ['Overlays (attach via [[scenes.overlays]] with `type = "<name>"`):', ""]
    for od in overlay_docs():
        flags = []
        if od.requires_petscii:
            flags.append("text+bitmap" if od.supports_bitmap_text else "petscii")
        if od.requires_audio:
            flags.append("audio")
        if od.compatible_modes:
            flags.append("modes=" + "/".join(od.compatible_modes))
        tag = f"  [{', '.join(flags)}]" if flags else ""
        lines.append(f"  {od.name:<16} {od.help}{tag}")
    lines.append("")
    lines.append(
        "Run `--describe overlay:<name>` for options, `--compat` for the "
        "overlay × display-mode matrix."
    )
    return "\n".join(lines)


def render_list_modes() -> str:
    lines = ['Display modes (use `display = "<name>"`):', ""]
    for m in display_modes():
        kind = (
            "bitmap" if m.is_bitmapped else ("char/petscii" if m.is_petscii_compatible else "char")
        )
        lines.append(f"  {m.name:<12} ({kind:<12}) {m.help}")
    return "\n".join(lines)


def _render_fields(fds: list[FieldDoc] | tuple[FieldDoc, ...]) -> list[str]:
    lines: list[str] = []
    for fd in fds:
        lines.append(f"  {fd.name}  ({fd.type}, default {_fmt_default(fd.default)})")
        if fd.help:
            lines.append(f"      {fd.help}")
        if fd.choices:
            lines.append(f"      choices: {', '.join(fd.choices)}")
    return lines


def _render_section(sd: SectionDoc) -> str:
    lines = [f"[{sd.name}] — {sd.help}", ""]
    lines += _render_fields(sd.fields)
    return "\n".join(lines)


def _render_scene_type(sd: SceneTypeDoc) -> str:
    lines = [f"scene type {sd.name!r} — {sd.help}", ""]
    if sd.displays:
        lines.append(f"  supported display: {', '.join(sd.displays)}")
    else:
        lines.append("  display: fixed/ignored by this scene type")
    lines.append("")
    lines.append("  fields:")
    for line in _render_fields(sd.fields):
        lines.append("  " + line if line else line)
    return "\n".join(lines)


def _render_overlay(od: OverlayDoc) -> str:
    lines = [f"overlay {od.name!r} — {od.help}", ""]
    restr = []
    if od.requires_petscii:
        if od.supports_bitmap_text:
            restr.append("text overlay: renders on petscii/blank and bitmap (hires/mhires)")
        else:
            restr.append("requires a PETSCII-compatible scene (petscii/blank)")
    if od.requires_audio:
        restr.append("requires [audio].enabled")
    if od.compatible_modes:
        restr.append("only on display modes: " + ", ".join(od.compatible_modes))
    if od.irq_hook_modes:
        restr.append(
            "refused on display modes "
            + ", ".join(od.irq_hook_modes)
            + " while [audio].use_reu_pump is on (it takes the $0314 IRQ vector)"
        )
    if restr:
        for r in restr:
            lines.append(f"  ! {r}")
        lines.append("")
    lines.append("  options:")
    for p in od.params:
        lines.append(f"    {p.name}  ({p.type}, default {_fmt_default(p.default)})")
        if p.help:
            lines.append(f"        {p.help}")
    return "\n".join(lines)


def _render_mode(m: ModeDoc) -> str:
    kind = (
        "bitmap"
        if m.is_bitmapped
        else ("char (PETSCII-compatible)" if m.is_petscii_compatible else "char")
    )
    lines = [
        f"display mode {m.name!r} — {m.help}",
        "",
        f"  kind: {kind}",
        f"  PETSCII overlays: {'yes' if m.is_petscii_compatible else 'no'}",
        f"  bitmap text overlays: {'yes' if m.is_bitmap_text_compatible else 'no'}",
    ]
    return "\n".join(lines)


def render_describe(name: str) -> str:
    """Resolve `name` (optionally prefixed `section:` / `scene:` / `overlay:` /
    `mode:`) to one entity and render it. Lists candidates on ambiguity and a
    helpful error on no match."""
    kind, _, bare = name.partition(":") if ":" in name else ("", "", name)
    bare = bare.strip()

    sections = {s.name: s for s in config_sections()}
    scenes = {s.name: s for s in scene_types()}
    overlays_ = {o.name: o for o in overlay_docs()}
    modes = {m.name: m for m in display_modes()}

    if kind:
        table = {
            "section": (sections, _render_section),
            "scene": (scenes, _render_scene_type),
            "overlay": (overlays_, _render_overlay),
            "mode": (modes, _render_mode),
        }.get(kind)
        if table is None:
            return f"unknown describe prefix {kind!r} (use section:, scene:, overlay:, or mode:)"
        registry, renderer = table
        ent = registry.get(bare)
        if ent is None:
            avail = ", ".join(sorted(registry))
            return f"unknown {kind} {bare!r}. Available: {avail}"
        return renderer(ent)  # type: ignore[no-any-return]

    # Unprefixed: collect matches across all kinds.
    matches: list[tuple[str, object, object]] = []
    if bare in sections:
        matches.append(("section", sections[bare], _render_section))
    if bare in scenes:
        matches.append(("scene", scenes[bare], _render_scene_type))
    if bare in overlays_:
        matches.append(("overlay", overlays_[bare], _render_overlay))
    if bare in modes:
        matches.append(("mode", modes[bare], _render_mode))

    if not matches:
        return f"nothing named {bare!r}. Try --list-scenes, --list-overlays, or --list-modes."
    if len(matches) > 1:
        kinds = ", ".join(f"{k}:{bare}" for k, _, _ in matches)
        return (
            f"{bare!r} is ambiguous — matches {len(matches)} kinds. "
            f"Disambiguate with one of: {kinds}"
        )
    _, ent, renderer = matches[0]
    return renderer(ent)  # type: ignore[operator]


_SUMMARY_MAX = 150


def example_summary(path: Path, *, full: bool = False) -> str:
    """One-line summary of an example config, read from its own header: the
    leading comment paragraph (skipping the `#:schema` directive, stopping at
    the first blank comment line), first sentence only.

    The `Single-scene demo:` prefix nearly every file opens with is dropped —
    it is true of all but a handful and repeating it 45 times crowds out the
    part that differs. So are the `(see <upstream URL>)` citations the
    WLED-effect ports carry: provenance belongs in the file, not in an index.

    A fixed-width terminal listing also caps the sentence at about two lines
    (`_SUMMARY_MAX`) so the list stays scannable; `full=True` — for the book's
    example appendix, where the column wraps — keeps the whole sentence."""
    para: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("#:schema"):
                continue
            if not stripped.startswith("#"):
                break
            body = stripped[1:].strip()
            if not body:
                break
            para.append(body)
    text = re.sub(r"\s+", " ", " ".join(para))
    text = re.sub(r"\s*\(see [^)]*\)", "", text)
    # First sentence: a period only ends one when whitespace follows, which
    # spares `FX.cpp` and `docs/caveats.md` mid-sentence.
    if match := re.search(r"\.(?=\s)", text):
        text = text[: match.end()]
    text = re.sub(r"^Single-scene demo(?: of|:)\s*", "", text)
    # About two terminal lines, so the list stays scannable. The book's appendix
    # wraps its column and asks for the sentence in full instead.
    if not full and len(text) > _SUMMARY_MAX:
        text = text[:_SUMMARY_MAX].rsplit(" ", 1)[0] + " …"
    return text


def example_needs_media(path: Path) -> bool:
    """True when a *scene* in this example sources from `assets/` — the
    directory that ships empty (user media, unclear licensing), so the demo
    needs a file dropped in or its `file =` repointed before it will run.

    Only a scene's own `file` counts. An overlay's (the `logo` one) falls back
    to a drawn placeholder when the file is missing, so those demos run as
    shipped and must not be tagged."""
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    scenes = raw.get("scenes")
    if not isinstance(scenes, list):
        return False
    return any(
        isinstance(sc, dict)
        and isinstance(spec := sc.get("file"), str)
        and spec.startswith("assets/")
        for sc in scenes
    )


def _example_display_order(paths: list[Path]) -> list[Path]:
    """`hello` first (the documented first run), then the annotated reference,
    then everything else in `paths` order."""
    lead = ["hello", "c64cast.example"]
    ranked = {name: i for i, name in enumerate(lead)}
    return sorted(paths, key=lambda p: (ranked.get(pathsmod.example_name(p), len(lead)),))


def render_list_examples() -> str:
    """Render the packaged example configs — name, then the summary from each
    file's own header. Names are what `--config example:<name>` takes."""
    paths = _example_display_order(pathsmod.example_config_paths())
    names = [pathsmod.example_name(p) for p in paths]
    name_w = max((len(n) for n in names), default=8)
    lines = [
        "Example configs shipped with c64cast (each a runnable single-scene demo unless noted):",
        "",
    ]
    for path, name in zip(paths, names, strict=True):
        tag = " [needs your own media]" if example_needs_media(path) else ""
        summary = example_summary(path) + tag
        # Don't break on hyphens: several summaries carry upstream URLs.
        wrapped = textwrap.wrap(
            summary, width=max(40, 98 - name_w - 4), break_on_hyphens=False
        ) or [""]
        lines.append(f"  {name:<{name_w}}  {wrapped[0]}")
        lines += [" " * (name_w + 4) + cont for cont in wrapped[1:]]
    lines += [
        "",
        "Run one:   c64cast --config example:<name>",
        "Copy one:  c64cast --print-example <name> > c64cast.toml",
    ]
    return "\n".join(lines)


def _describe_sid(sid: StoredSid) -> str:
    where = "default" if sid.entry == "default" else f"socket {sid.entry}"
    text = f"{where}: {sid.detected}" if sid.detected else where
    return text if sid.playable else f"{text} (no usable table)"


def render_list_dac_calibrations() -> str:
    """Render the DAC calibrations stored under the data directory, each by
    the name ``--dac-calibration-profile`` takes to select it."""
    from c64cast.audio import dac_calibration_store

    cal_dir = pathsmod.calibration_dir()
    stored = dac_calibration_store.stored_calibrations()
    if not stored:
        return f"No DAC calibrations stored in {cal_dir}. Measure one with --calibrate-dac."
    name_w = max(len(c.name) for c in stored)
    backend_w = max(len(c.backend or "?") for c in stored)
    created_w = max(len(c.created or "?") for c in stored)
    lines = [f"DAC calibrations stored in {cal_dir}:", ""]
    for c in stored:
        sids = ", ".join(_describe_sid(s) for s in c.sids) or "not a calibration this version plays"
        lines.append(
            f"  {c.name:<{name_w}}  {c.backend or '?':<{backend_w}}  {c.created or '?':<{created_w}}  {sids}"
        )
    lines += ["", "Play with one:  c64cast --dac-calibration-profile <name> ..."]
    return "\n".join(lines)


def render_compat() -> str:
    """Render the overlay × display-mode compatibility matrix. A ✓ means the
    overlay attaches; a ·  is a gap. PETSCII-only overlays show up as a wall
    of gaps in the bitmap columns — that block is the parity worklist."""
    modes, rows = compat_matrix()
    name_w = max((len(ov.name) for ov, _ in rows), default=8)
    abbr = {
        "hires_edges": "h.edg",
        "hires": "hires",
        "mhires": "mhire",
        "kawari160": "ka160",
        "kawari320": "ka320",
        "mcm": "mcm",
        "dmcm": "dmcm",
        "petscii": "petsc",
        "blank": "blank",
    }
    col_w = 6
    header = " " * (name_w + 4) + "".join(f"{abbr.get(m.name, m.name):<{col_w}}" for m in modes)
    lines = ["Overlay × display-mode compatibility (✓ = works, · = unsupported):", "", header]
    for ov, oks in rows:
        cells = "".join(f"{'✓' if ok else '·':<{col_w}}" for ok in oks)
        lines.append(f"  {ov.name:<{name_w + 2}}{cells}")
    lines.append("")
    lines.append("Columns: " + ", ".join(f"{abbr.get(m.name, m.name)}={m.name}" for m in modes))
    if any(ov.requires_audio for ov, _ in rows):
        lines.append("Note: audio overlays additionally need [audio].enabled.")
    return "\n".join(lines)
