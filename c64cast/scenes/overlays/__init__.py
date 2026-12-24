"""Overlay framework.

An Overlay is a Scene decoration. The Playlist runs `setup()` after the
scene's setup, then `process_frame()` after each scene frame, and
`teardown()` before the scene's teardown. Multiple overlays stack in
declaration order — later overlays may obscure earlier ones in
overlapping cells.

Overlays write directly to fixed VIC/screen/color RAM addresses without
participating in the scene's delta-cache (they don't pass a region_id to
write_region). Restrictions are declared as class attributes and validated
at scene-build time in config.py.

See docs/architecture/scenes.md#overlays.
"""

from __future__ import annotations

import difflib
import inspect
import logging
import re
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from c64cast.hw.backend import C64Backend
    from c64cast.scenes.scenes import Scene
    from c64cast.video.modes import ComposeBuffers

log = logging.getLogger(__name__)

from c64cast.scenes.backgrounds import SC_DOT as SC_DOT  # noqa: E402
from c64cast.scenes.backgrounds import SC_FULL as SC_FULL  # noqa: E402
from c64cast.scenes.backgrounds import SC_GT as SC_GT  # noqa: E402
from c64cast.scenes.backgrounds import SC_HYPHEN as SC_HYPHEN  # noqa: E402
from c64cast.scenes.backgrounds import SC_SPACE as SC_SPACE  # noqa: E402
from c64cast.scenes.backgrounds import SC_STAR as SC_STAR  # noqa: E402

UNREPRESENTABLE = "?"

_TO_ASCII_LOOKALIKE = str.maketrans(
    {
        "\t": " ",
        "\n": " ",
        "\r": " ",
        " ": " ",
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "′": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "″": '"',
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "―": "-",
        "−": "-",
        "…": ".",
        "•": "*",
    }
)


def _printable_ascii(ch: str) -> str:
    """One printable ASCII character standing in for `ch`: a typographic
    lookalike, an accented letter's base letter, else the placeholder. One
    in, one out, so a caller's column arithmetic on `len(text)` holds."""
    ch = ch.translate(_TO_ASCII_LOOKALIKE)
    if " " <= ch <= "~":
        return ch
    base = unicodedata.normalize("NFD", ch)[0]
    return base if " " <= base <= "~" else UNREPRESENTABLE


def _ascii_screen_code(ch: str) -> int:
    code = ord(ch.upper())
    return code - 0x40 if 0x40 <= code <= 0x5F else code


def ascii_to_screen(text: str) -> bytes:
    """Convert text to C64 screen codes (uppercase character set), one code
    per character.

    PETSCII letters A-Z (0x40-0x5F) map to screen codes 0x00-0x1F; digits,
    punctuation and space pass through. Anything outside printable ASCII is
    folded to an ASCII lookalike or the `UNREPRESENTABLE` placeholder first."""
    return bytes(_ascii_screen_code(_printable_ascii(c)) for c in text)


def art_to_screen(text: str) -> bytes:
    """`ascii_to_screen`, except that U+0080-U+00FF are raw screen codes:
    the `logo` art format spells graphics glyphs that way (assets/logos/README.md)."""
    return bytes(ord(c) if 0x80 <= ord(c) <= 0xFF else ascii_to_screen(c)[0] for c in text)


class Overlay:
    """Base class for the scene decorations.

    The restriction attributes below are declared per subclass;
    :func:`validate_for_scene` checks the display-mode ones and
    :func:`build_overlay` the audio ones. docs/architecture/scenes.md#overlays
    says what each one buys.
    """

    name = "base"
    # Rendered by `--list-overlays` and `--describe`. PARAM_HELP is merged
    # across the MRO by the introspection layer, so a subclass documents only
    # the constructor params it adds.
    HELP: str = ""
    PARAM_HELP: dict[str, str] = {}
    # When True, the overlay paints PETSCII screen codes into $0400/$D800, which
    # only render right in the standard PETSCII display mode: MCM reads color
    # RAM bit 3 as "this cell is multicolor" and munges both glyph spacing and
    # color, and bitmap modes do not expose the character matrix at all.
    REQUIRES_PETSCII = False
    # When True, alongside REQUIRES_PETSCII: this text overlay folds its glyphs
    # through the TextSurface, so it renders on hires/mhires too. An overlay
    # whose paint is not a simple text row (spectrum bars) leaves it False.
    SUPPORTS_BITMAP_TEXT = False
    REQUIRES_AUDIO = False
    # When True, handed the audio object the scene plays through (the shared
    # AudioStreamer or the scene's own UltimateAudioSampler) as an `audio`
    # kwarg, None on a silent scene, but built either way — unlike
    # REQUIRES_AUDIO, which refuses a silent scene.
    WANTS_AUDIO = False
    # Whitelist of display-mode names; empty = no restriction. For an overlay
    # too custom to gate on the flags above.
    COMPATIBLE_MODES: tuple[str, ...] = ()
    # Display-mode names on which setup() points the $0314 IRQ vector at the
    # overlay's own handler and masks CIA #1. CIA #1 is the REU audio pump's
    # interrupt, so config validation refuses these modes while
    # [audio].use_reu_pump is on (scene_factory.reject_irq_hook_conflict).
    HOOKS_IRQ_ON_MODES: tuple[str, ...] = ()
    # When True, the overlay paints into the scene's buffers via compose() before
    # the scene pushes them, and the Playlist's process_frame() loop skips it,
    # because the scene already invoked compose() during its render path. That
    # is what keeps scene + overlays one composed frame, uploaded once.
    PAINTS_INTO_BUFFERS = False
    # Flipped by the scene's render loop when compose() raises; the Playlist
    # then skips the overlay's per-frame work until the scene's next setup rather
    # than logging every frame, and still runs its teardown.
    disabled: bool = False

    def setup(self, api: C64Backend, scene: Scene) -> None:
        pass

    def unfreeze(self, held_s: float) -> None:
        """The scene was held in place for `held_s`; an overlay timed from a
        moment of its own moves that moment on by as much."""

    def is_busy(self) -> bool:
        """Return True if this overlay is mid-operation and the Playlist
        should defer auto-advancing the scene (e.g. a long scrolling
        message that hasn't finished). Default False.

        The Playlist defers `scene.is_done = True` while any overlay
        reports busy; a CTRL skip still cuts through immediately.
        """
        return False

    def compose(self, buffers: ComposeBuffers, scene: Scene, t: float) -> None:
        """Mutate `buffers` ('screen' and 'color', each a uint8 numpy array
        of length 1000) in place to paint this overlay.

        Only called for overlays with PAINTS_INTO_BUFFERS = True, and only
        when the scene's display mode supports_compose. Default no-op."""

    def process_frame(self, api: C64Backend, scene: Scene, t: float) -> None:
        """Per-frame work that writes directly to the U64 via `api` —
        VIC register pokes, etc.

        Overlays that paint into screen/color RAM should use compose()
        instead (set PAINTS_INTO_BUFFERS = True). The Playlist skips
        process_frame() for those so they don't race the scene write."""

    def teardown(self, api: C64Backend, scene: Scene) -> None:
        pass

    def cycle_style(self, api: C64Backend, scene: Scene) -> str | None:
        """Rotate this overlay to its next visual style. Triggered by the
        SHIFT key (via the Playlist) at the same time as the scene's
        display_mode is cycled. Return the new style label, or None when
        the overlay has no cyclable styles. Default: no-op.

        Informational overlays (clock, weather, callsign, countdown,
        network) should leave this alone — their colors are functional.
        Decorative overlays (big_text, marquee, spectrum, etc.) override
        this to rotate through a curated color cycle."""
        return None


_REGISTRY: dict[str, type[Overlay]] = {}

_OverlayT = TypeVar("_OverlayT", bound=Overlay)


def register(name: str) -> Callable[[type[_OverlayT]], type[_OverlayT]]:
    """Class decorator that registers an Overlay subclass under a config name.

    Returns the class unchanged so the decorated symbol keeps its concrete
    subclass type, and a static analyzer sees each overlay's actual
    `__init__` parameters instead of the base class's.
    """

    def deco(cls: type[_OverlayT]) -> type[_OverlayT]:
        cls.name = name
        _REGISTRY[name] = cls
        return cls

    return deco


def known_overlays() -> list[str]:
    _load_all()
    return sorted(_REGISTRY)


def overlay_types() -> dict[str, type[Overlay]]:
    """Name → class for every registered overlay (submodules force-loaded).
    The public read surface over the registry — introspection renders
    --list-overlays / --describe / the reference appendix from this."""
    _load_all()
    return dict(_REGISTRY)


def paints_into_buffers(type_name: str) -> bool:
    """Whether the registered overlay folds into the scene's compose buffers
    (the text overlays: clock/marquee/logo/…). Used by config to keep
    [color].flicker_tolerance off on scenes that carry such overlays (see
    scene_factory.resolve_flicker_tolerance).
    Unknown types → False."""
    _load_all()
    cls = _REGISTRY.get(type_name)
    return bool(cls and cls.PAINTS_INTO_BUFFERS)


def build_overlay(cfg: dict[str, Any], audio) -> Overlay:
    """Construct an Overlay from a config dict.

    cfg must contain a 'type' key. All other keys are passed to the overlay
    class's constructor (which validates them). `audio` is the audio object
    the scene plays through (None for a silent scene — overlays that
    REQUIRES_AUDIO will reject)."""
    _load_all()
    if "type" not in cfg:
        raise ValueError(f"overlay config missing 'type': {cfg!r}")
    type_name = cfg["type"]
    cls = _REGISTRY.get(type_name)
    if cls is None:
        raise ValueError(
            f"unknown overlay type {type_name!r} (known: {', '.join(known_overlays())})"
        )
    if cls.REQUIRES_AUDIO and audio is None:
        raise ValueError(
            f"overlay {type_name!r} requires audio but audio is not enabled for its "
            "scene — set [audio].enabled = true in config, don't pass --no-audio, "
            "and attach it to a scene that plays sampled audio"
        )
    kwargs = {k: v for k, v in cfg.items() if k != "type"}
    # A WANTS_AUDIO overlay gets the kwarg too, possibly None; it copes.
    if cls.REQUIRES_AUDIO or cls.WANTS_AUDIO:
        if "audio" in kwargs:
            raise ValueError(
                f"overlay {type_name!r}: 'audio' is not a config key — the overlay "
                f"is handed its scene's audio. cfg={cfg!r}"
            )
        kwargs["audio"] = audio
    try:
        return cls(**kwargs)
    except TypeError as e:
        hint = _kwarg_suggestion(cls, str(e))
        raise ValueError(f"overlay {type_name!r}: {e}.{hint} cfg={cfg!r}") from e


_BAD_KWARG_RE = re.compile(r"unexpected keyword argument '([^']+)'")


def _kwarg_suggestion(cls: type[Overlay], err_msg: str) -> str:
    """Turn a `__init__() got an unexpected keyword argument 'x'` TypeError
    into a ` (did you mean 'y'?)` hint by fuzzy-matching the bad key against
    the overlay's actual constructor parameters. Returns "" when there's no
    close match (or the TypeError wasn't an unknown-kwarg one)."""
    m = _BAD_KWARG_RE.search(err_msg)
    if not m:
        return ""
    bad = m.group(1)
    try:
        params = [
            p for p in inspect.signature(cls.__init__).parameters if p not in ("self", "audio")
        ]
    except (TypeError, ValueError):
        return ""
    close = difflib.get_close_matches(bad, params, n=1)
    return f" (did you mean {close[0]!r}?)" if close else ""


def validate_for_scene(overlay: Overlay, display_mode) -> None:
    """Raise ValueError if `overlay` can't run on a scene with `display_mode`."""
    mode_name = getattr(display_mode, "name", "?")
    if overlay.REQUIRES_PETSCII:
        petscii_ok = getattr(display_mode, "is_petscii_compatible", False)
        bitmap_ok = getattr(overlay, "SUPPORTS_BITMAP_TEXT", False) and getattr(
            display_mode, "is_bitmap_text_compatible", False
        )
        if not (petscii_ok or bitmap_ok):
            where = (
                "display = 'petscii'/'blank' or a bitmap mode (hires/mhires)"
                if getattr(overlay, "SUPPORTS_BITMAP_TEXT", False)
                else "display = 'petscii' or 'blank'"
            )
            raise ValueError(
                f"overlay {overlay.name!r} paints text and only renders with "
                f"{where}, but this scene's display mode is {mode_name!r}. Change "
                "the scene to a compatible display mode or remove this overlay."
            )
    if overlay.COMPATIBLE_MODES and mode_name not in overlay.COMPATIBLE_MODES:
        modes = ", ".join(repr(m) for m in overlay.COMPATIBLE_MODES)
        raise ValueError(
            f"overlay {overlay.name!r} only renders on display modes "
            f"{{{modes}}}, but this scene's display mode is {mode_name!r}."
        )


_LOADED = False


def _load_all():
    """Import every overlay submodule once. The @register decorators populate
    the registry as a side effect."""
    global _LOADED
    if _LOADED:
        return
    # Imported here, not at package load, to avoid the import-time chain. A
    # module whose overlay needs an optional dep (obs_status → obsws-python)
    # checks for it inside __init__, so the import itself is always safe.
    from . import (  # noqa: F401
        big_text,
        callsign,
        clock,
        countdown,
        logo,
        marquee,
        network,
        obs_status,
        rss,
        scrolling_text,
        spectrum_bitmap,
        spectrum_petscii,
        weather,
    )

    _LOADED = True
