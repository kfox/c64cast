"""Configuration + environment diagnostics.

Collects every per-scene/per-overlay/per-orchestrator validation failure
across every system in the loaded config (instead of failing fast on the
first one), probes which optional install extras are importable, and
optionally pings each system's U64 to verify DMA-service reachability.
The `--doctor` CLI flag dispatches here and prints the resulting report.

The validation surface is shared with `scene_factory.build_scene` via
`scene_factory.validate_scene_cfg` — there is no parallel registry of probes.
Everything here only OBSERVES: the live REU/sampler auto-provisioning that
used to sit alongside the probes now lives in `hw_provision`, and the probes
import its `wants_reu`/`wants_sampler` predicates so the report and the
provisioner can't disagree about what a run needs.
"""

from __future__ import annotations

import dataclasses
import importlib.metadata
import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

from c64cast.hw import hw_provision
from c64cast.hw.c64 import (
    CIA_TIMER_LATCH_MAX,
    DEFAULT_DAC_SAMPLE_RATE,
    max_safe_sample_rate,
    min_sample_rate,
    nearest_latch,
    nmi_rate_safety,
)
from c64cast.sid import emusid_mixer

from .config import (
    ColorCfg,
    Config,
    ConfigError,
    LoadResult,
    SceneCfg,
    resolve_recording_path,
    scene_and_clip_cfgs,
    scene_color,
)
from .orchestrator import OrchestratorError
from .paths import expand_user
from .quickcast import YTDLP_JS_RUNTIMES
from .scene_factory import (
    auto_fit_shot_cfg_error,
    cell_strategy_cfg_error,
    color_match_cfg_error,
    dither_cfg_error,
    flicker_tolerance_cfg_error,
    hardware_palette_cfg_error,
    has_sid_scene,
    input_smoothing_cfg_error,
    motion_smoothing_cfg_error,
    resolve_cell_strategy,
    resolve_color_match,
    resolve_dither_method,
    resolve_scene_display,
    resolve_wled_broadcast,
    resolve_wled_listen,
    sharpen_cfg_error,
    split_file_spec,
    validate_control_cfg,
    validate_dac_bitmap_tempo_cfg,
    validate_dac_curve_cfg,
    validate_midi_control_cfg,
    validate_sampler_cfg,
    validate_scene_cfg,
    validate_sid_model_cfg,
    validate_wled_cfg,
)
from .upgrade import install_root

log = logging.getLogger(__name__)

Level = Literal["ok", "warn", "error"]


@dataclass(frozen=True)
class Diagnostic:
    level: Level
    category: str  # "scene" | "orchestrator" | "extras" | "connectivity"
    subject: str  # "<system>/<scene-name>" or "<extras-name>"
    message: str
    hint: str | None = None


# (extras_name, top-level module name, one-line description of what uses it).
# Keep in sync with [project.optional-dependencies] in pyproject.toml.
_EXTRAS: tuple[tuple[str, str, str], ...] = (
    ("mic", "sounddevice", "[audio] enabled, mic capture"),
    ("video", "av", "video scenes, video interleaving"),
    ("control", "fastapi", "[control] enabled HTTP plane"),
    ("obs", "obsws_python", "obs_status overlay"),
    ("midi", "mido", "midi scenes; [midi_control] live control"),
    ("logging", "rich", "colored log output"),
    ("vision", "mediapipe", "[vision] enabled gesture control"),
    (
        "camera",
        "cv2_enumerate_cameras",
        "[video].device by name/VID:PID; --list-devices detail; "
        "--calibrate-dac capture input without --audio-device",
    ),
    ("tr", "serial", "TeensyROM serial backend"),
    ("wizard", "questionary", "--init config wizard"),
    ("yt", "yt_dlp", "cast URL playback (YouTube et al.)"),
    ("wled", "zeroconf", "[wled].listen virtual WLED device"),
    # Probed on `websockets` rather than fastapi, which `control` already covers:
    # the state feed silently does nothing when uvicorn cannot upgrade.
    ("web", "websockets", "--serve web console host"),
)

# Hard dependencies (top-level module, what uses it), declared in
# [project].dependencies. A miss means the active interpreter is not the synced
# project env — a bare `python` outside .venv, or a partial sync.
_HARD_DEPS: tuple[tuple[str, str], ...] = (
    ("cv2", "opencv-python: video decode + palette quantize"),
    ("numpy", "array math everywhere"),
    ("lz4", "Kawari frames for the co-processor"),
    ("requests", "U64 REST transport"),
    ("urllib3", "bounded remote-overlay fetches (rss, weather)"),
    ("py65", "host-side SID emulator"),
)

# Repo root, for locating the project .venv and running `uv lock --check` from
# the right directory. `install_root()` is the one home for that expression;
# `cli._version_text` and `upgrade`'s install detection call it too.
_REPO_ROOT = install_root()


def _running_from_checkout() -> bool:
    """True when the package is being run out of its own source tree.

    For an installed package ``_REPO_ROOT`` is ``site-packages``, which
    has no ``pyproject.toml`` — so the dev-environment probes below (project
    .venv, uv.lock drift) have nothing to check and every answer they give is
    noise. Worse than noise, in the uv.lock case: ``uv lock --check`` exits
    nonzero for "no project found" exactly as it does for real drift, so an
    installed user was told their lockfile had drifted from a pyproject.toml
    they don't have.

    Same "a pyproject.toml here means a source checkout" test that
    :func:`paths.legacy_data_root` uses, kept local because ``paths`` is
    deliberately import-free at the bottom of the dependency graph.
    """
    return (_REPO_ROOT / "pyproject.toml").is_file()


def validate_load_result(
    loaded: LoadResult,
    *,
    probe_u64: bool = True,
    probe_environment: bool = True,
    probe_updates: bool = False,
) -> list[Diagnostic]:
    """Run every config + environment check and collect the results.

    `probe_environment=False` skips the installation-level checks (venv,
    hard deps, uv.lock, machine settings, data dirs, char ROM, extras) —
    real disk I/O that answers "is this machine set up right", not "is this
    config good to launch". Those facts don't change per config and don't
    change per click, so `config_store.validate_ref`'s pre-flight (run on
    every Start/Switch) skips them; `--doctor` still runs them every time.

    `probe_updates` is its own, separately-defaulted-off switch rather than
    folded into `probe_environment`: it is the one probe here that hits the
    network unconditionally (a PyPI query, not a U64), and it answers a
    question ("is a newer release out") that has nothing to do with whether
    *this* machine is set up right — so a caller that wants the offline
    installation checks doesn't have to also accept a network call to get
    them. Defaults to False so `config_store.validate_ref`'s pre-flight, and
    any other caller that doesn't ask for it, stays offline unchanged.

    Per-scene validation runs `validate_scene_cfg` inside try/except so a
    single broken scene doesn't hide the others. Cross-system orchestrator
    coverage (a conductor scene must have a same-name follower in every
    other system) is warn-level because the Playlist will fall back to the
    conductor's cfg — but that's rarely what the user actually wants.
    """
    out: list[Diagnostic] = []

    if probe_environment:
        out.extend(_probe_environment())
        out.extend(_probe_machine_settings())
        out.extend(_probe_data_dirs())
        out.extend(_probe_char_rom(loaded))
    if probe_updates:
        out.extend(_probe_updates())
    out.extend(_validate_unknown_keys(loaded))
    out.extend(_validate_schema_directive(loaded))
    out.extend(_validate_scenes(loaded))
    out.extend(_validate_audio_available(loaded))
    out.extend(_validate_audio_nmi_rate(loaded))
    out.extend(_validate_dac_curve_cfg(loaded))
    out.extend(_validate_sampler(loaded))
    out.extend(_validate_dac_bitmap_tempo(loaded))
    out.extend(_validate_sid_model(loaded))
    out.extend(_validate_dither(loaded))
    out.extend(_validate_color_match(loaded))
    out.extend(_validate_cell_strategy(loaded))
    out.extend(_validate_motion_smoothing(loaded))
    out.extend(_validate_hardware_palette(loaded))
    out.extend(_validate_clip_colors(loaded))
    out.extend(_validate_control(loaded))
    out.extend(_validate_midi_control(loaded))
    out.extend(_validate_wled(loaded))
    if not probe_u64:
        # The connectivity probe reports the same refusal when it builds the
        # backend, so only the offline run needs it said here.
        out.extend(_validate_network_password(loaded))
    if loaded.is_ensemble:
        out.extend(_validate_cross_system_orchestration(loaded))
        out.extend(_validate_ensemble_recording_paths(loaded))
        out.extend(_validate_ensemble_shared_dma_password(loaded))
    out.extend(_probe_extras())

    # dac_curve resolution depends on hardware identity, so a live per-system
    # answer from `_probe_connectivity` always wins over the offline guess. Only a
    # system with no live answer falls back to the hedged offline report.
    connectivity: list[Diagnostic] = []
    live_dac_names: frozenset[str] = frozenset()
    if probe_u64:
        connectivity = _probe_connectivity(loaded)
        live_dac_names = frozenset(
            d.subject[: -len(" (DAC calibration)")]
            for d in connectivity
            if d.subject.endswith(" (DAC calibration)")
        )
    out.extend(_validate_dac_curve_resolution(loaded, skip_names=live_dac_names))
    out.extend(connectivity)

    return out


def _probe_environment() -> list[Diagnostic]:
    """Catch the dev-environment failure that costs the most time: the active
    interpreter isn't the synced project env, so a hard dependency (cv2, …)
    won't import. Reports the c64cast version and the interpreter, asserts
    every hard dep imports, and best-effort checks uv.lock vs pyproject.toml.
    Offline; runs in every doctor invocation (including `--skip-probe`)."""
    out: list[Diagnostic] = []

    # `__version__` falls back to the uninstalled sentinel in a source checkout
    # that was never installed, which is spelled out rather than shown bare.
    from c64cast import UNINSTALLED_VERSION, __version__

    if __version__ == UNINSTALLED_VERSION:
        detail = f"{__version__} (not installed — running from a source checkout)"
    else:
        detail = __version__
    out.append(Diagnostic("ok", "environment", "c64cast version", detail))

    # Only a mismatch against an existing project .venv is worth flagging: an
    # installed package legitimately runs from some other prefix.
    venv = _REPO_ROOT / ".venv"
    if venv.exists():
        if Path(sys.prefix).resolve() == venv.resolve():
            out.append(
                Diagnostic("ok", "environment", "interpreter", f"project .venv ({sys.executable})")
            )
        else:
            out.append(
                Diagnostic(
                    "warn",
                    "environment",
                    "interpreter",
                    f"{sys.executable} is not the project .venv ({venv})",
                    hint=(
                        "Run via `uv run` / `make` (or let direnv+mise activate "
                        ".venv) so tools and the app use the synced project env."
                    ),
                )
            )
    else:
        out.append(Diagnostic("ok", "environment", "interpreter", sys.executable))

    for module, used_for in _HARD_DEPS:
        try:
            spec = importlib.util.find_spec(module)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            out.append(
                Diagnostic(
                    "error",
                    "environment",
                    module,
                    f"hard dependency not importable (used for: {used_for})",
                    hint="Env is out of sync — run `make sync` (uv sync --all-extras).",
                )
            )
        else:
            out.append(Diagnostic("ok", "environment", module, "importable"))

    out.extend(_probe_opencv_provider())

    if _running_from_checkout():
        out.extend(_probe_uv_lock())
    return out


def _probe_updates() -> list[Diagnostic]:
    """Best-effort PyPI check for a newer c64cast release. Reuses the
    ENVIRONMENT category so the row sits beside the `c64cast version` line it
    answers (:func:`_probe_environment`), rather than opening a category of
    its own for one row.

    Meaningless in a source checkout (there's no installed distribution to
    upgrade) — skip rather than query. Never `error`: a network hiccup here
    says nothing about whether the install itself is broken, so it can only
    ever `warn` (an update exists) or report `ok` (current, or the check
    itself couldn't run). See :func:`c64cast.app.upgrade.run_upgrade` for the
    command this Diagnostic's hint points at."""
    from c64cast import __version__

    from .upgrade import (
        detect_install,
        is_newer,
        latest_release,
        reinstall_command,
        running_python,
    )

    if _running_from_checkout():
        return [Diagnostic("ok", "environment", "update check", "skipped (source checkout)")]

    release = latest_release()
    if release is None:
        return [Diagnostic("ok", "environment", "update check", "skipped (could not reach PyPI)")]

    newer = is_newer(release.version, __version__)
    if newer is None:
        return [
            Diagnostic(
                "ok", "environment", "update check", f"could not compare to {release.version}"
            )
        ]
    needs = release.needs_python()
    if newer and needs is not None:
        return [
            Diagnostic(
                "warn",
                "environment",
                "update check",
                f"{release.version} is available but needs Python {needs} "
                f"(running {__version__} on Python {running_python()})",
                hint=reinstall_command(detect_install().kind, needs),
            )
        ]
    if newer:
        return [
            Diagnostic(
                "warn",
                "environment",
                "update check",
                f"{release.version} is available (running {__version__})",
                hint="c64cast --upgrade",
            )
        ]
    return [Diagnostic("ok", "environment", "update check", f"up to date ({__version__})")]


def _probe_opencv_provider() -> list[Diagnostic]:
    """Report which opencv build actually occupies the `cv2` namespace.

    Every opencv wheel — plain, contrib, headless — unpacks to the same
    `site-packages/cv2/`, and pip/uv let all of them install because they are
    different distributions. Only one set of files can survive, so a second
    one silently replaces the version this project pinned, and nothing in
    `uv.lock`, `uv pip list` or the dependency metadata says so. `[vision]`
    pulls mediapipe, which depends on opencv-contrib-python, so `[all]` is
    exactly where it happens.

    Reads cv2's own build stamp rather than the distribution metadata, because
    metadata reports what each wheel *claims* and the stamp reports what is
    actually on disk — which is the whole question here."""
    try:
        providers = sorted(importlib.metadata.packages_distributions().get("cv2", []))
    except Exception:  # metadata unreadable: nothing to say
        return []
    if not providers:
        return []

    build = ""
    flags: list[str] = []
    try:
        # By name, because cv2's stubs do not declare the `version` submodule even
        # though every wheel generates one.
        version_mod: Any = importlib.import_module("cv2.version")
        build = str(version_mod.opencv_version)
        flags = [
            label
            for label, on in (
                ("contrib", bool(version_mod.contrib)),
                ("headless", bool(version_mod.headless)),
            )
            if on
        ]
    except Exception:  # not importable — the hard-dep probe above says so
        pass
    effective = f"{build} [{', '.join(flags)}]" if flags else build

    if len(providers) > 1:
        installed = ", ".join(f"{d} {_dist_version(d)}" for d in providers)
        return [
            Diagnostic(
                "warn",
                "environment",
                "opencv",
                f"{len(providers)} opencv distributions share the `cv2` "
                f"namespace ({installed}); whichever installed last wins"
                + (f", and that is {effective}" if build else ""),
                hint=(
                    "Expected with the `vision` extra (mediapipe depends on "
                    "opencv-contrib-python) and harmless — contrib is a "
                    "superset. Install without `vision` if you need the "
                    "pinned opencv-python to be the one that loads."
                ),
            )
        ]

    if "headless" in flags:
        return [
            Diagnostic(
                "warn",
                "environment",
                "opencv",
                f"{providers[0]} {effective} — a headless build has no GUI, "
                "so [preview] cannot open a window ([recording] still works)",
                hint="Install a non-headless opencv wheel to get the preview window.",
            )
        ]

    detail = f"{providers[0]} {effective}" if build else providers[0]
    return [Diagnostic("ok", "environment", "opencv", detail)]


def _dist_version(dist: str) -> str:
    try:
        return importlib.metadata.version(dist)
    except Exception:
        return "?"


# uv exits 1 both for a drifted lockfile and for a resolution that failed
# (offline, a package missing from the cache), so only its error text tells
# the two apart.
_UV_LOCK_DRIFT_TEXT = "needs to be updated"


def _probe_uv_lock() -> list[Diagnostic]:
    """Best-effort `uv lock --check` — warns when uv.lock has drifted from
    pyproject.toml (CI installs `--frozen`, so drift breaks CI). Skips cleanly
    when the uv CLI isn't on PATH. Only called from a source checkout — see
    :func:`_running_from_checkout`."""
    if shutil.which("uv") is None:
        return [Diagnostic("ok", "environment", "uv.lock", "skipped (uv not on PATH)")]
    try:
        r = subprocess.run(
            ["uv", "lock", "--check"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return [Diagnostic("warn", "environment", "uv.lock", f"could not check ({e})")]
    if r.returncode == 0:
        return [Diagnostic("ok", "environment", "uv.lock", "up to date with pyproject.toml")]
    if _UV_LOCK_DRIFT_TEXT not in r.stderr:
        detail = r.stderr.strip().splitlines()[0] if r.stderr.strip() else f"exit {r.returncode}"
        return [Diagnostic("warn", "environment", "uv.lock", f"could not check ({detail})")]
    return [
        Diagnostic(
            "warn",
            "environment",
            "uv.lock",
            "out of date with pyproject.toml",
            hint="Run `uv lock`, then `make sync` (uv sync --all-extras).",
        )
    ]


def _probe_machine_settings() -> list[Diagnostic]:
    """Report the machine-settings file (:func:`paths.settings_path`): absent,
    present + which sections it sets, a parse failure, or a rejected
    ``[scenes]``/``[ensemble]`` section. Offline — part of the ENVIRONMENT
    section's one-stop "where everything lives" answer."""
    import tomllib

    from . import paths

    path = paths.settings_path()
    if not path.is_file():
        return [Diagnostic("ok", "environment", "machine settings", f"none ({path})")]
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        return [
            Diagnostic(
                "error",
                "environment",
                "machine settings",
                f"could not parse {path}: {e}",
                hint="Fix the TOML syntax, or move the file aside.",
            )
        ]
    banned = [s for s in ("scenes", "ensemble") if s in data]
    sections = sorted(s for s in data if s not in ("scenes", "ensemble"))
    detail = ", ".join(sections) if sections else "no recognized sections"
    out = [Diagnostic("ok", "environment", "machine settings", f"{path} — {detail}")]
    for b in banned:
        out.append(
            Diagnostic(
                "warn",
                "environment",
                "machine settings",
                f"[{b}] in {path} is ignored — machine settings hold "
                "cross-run defaults, not playlists",
            )
        )
    return out


def _probe_data_dirs() -> list[Diagnostic]:
    """Report the resolved data root (:func:`paths.data_root`) and controllers
    dir — the one-stop "where does everything live". There is no legacy-repo
    migration nudge here any more: stale files from the pre-canonical-data-dir
    layout are surfaced at use time instead — DAC calibration by
    ``dac_curve_resolve.resolve_dac_curve_for_backend`` (at curve resolution),
    orphaned presets by ``transport.warn_if_legacy_presets_orphaned`` (at
    preset-store load)."""
    from . import paths

    return [
        Diagnostic("ok", "environment", "data dir", str(paths.data_root())),
        Diagnostic("ok", "environment", "controllers dir", str(paths.controllers_dir())),
    ]


def _probe_char_rom(loaded: LoadResult) -> list[Diagnostic]:
    """Report the resolved character ROM and its verdict, or its absence, then
    each configured ``charset_path`` and the verdict on the file it names.

    Absence is a *warning*, not an error: c64cast still runs, it just draws C64
    text in a cv2-rendered ASCII font instead of the real thing — which is
    exactly the "the scrolling text looks bad" report this whole path exists to
    answer, and it is invisible unless someone says so out loud."""
    from c64cast.hw import char_rom

    redump = "Re-dump it with `c64cast --dump-char-rom`"
    installed = char_rom.resolve()
    configured = _configured_charsets(loaded)
    out: list[Diagnostic] = []
    if installed is None:
        whose = "text with no charset_path of its own" if configured else "C64 text"
        out.append(
            Diagnostic(
                "warn",
                "environment",
                "character ROM",
                f"not installed ({char_rom.installed_path()}) — {whose} renders "
                "in a built-in ASCII font, not the C64 one",
                hint=(
                    "Connect your C64 and run `c64cast --dump-char-rom` (a plain "
                    "run does it automatically), or `c64cast --install-char-rom PATH`."
                ),
            )
        )
    else:
        out.append(_char_rom_verdict("character ROM", installed, redump))
    for spec, users in configured.items():
        subject = f"character ROM ({', '.join(users)})"
        path = Path(expand_user(spec))
        if path.is_file():
            out.append(
                _char_rom_verdict(subject, path, "Point charset_path at a character ROM dump")
            )
            continue
        fallback = installed or "the built-in ASCII font"
        out.append(
            Diagnostic(
                "warn",
                "environment",
                subject,
                f"configured charset_path {spec} does not exist — falls back to {fallback}",
                hint="Fix the path, or remove it to use the installed character ROM.",
            )
        )
    return out


def _configured_charsets(loaded: LoadResult) -> dict[str, list[str]]:
    """Each distinct configured ``charset_path``, with where it is set."""
    out: dict[str, list[str]] = {}
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        if cfg.preview.charset_path:
            out.setdefault(cfg.preview.charset_path, []).append(f"{name} [preview]")
        for idx, s in enumerate(cfg.scenes):
            for ov in s.overlays:
                spec = ov.get("charset_path")
                if isinstance(spec, str) and spec:
                    label = s.name or f"{s.type}#{idx}"
                    out.setdefault(spec, []).append(f"{name}/{label} {ov.get('type')}")
    return out


def _char_rom_verdict(subject: str, path: Path, fix: str) -> Diagnostic:
    from c64cast.hw import char_rom

    try:
        result = char_rom.verify(path.read_bytes())
    except OSError as e:
        return Diagnostic(
            "error", "environment", subject, f"could not read {path}: {e}", hint=f"{fix}."
        )
    return Diagnostic(
        "ok" if result.ok else "error",
        "environment",
        subject,
        f"{path} — {result.describe()}",
        hint=None if result.ok else f"{fix} — this file is not a charset.",
    )


def _validate_unknown_keys(loaded: LoadResult) -> list[Diagnostic]:
    """Report every TOML key no dataclass field accepts as a warn-level row.

    These are collected during load (`config.UnknownKey`) rather than logged
    there, because a log line printed above the report is exactly where a
    misplaced key hides: it reads as preamble next to the formatted rows, and
    the run continues silently on defaults. Warn, not error — an ignored key
    still leaves a runnable config, and failing the whole report would make a
    stale key from an older schema unbootable."""
    out: list[Diagnostic] = []
    for rec in loaded.unknown_keys:
        # An empty `section` means `key` names an unrecognized *table* — a
        # whole misspelled or misplaced block, not one key inside a real one.
        where = f"[{rec.section}]" if rec.section else "file root"
        subject = f"{rec.source}: {where}" if rec.source else where
        what = "key" if rec.section else "table"
        out.append(
            Diagnostic(
                level="warn",
                category="config",
                subject=subject,
                message=f"unknown {what} {rec.key!r} — ignored, this setting has no effect",
                hint=rec.hint,
            )
        )
    return out


def _packaged_schema() -> Path:
    """This install's committed JSON Schema. Wrapped so both halves of the
    ``#:schema`` check reach it the same way, and so a test can point them at a
    fixture without also moving the example configs."""
    from . import paths

    return paths.packaged_schema_path()


def _schema_directive(path: str) -> str | None:
    """The ``#:schema`` value on line 1 of the config at `path`, or None when
    there isn't one (the directive is optional) or the file can't be read (the
    loader already failed louder than this check ever would)."""
    try:
        with open(path, encoding="utf-8") as f:
            first = f.readline()
    except OSError:
        return None
    return first[len("#:schema ") :].strip() or None if first.startswith("#:schema ") else None


def _validate_schema_directive(loaded: LoadResult) -> list[Diagnostic]:
    """Report a ``#:schema`` first line that no longer describes this install.

    The line is what gives a TOML-aware editor completion and typo flagging, and
    it is the one thing an upgrade can leave behind: a config pointing at a
    *snapshot* of the schema (a version-pinned URL, or a copy inside an install
    that has since moved) keeps checking against the c64cast the reader had when
    they wrote it. Nothing breaks — the loader never reads this line — which is
    exactly why it needs saying out loud: the symptom is an editor quietly
    underlining a setting that works, or offering one that doesn't.

    Diagnosis only, deliberately. ``config_store`` carries a file's own directive
    across a save rather than regenerating it, because a team's shared or
    hand-picked schema is a legitimate answer; so is a pin, for someone holding a
    config to an older release on purpose. This says what it sees and prints the
    line to paste, and leaves the file alone.

    A config with **no** directive gets no row: it's an optional line, and a
    report that names every config lacking one is advertising, not diagnosis."""
    # Read late (not at module import) so a test can patch either one.
    from c64cast import __version__

    from . import config_serialize

    out: list[Diagnostic] = []
    for path in loaded.paths:
        if path is None:
            continue
        value = _schema_directive(path)
        if value is None:
            continue

        subject = f"{os.path.basename(path)} line 1"
        want = config_serialize.schema_directive_for(path)
        hint = f"Replace line 1 with `#:schema {want}`, or run `c64cast --print-schema-path`."

        pinned = config_serialize.pinned_url_version(value)
        if pinned is not None and pinned != __version__:
            out.append(
                Diagnostic(
                    level="warn",
                    category="config",
                    subject=subject,
                    message=f"#:schema is pinned to v{pinned} — your editor checks this "
                    f"file against c64cast {pinned}, not the {__version__} you run",
                    hint=hint,
                )
            )
            continue
        if pinned is not None:
            out.append(
                Diagnostic(
                    level="ok",
                    category="config",
                    subject=subject,
                    message=f"#:schema pinned to v{pinned} (this version)",
                )
            )
            continue
        if value.startswith(("http://", "https://")):
            # A fork, mirror or team copy: nothing here can tell whether it is
            # right, so guessing would be noise.
            continue

        named = Path(os.path.join(os.path.dirname(os.path.abspath(path)), value))
        if named.name != _packaged_schema().name:
            # A hand-picked schema, not a stale pointer at ours.
            continue
        out.extend(_compare_named_schema(named, subject, hint))
    return out


def _compare_named_schema(named: Path, subject: str, hint: str) -> list[Diagnostic]:
    """Judge a ``#:schema`` line that names a copy of *our* schema by content
    rather than by location: any copy identical to the one this install
    generates is doing its job, whichever tree it sits in, and a copy that
    differs is describing a different c64cast whatever it is called."""
    mine = _packaged_schema()
    theirs: str | None
    try:
        theirs = named.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        theirs = None
    except OSError:
        return [
            Diagnostic(
                level="warn",
                category="config",
                subject=subject,
                message=f"#:schema names {named}, which isn't there — an install that "
                "moved, or an upgrade onto a new Python version",
                hint=hint,
            )
        ]
    if theirs != mine.read_text(encoding="utf-8"):
        return [
            Diagnostic(
                level="warn",
                category="config",
                subject=subject,
                message=f"#:schema names a schema that isn't the one this install "
                f"generates ({named}) — an editor will judge this file by it",
                hint=hint,
            )
        ]
    return [
        Diagnostic(
            level="ok",
            category="config",
            subject=subject,
            message="#:schema tracks this install",
        )
    ]


def _validate_scenes(loaded: LoadResult) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        for idx, s in enumerate(cfg.scenes):
            label = s.name or f"{s.type}#{idx}"
            subject = f"{name}/{label}"
            try:
                validate_scene_cfg(
                    s, cfg, audio_enabled=cfg.audio.enabled, is_ensemble=loaded.is_ensemble
                )
            except OrchestratorError as e:
                out.append(
                    Diagnostic(
                        level="error", category="orchestrator", subject=subject, message=str(e)
                    )
                )
            except ValueError as e:
                out.append(
                    Diagnostic(level="error", category="scene", subject=subject, message=str(e))
                )
            else:
                role = " (follower-only)" if s.follower_only else ""
                extra = ""
                if s.type == "asid":
                    extra = (
                        ", buffered ring player when the REU holds its ring"
                        if s.asid_buffered_player in ("auto", "on")
                        else ", coalesced flush"
                    )
                display = resolve_scene_display(s.display, s.type)
                out.append(
                    Diagnostic(
                        level="ok",
                        category="scene",
                        subject=subject,
                        message=f"{s.type}/{display}, {len(s.overlays)} overlay(s){role}{extra}",
                    )
                )
    return out


def _validate_audio_available(loaded: LoadResult) -> list[Diagnostic]:
    """A system with audio on refuses to start when sounddevice is missing
    (session.validate_configs), and audio is on by default — so a plain
    install without the `mic` extra fails every run unless this says so."""
    from c64cast.audio import audio

    if audio.AUDIO_AVAILABLE:
        return []
    return [
        Diagnostic(
            level="error",
            category="audio",
            subject=f"{name}/audio",
            message="audio is enabled but sounddevice is not installed — the run will not start",
            hint="Install the `mic` extra, or run with --no-audio / set [audio].enabled = false.",
        )
        for name, cfg in zip(loaded.names, loaded.cfgs, strict=True)
        if cfg.audio.enabled
    ]


def _sample_rate_hint(system: str, rate: int) -> str:
    """Remediation text for an unsafe `[audio].sample_rate`, derived from the
    shipped default and the per-standard bounds.

    Both numbers used to be spelled out here, and both went stale the moment
    the default moved (the hint still recommended 10500 long after 12000
    shipped). Deriving them means the advice cannot contradict the config.
    A rate refused for being too slow for the 16-bit timer (or not positive)
    gets told to go up, not down.
    """
    default_rate = DEFAULT_DAC_SAMPLE_RATE
    clears_both = all(nmi_rate_safety(std, default_rate)[0] == "ok" for std in ("NTSC", "PAL"))
    default_note = (
        f" Unset, it plays at {default_rate} Hz or lower, which clears both." if clears_both else ""
    )
    if rate <= 0 or nearest_latch(rate, system) > CIA_TIMER_LATCH_MAX:
        floor = min_sample_rate(system)
        return f"Raise [audio].sample_rate — min is ~{floor} Hz on {system}.{default_note}"
    ntsc, pal = max_safe_sample_rate("NTSC"), max_safe_sample_rate("PAL")
    return (
        f"Lower [audio].sample_rate — max safe is ~{ntsc} Hz on NTSC, "
        f"~{pal} Hz on PAL.{default_note}"
    )


def _validate_audio_nmi_rate(loaded: LoadResult) -> list[Diagnostic]:
    """Flag [audio].sample_rate values the $D418 NMI timer will not arm on each
    system's target standard (handler budget or 16-bit latch). Offline —
    pure cycle-budget math via c64.nmi_rate_safety, no hardware needed.

    An unresolved "auto" assumes NTSC here, matching `[ultimate64].system`'s
    own documented fallback and `hw_provision.resolve_system`'s convention —
    `c64.py`'s helpers reject "auto" outright rather than quietly picking PAL
    for it the way they used to. `_probe_system_mode` checks the rate again
    against the standard a live machine reports."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        system = "NTSC" if cfg.ultimate64.system.upper() == "AUTO" else cfg.ultimate64.system
        out.extend(_nmi_rate_diagnostics(name, cfg, system))
    return out


def _nmi_rate_diagnostics(name: str, cfg: Config, system: str) -> list[Diagnostic]:
    """The [audio].sample_rate rows for one system running on `system`."""
    if not cfg.audio.enabled:
        return []
    rate = DEFAULT_DAC_SAMPLE_RATE if cfg.audio.sample_rate is None else cfg.audio.sample_rate
    level, message = nmi_rate_safety(system, rate)
    if level != "ok":
        return [
            Diagnostic(
                level=level,
                category="audio",
                subject=f"{name}/sample_rate",
                message=message,
                hint=_sample_rate_hint(system, rate),
            )
        ]
    # Adaptive compensation raises the NMI rate over bus-halt loss, so it
    # needs latch headroom above the configured rate; too little and it cannot
    # fully cancel the video slowdown, acutely so on PAL's tighter clock.
    if cfg.audio.nmi_rate_adaptive:
        # Floored at zero: the load rule accepts a rate whose nearest latch is
        # the ceiling itself (up to ~12.86 kHz NTSC), past max_safe_sample_rate.
        headroom = max(0.0, max_safe_sample_rate(system) / rate - 1.0)
        if headroom < 0.03:
            return [
                Diagnostic(
                    level="warn",
                    category="audio",
                    subject=f"{name}/sample_rate",
                    message=(
                        f"nmi_rate_adaptive has only {headroom * 100:.1f}% NMI "
                        f"headroom at {rate} Hz on {system} — it can't fully "
                        f"compensate heavy-video slowdown."
                    ),
                    hint=(
                        f"Lower [audio].sample_rate (more headroom) — {system} "
                        f"max safe is ~{max_safe_sample_rate(system)} Hz."
                    ),
                )
            ]
    return []


def _validate_dac_curve_cfg(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unknown [audio].dac_curve name or the dac_curve + digi_boost
    conflict per system. Pure config validation — no hardware/calibration
    involved — so it always runs, live or offline. Delegates to
    scene_factory.validate_dac_curve_cfg. See _validate_dac_curve_resolution for
    the (hardware-identity-dependent) "resolves to X" reporting."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        try:
            validate_dac_curve_cfg(cfg)
        except ConfigError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="audio",
                    subject=f"{name}/dac_curve",
                    message=str(e),
                    hint="See [audio].dac_curve in the config reference / --describe section:audio.",
                )
            )
    return out


def _validate_sampler(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unusable [audio].sampler_* value per system. Offline —
    delegates to scene_factory.validate_sampler_cfg."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        try:
            validate_sampler_cfg(cfg)
        except ConfigError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="audio",
                    subject=f"{name}/sampler",
                    message=str(e),
                    hint="See [audio] in the config reference / --describe section:audio.",
                )
            )
    return out


def _validate_dac_curve_resolution(
    loaded: LoadResult, *, skip_names: frozenset[str] = frozenset()
) -> list[Diagnostic]:
    """Report how a system-aware [audio].dac_curve ("auto"/"calibrated")
    resolves, for every system NOT in `skip_names` (those already got a
    precise LIVE answer from _probe_dac_calibration_status — see
    validate_load_result — so re-reporting an offline guess for them would
    just be redundant and potentially contradictory).

    This is inherently best-effort: it resolves with no live backend
    (be=None), so on the Ultimate / a serial TeensyROM (no
    dac_calibration_profile override) it can only use the offline fallback
    key, not the live device identity (unique_id / USB serial) a real run
    would use — see dac_calibration_store.offline_key_is_authoritative. A miss
    against that fallback key doesn't prove no calibration applies, so when
    calibration files exist on disk for this backend that the fallback key
    can't confirm or rule out, the message/error is hedged rather than
    asserting a possibly-wrong resolution."""
    from c64cast.audio import dac_calibration_store, dac_curve_resolve

    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        if name in skip_names:
            continue
        try:
            validate_dac_curve_cfg(cfg)
        except ConfigError:
            continue  # already reported by _validate_dac_curve_cfg
        if not cfg.audio.enabled or cfg.audio.dac_curve not in ("auto", "calibrated"):
            continue
        authoritative = dac_calibration_store.offline_key_is_authoritative(cfg)
        try:
            resolved = dac_curve_resolve.resolve_dac_curve_for_backend(cfg)
            label = resolved.label
            if not authoritative and not label.startswith("calibrated:"):
                on_disk = dac_calibration_store.list_calibration_files(cfg.hardware.backend)
                if on_disk:
                    out.append(
                        Diagnostic(
                            level="ok",
                            category="audio",
                            subject=f"{name}/dac_curve",
                            message=(
                                f"{cfg.audio.dac_curve!r} resolves to {label!r} offline "
                                f"(no calibration for this pass's fallback identity key); "
                                f"{len(on_disk)} calibration file(s) on disk for this "
                                "backend, so a live connection may resolve differently."
                            ),
                            hint="Run `--doctor` without `--skip-probe` (or a normal "
                            "run) to check the live device identity.",
                        )
                    )
                    continue
            out.append(
                Diagnostic(
                    level="ok",
                    category="audio",
                    subject=f"{name}/dac_curve",
                    message=f"{cfg.audio.dac_curve!r} resolves to {label!r} on this system.",
                )
            )
        except ValueError as e:
            if not authoritative:
                on_disk = dac_calibration_store.list_calibration_files(cfg.hardware.backend)
                if on_disk:
                    out.append(
                        Diagnostic(
                            level="warn",
                            category="audio",
                            subject=f"{name}/dac_curve",
                            message=(
                                f"no calibration for this pass's offline fallback "
                                f"identity key, but {len(on_disk)} calibration file(s) "
                                "exist on disk for this backend — cannot confirm "
                                "offline whether one applies to this device."
                            ),
                            hint="Run `--doctor` without `--skip-probe` (or a normal "
                            "run) to check the live device identity.",
                        )
                    )
                    continue
            out.append(
                Diagnostic(
                    level="error",
                    category="audio",
                    subject=f"{name}/dac_curve",
                    message=str(e),
                    hint="Run `c64cast -u <target> --calibrate-dac`, or set dac_curve = 'auto'.",
                )
            )
    return out


def _validate_dac_bitmap_tempo(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an out-of-range [audio].dac_bitmap_tempo_* fraction per system.
    Offline — delegates to scene_factory.validate_dac_bitmap_tempo_cfg."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        try:
            validate_dac_bitmap_tempo_cfg(cfg)
        except ConfigError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="audio",
                    subject=f"{name}/dac_bitmap_tempo",
                    message=str(e),
                    hint="Measure with scripts/diags/mhires_tempo_clock_ab.py, or set to 1.0 (off).",
                )
            )
    return out


def _dither_checked_per_scene(s: SceneCfg) -> bool:
    return s.type in ("webcam", "video", "slideshow", "generative")


def _color_match_checked_per_scene(s: SceneCfg) -> bool:
    return resolve_scene_display(s.display, s.type) not in ("blank", "hires_edges")


def _percell_checked_per_scene(s: SceneCfg) -> bool:
    return resolve_scene_display(s.display, s.type) == "mhires" and s.palette_mode == "percell"


def _flicker_checked_per_scene(s: SceneCfg, cfg: Config) -> bool:
    """Whether the scene's display build reports its flicker_tolerance, which it
    names under [color]'s label. A build that forces host DMA never resolves it."""
    return _scene_reports(s, cfg, flicker_tolerance_cfg_error("[color]", scene_color(cfg, s)))


_OVERRIDE_COLOR_CHECKS: tuple[
    tuple[Callable[[str, ColorCfg], str | None], Callable[[SceneCfg, Config], bool]], ...
] = (
    (dither_cfg_error, lambda s, _cfg: _dither_checked_per_scene(s)),
    (color_match_cfg_error, lambda s, _cfg: _color_match_checked_per_scene(s)),
    (cell_strategy_cfg_error, lambda s, _cfg: _percell_checked_per_scene(s)),
    (motion_smoothing_cfg_error, lambda s, _cfg: _percell_checked_per_scene(s)),
    (flicker_tolerance_cfg_error, _flicker_checked_per_scene),
    (auto_fit_shot_cfg_error, lambda _s, _cfg: False),
    (input_smoothing_cfg_error, lambda _s, _cfg: False),
    (sharpen_cfg_error, lambda _s, _cfg: False),
)


def _scene_reports(s: SceneCfg, cfg: Config, message: str | None) -> bool:
    """Whether `_validate_scenes` reports `message` against scene `s`."""
    try:
        validate_scene_cfg(s, cfg, audio_enabled=cfg.audio.enabled)
    except (OrchestratorError, ValueError) as e:
        return str(e) == message
    return False


def _a_scene_reports(cfg: Config, message: str) -> bool:
    """Whether `_validate_scenes` reports `message` against one of `cfg`'s scenes."""
    return any(_scene_reports(s, cfg, message) for s in cfg.scenes)


def _validate_clip_colors(loaded: LoadResult) -> list[Diagnostic]:
    """Flag a bad color value a run refuses at startup (scene_factory's
    per-system validators read every section through `effective_colors`) that
    no per-scene check above reaches: [color].flicker_tolerance, a
    `[[performance.clips]]` override, and a `[[scenes]]` override on a scene
    whose per-scene check skips it. A value inherited from a bad [color] is
    left to the [color] report, and a bad [color].flicker_tolerance to the
    scene report that already names it. An override that does not resolve is reported
    by `_validate_scenes` or `_validate_hardware_palette`."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        for global_check in (
            flicker_tolerance_cfg_error,
            auto_fit_shot_cfg_error,
            input_smoothing_cfg_error,
            sharpen_cfg_error,
        ):
            err = global_check("[color]", cfg.color)
            if err and not _a_scene_reports(cfg, err):
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=f"{name}/{err.split(' ', 1)[0].removeprefix('[color].')}",
                        message=err,
                        hint="See --describe section:color.",
                    )
                )
        for i, (owner, s) in enumerate(scene_and_clip_cfgs(cfg)):
            if not s.color:
                continue
            try:
                color = scene_color(cfg, s)
            except ValueError:
                continue
            is_scene = i < len(cfg.scenes)
            for check, checked_per_scene in _OVERRIDE_COLOR_CHECKS:
                err = check(f"{owner}.color", color)
                if not err or err == check(f"{owner}.color", cfg.color):
                    continue
                if not (is_scene and checked_per_scene(s, cfg)):
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=f"{name}/{owner}.color",
                            message=err,
                            hint="See --describe section:color.",
                        )
                    )
    return out


def _validate_hardware_palette(loaded: LoadResult) -> list[Diagnostic]:
    """Flag a bad [color].hardware_palette per system: an unknown value, or
    `"source"` alongside force_palette or flicker_tolerance, on [color], a
    scene's override or a clip's. Offline — the same per-section check as
    scene_factory.validate_hardware_palette_cfg, applied to every section so
    one refusal does not hide the next. A scene override that does not resolve
    is reported by `_validate_scenes`; a clip's, which no other check reaches,
    is reported here under its own subject."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        sections: list[tuple[str, ColorCfg]] = [("[color]", cfg.color)]
        for i, (owner, s) in enumerate(scene_and_clip_cfgs(cfg)):
            if not s.color:
                continue
            try:
                sections.append((f"{owner}.color", scene_color(cfg, s)))
            except ValueError as e:
                if i >= len(cfg.scenes):
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=f"{name}/{owner}.color",
                            message=f"{owner}.color: {e}",
                        )
                    )
                continue
        for label, color in sections:
            err = hardware_palette_cfg_error(label, color)
            if err:
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=f"{name}/hardware_palette",
                        message=err,
                        hint="See [color].hardware_palette in the config reference / "
                        "--describe section:color.",
                    )
                )
    return out


def _validate_sid_model(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unknown [ultimate64].sid_model value per system. Offline —
    delegates to scene_factory.validate_sid_model_cfg."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        try:
            validate_sid_model_cfg(cfg)
        except ConfigError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="audio",
                    subject=f"{name}/sid_model",
                    message=str(e),
                    hint="See [ultimate64].sid_model in the config reference / "
                    "--describe section:ultimate64.",
                )
            )
    return out


_DITHER_HINT = "See [color].dither in the config reference / --describe section:color."


def _validate_dither(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unknown [color].dither name / out-of-range dither_strength on
    [color] and on every scene's own [scenes.color] override, and report how
    "auto" resolves per scene (see scene_factory.resolve_dither_method).

    Each scene is checked independently (rather than one whole-config
    validate_dither_cfg call) so a bad override on one scene reports an error
    for that scene alone, instead of also swallowing the resolution report for
    every other scene in the same system. Offline — delegates the actual
    check to scene_factory.dither_cfg_error."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        err = dither_cfg_error("[color]", cfg.color)
        if err:
            out.append(
                Diagnostic(
                    level="error",
                    category="color",
                    subject=f"{name}/dither",
                    message=err,
                    hint=_DITHER_HINT,
                )
            )
        for i, s in enumerate(cfg.scenes):
            if not _dither_checked_per_scene(s):
                continue
            subject = f"{name}/{s.name or s.type}/dither"
            try:
                color = scene_color(cfg, s)
            except ValueError as e:
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=subject,
                        message=str(e),
                        hint=_DITHER_HINT,
                    )
                )
                continue
            if s.color:
                scene_err = dither_cfg_error(f"[[scenes]][{i}].color", color)
                if scene_err:
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=subject,
                            message=scene_err,
                            hint=_DITHER_HINT,
                        )
                    )
                    continue
            if color.dither != "auto":
                continue
            display = resolve_scene_display(s.display, s.type)
            resolved = resolve_dither_method(color.dither, s.type, display)
            override_note = " (per-scene [scenes.color] override)" if "dither" in s.color else ""
            out.append(
                Diagnostic(
                    level="ok",
                    category="color",
                    subject=subject,
                    message=(
                        f"'auto' resolves to {resolved!r} for this {s.type} scene "
                        f"(strength {color.dither_strength}){override_note}."
                    ),
                )
            )
    return out


_COLOR_MATCH_HINT = "See [color].color_match in the config reference / --describe section:color."


def _validate_color_match(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unknown [color].color_match value on [color] and on every
    scene's own [scenes.color] override, and report how "auto" resolves per
    scene's display mode (see scene_factory.resolve_color_match).

    Each scene is checked independently — see `_validate_dither` for why.
    Offline — delegates the actual check to scene_factory.color_match_cfg_error."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        err = color_match_cfg_error("[color]", cfg.color)
        if err:
            out.append(
                Diagnostic(
                    level="error",
                    category="color",
                    subject=f"{name}/color_match",
                    message=err,
                    hint=_COLOR_MATCH_HINT,
                )
            )
        for i, s in enumerate(cfg.scenes):
            display = resolve_scene_display(s.display, s.type)
            if not _color_match_checked_per_scene(s):
                continue  # these pick no colors — color_match is a no-op
            subject = f"{name}/{s.name or s.type}/color_match"
            try:
                color = scene_color(cfg, s)
            except ValueError as e:
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=subject,
                        message=str(e),
                        hint=_COLOR_MATCH_HINT,
                    )
                )
                continue
            if s.color:
                scene_err = color_match_cfg_error(f"[[scenes]][{i}].color", color)
                if scene_err:
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=subject,
                            message=scene_err,
                            hint=_COLOR_MATCH_HINT,
                        )
                    )
                    continue
            if color.color_match != "auto":
                continue
            resolved = "perceptual" if resolve_color_match(color.color_match, display) else "rgb"
            override_note = (
                " (per-scene [scenes.color] override)" if "color_match" in s.color else ""
            )
            out.append(
                Diagnostic(
                    level="ok",
                    category="color",
                    subject=subject,
                    message=f"'auto' resolves to {resolved!r} for this {display} scene"
                    f"{override_note}.",
                )
            )
    return out


_CELL_STRATEGY_HINT = (
    "See [color].cell_strategy in the config reference / --describe section:color."
)


def _validate_cell_strategy(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unknown [color].cell_strategy value on [color] and on every
    scene's own [scenes.color] override, and report how "auto" resolves per
    scene (see scene_factory.resolve_cell_strategy). The knob only affects mhires
    with palette_mode=percell, so the resolution report is scoped to those
    scenes.

    Each scene is checked independently — see `_validate_dither` for why.
    Offline — delegates the actual check to scene_factory.cell_strategy_cfg_error."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        err = cell_strategy_cfg_error("[color]", cfg.color)
        if err:
            out.append(
                Diagnostic(
                    level="error",
                    category="color",
                    subject=f"{name}/cell_strategy",
                    message=err,
                    hint=_CELL_STRATEGY_HINT,
                )
            )
        for i, s in enumerate(cfg.scenes):
            if not _percell_checked_per_scene(s):
                continue  # cell_strategy only affects mhires percell
            subject = f"{name}/{s.name or s.type}/cell_strategy"
            try:
                color = scene_color(cfg, s)
            except ValueError as e:
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=subject,
                        message=str(e),
                        hint=_CELL_STRATEGY_HINT,
                    )
                )
                continue
            if s.color:
                scene_err = cell_strategy_cfg_error(f"[[scenes]][{i}].color", color)
                if scene_err:
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=subject,
                            message=scene_err,
                            hint=_CELL_STRATEGY_HINT,
                        )
                    )
                    continue
            if color.cell_strategy != "auto":
                continue
            resolved = resolve_cell_strategy(color.cell_strategy, s.type)
            override_note = (
                " (per-scene [scenes.color] override)" if "cell_strategy" in s.color else ""
            )
            out.append(
                Diagnostic(
                    level="ok",
                    category="color",
                    subject=subject,
                    message=f"'auto' resolves to {resolved!r} for this {s.type} scene"
                    f"{override_note}.",
                )
            )
    return out


_MOTION_SMOOTHING_HINT = (
    "See [color].motion_smoothing in the config reference / --describe section:color."
)


def _validate_motion_smoothing(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an out-of-range [color].motion_smoothing on [color] and on every
    scene's own [scenes.color] override, and note it on the mhires percell
    scenes it affects.

    Each scene is checked independently — see `_validate_dither` for why.
    Offline — delegates the actual check to scene_factory.motion_smoothing_cfg_error."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        err = motion_smoothing_cfg_error("[color]", cfg.color)
        if err:
            out.append(
                Diagnostic(
                    level="error",
                    category="color",
                    subject=f"{name}/motion_smoothing",
                    message=err,
                    hint=_MOTION_SMOOTHING_HINT,
                )
            )
        for i, s in enumerate(cfg.scenes):
            if not _percell_checked_per_scene(s):
                continue  # motion_smoothing only affects mhires percell
            subject = f"{name}/{s.name or s.type}/motion_smoothing"
            try:
                color = scene_color(cfg, s)
            except ValueError as e:
                out.append(
                    Diagnostic(
                        level="error",
                        category="color",
                        subject=subject,
                        message=str(e),
                        hint=_MOTION_SMOOTHING_HINT,
                    )
                )
                continue
            if s.color:
                scene_err = motion_smoothing_cfg_error(f"[[scenes]][{i}].color", color)
                if scene_err:
                    out.append(
                        Diagnostic(
                            level="error",
                            category="color",
                            subject=subject,
                            message=scene_err,
                            hint=_MOTION_SMOOTHING_HINT,
                        )
                    )
                    continue
            if color.motion_smoothing == ColorCfg().motion_smoothing:
                continue  # shipped default — nothing noteworthy
            override_note = (
                " (per-scene [scenes.color] override)" if "motion_smoothing" in s.color else ""
            )
            out.append(
                Diagnostic(
                    level="ok",
                    category="color",
                    subject=subject,
                    message=(
                        f"{color.motion_smoothing} (higher = less flicker / more "
                        "after-image, lower = crisper motion) for this mhires percell "
                        f"scene{override_note}."
                    ),
                )
            )
    return out


def _validate_control(loaded: LoadResult) -> list[Diagnostic]:
    """Flag an unauthenticated [control] plane bound to a network address.
    Process-wide (like [midi_control]), so this validates loaded.master_control
    once rather than looping per system. Offline — delegates to
    scene_factory.validate_control_cfg."""
    try:
        validate_control_cfg(loaded.master_control)
    except ConfigError as e:
        return [
            Diagnostic(
                level="error",
                category="control",
                subject="control",
                message=str(e),
                hint="See [control] in the config reference / --describe section:control.",
            )
        ]
    return []


def _validate_midi_control(loaded: LoadResult) -> list[Diagnostic]:
    """Flag a malformed [midi_control] section. Process-wide (like
    [control]), so this validates loaded.master_midi_control once rather
    than looping per system. Offline — delegates to
    scene_factory.validate_midi_control_cfg."""
    try:
        validate_midi_control_cfg(loaded.master_midi_control)
    except ConfigError as e:
        return [
            Diagnostic(
                level="error",
                category="midi_control",
                subject="midi_control",
                message=str(e),
                hint="See [midi_control] in the config reference / --describe section:midi_control.",
            )
        ]
    if loaded.master_midi_control.enabled:
        return [
            Diagnostic(
                level="ok",
                category="midi_control",
                subject="midi_control",
                message=f"{len(loaded.master_midi_control.cc_map)} cc_map entries configured.",
            )
        ]
    return []


def _validate_wled(loaded: LoadResult) -> list[Diagnostic]:
    """Flag a malformed [wled] section and report each resolved endpoint when
    enabled: the Mode 3 broadcast target (audio-sync out) and the Mode 1 listen
    bind (virtual WLED device / control surface in). Per-system, offline —
    delegates bounds/warnings to scene_factory.validate_wled_cfg."""
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        try:
            validate_wled_cfg(cfg)
            broadcast_on, b_host, b_port = resolve_wled_broadcast(cfg)
            listen_on, l_host, l_port = resolve_wled_listen(cfg)
        except ConfigError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="wled",
                    subject=f"{name}/wled",
                    message=str(e),
                    hint="See [wled] in the config reference / --describe section:wled.",
                )
            )
            continue
        if broadcast_on:
            kind = "multicast" if b_host == "239.0.0.1" else "unicast"
            target = f"{kind} {b_host}:{b_port}"
            has_sid = has_sid_scene(cfg)
            out.append(
                Diagnostic(
                    level="ok" if has_sid else "warn",
                    category="wled",
                    subject=f"{name}/wled broadcast",
                    message=(
                        f"broadcasting Audio Sync to {target} at {cfg.wled.rate_hz:.0f} Hz"
                        if has_sid
                        else f"enabled ({target}) but no SID-driven scene to broadcast — "
                        "nothing will be sent"
                    ),
                )
            )
        if listen_on:
            out.append(
                Diagnostic(
                    level="ok",
                    category="wled",
                    subject=f"{name}/wled listen",
                    message=(
                        f"virtual WLED device '{cfg.wled.name}' serving the WLED JSON "
                        f"API on {l_host}:{l_port} (needs the 'wled' extra)"
                    ),
                )
            )
    return out


def _validate_cross_system_orchestration(loaded: LoadResult) -> list[Diagnostic]:
    """Each `orchestrate=true` scene must have a same-name follower in
    every other system. If not, the Playlist falls back to building the
    follower from the conductor's cfg — usually surprising."""
    out: list[Diagnostic] = []
    coverage: dict[str, set[str]] = {}
    for sys_name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        for s in cfg.scenes:
            if s.name:
                coverage.setdefault(s.name, set()).add(sys_name)

    all_systems = set(loaded.names)
    for sys_name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        for s in cfg.scenes:
            if not s.orchestrate or not s.name:
                continue
            present = coverage.get(s.name, set())
            missing = all_systems - present
            if missing:
                out.append(
                    Diagnostic(
                        level="warn",
                        category="orchestrator",
                        subject=f"{sys_name}/{s.name}",
                        message=(
                            f"conductor scene has no same-name follower in: "
                            f"{', '.join(sorted(missing))}. Followers will be "
                            "built from the conductor's cfg instead."
                        ),
                        hint=(
                            f'Add a `[[scenes]]` with `name = "{s.name}"` to '
                            "each missing system's TOML to control its appearance."
                        ),
                    )
                )
    return out


def _validate_network_password(loaded: LoadResult) -> list[Diagnostic]:
    """An Ultimate network password the ``X-Password`` header cannot carry
    stops every run at connect (exit 4), so the offline check reports it too.
    The message is `password_header_value`'s own, which never quotes it."""
    from c64cast.hw.api import InvalidPasswordError, password_header_value

    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        password = cfg.ultimate64.dma_password
        if cfg.hardware.backend != "ultimate" or not password:
            continue
        try:
            password_header_value(password)
        except InvalidPasswordError as e:
            out.append(
                Diagnostic(
                    level="error",
                    category="connectivity",
                    subject=name,
                    message=str(e),
                )
            )
    return out


def _validate_ensemble_shared_dma_password(loaded: LoadResult) -> list[Diagnostic]:
    """Say when one `dma_password` is reaching several systems.

    Unlike `[ultimate64].url`, `dma_password` cascades from the master, so one
    secret in the master file unlocks every machine in the ensemble. That is
    deliberate — the alternative forces the same secret into N per-system
    files, and the master is the one place the serializer already refuses to
    write it — but it is invisible from any single config file, so an operator
    reading only a per-system TOML has no way to see that the password came
    from somewhere else. Reported at `ok` level: the cascade is the intended
    behavior, and this row exists so it is *stated* rather than inferred.

    Never quotes the password, only counts it and names the systems."""
    # Grouped by value, not counted: two systems naming two different passwords
    # are not sharing one.
    by_secret: dict[str, list[str]] = {}
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        if cfg.ultimate64.dma_password:
            by_secret.setdefault(cfg.ultimate64.dma_password, []).append(name)

    return [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject="[ultimate64] dma_password",
            message=(
                f"{len(names)} systems authenticate with one shared password ({', '.join(names)})."
            ),
            hint=(
                "Set `dma_password` in a system's own TOML to give it a "
                "different one; the master's fills only systems that named none."
            ),
        )
        # Sorted by the systems they name, never by the secret itself.
        for names in sorted(sorted(v) for v in by_secret.values() if len(v) > 1)
    ]


def _validate_ensemble_recording_paths(loaded: LoadResult) -> list[Diagnostic]:
    """Two recording systems must not resolve to the same output file.

    `resolve_recording_path` only disambiguates systems that left `path` at
    the default, so spelling out one shared path across two per-system TOMLs
    still names one file twice. Neither recording is lost — the second claim
    numbers itself `-2` — but which system's stream is in which file is then
    down to which one started first.

    Two names for one file have to compare equal or the check misses exactly
    the case it exists for, so paths are normalized the way the filesystem
    would read them: expanded, made absolute against the cwd the run will use,
    and `normcase`'d (identity on POSIX; on Windows it also folds the
    separators, which matters because `expanduser` leaves `~/x` as
    `C:\\Users\\me/x`)."""
    # display path per normalized key, plus the systems that resolved to it
    by_path: dict[str, tuple[str, list[str]]] = {}
    for sys_name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        if not cfg.recording.enabled:
            continue
        resolved = os.path.abspath(
            expand_user(resolve_recording_path(cfg.recording, sys_name, is_ensemble=True))
        )
        _, names = by_path.setdefault(os.path.normcase(resolved), (resolved, []))
        names.append(sys_name)

    return [
        Diagnostic(
            level="error",
            category="recording",
            subject=display,
            message=(
                f"{len(names)} systems record to this one file "
                f"({', '.join(sorted(names))}); all but the first to start "
                "record to a numbered name instead, so nothing says which is which."
            ),
            hint=(
                "Give each system's [recording] its own `path`, or delete the "
                "key so each derives one from its system name."
            ),
        )
        for _, (display, names) in sorted(by_path.items())
        if len(names) > 1
    ]


def _probe_extras() -> list[Diagnostic]:
    out: list[Diagnostic] = []
    # An installed user has no project to `uv sync` and re-runs the tool install
    # instead. `[all]` and not the one missing extra, because extras do not
    # accumulate: `c64cast[midi]` over `c64cast[video]` trades one for the other.
    hint = (
        "uv sync --all-extras"
        if _running_from_checkout()
        else 'uv tool install --force "c64cast[all]"'
    )
    for extra, module, used_for in _EXTRAS:
        try:
            spec = importlib.util.find_spec(module)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            out.append(
                Diagnostic(
                    level="warn",
                    category="extras",
                    subject=extra,
                    message=f"not installed (used for: {used_for})",
                    hint=hint,
                )
            )
        else:
            out.append(
                Diagnostic(
                    level="ok", category="extras", subject=extra, message=f"installed ({module})"
                )
            )
            if extra == "yt":
                out.extend(_probe_youtube_challenge_solver(hint))
    return out


def _probe_youtube_challenge_solver(install_hint: str) -> list[Diagnostic]:
    """YouTube links generally play from separate picture and sound streams,
    which yt-dlp lists without solving YouTube's JS challenge. The combined
    format, the fallback for a video that lacks such a pair, takes the
    yt-dlp-ejs scripts and a JS runtime to run them."""
    out: list[Diagnostic] = []
    if importlib.util.find_spec("yt_dlp_ejs") is None:
        out.append(
            Diagnostic(
                level="warn",
                category="extras",
                subject="yt",
                message="yt-dlp-ejs not installed: most YouTube links still play, but "
                "one that needs the combined format fails",
                hint=install_hint,
            )
        )
    if not any(shutil.which(exe) for exe in YTDLP_JS_RUNTIMES.values()):
        out.append(
            Diagnostic(
                level="warn",
                category="extras",
                subject="yt",
                message="no JavaScript runtime on PATH (deno, node, bun or qjs): "
                "most YouTube links still play, but one that needs the combined "
                "format fails",
                hint="install deno (https://deno.com) or Node.js",
            )
        )
    return out


_HINT_DMA_SERVICE = (
    "Enable F2 -> Network Settings -> Ultimate DMA Service. "
    "If a password is set, supply it via "
    "C64CAST_DMA_PASSWORD or [ultimate64].dma_password."
)
_HINT_REST_PASSWORD = (
    "The Ultimate checks one network password on the DMA socket and on every "
    "REST API call, and c64cast sends C64CAST_DMA_PASSWORD (or "
    "[ultimate64].dma_password) on both."
)
_HINT_TR_CONNECT = (
    "Check the USB data cable to the TR's micro-USB-B port "
    "(transport = serial) or 'Enable TCP Listener' + the "
    "host IP (transport = tcp)."
)
_HINT_REST_RUNNER = (
    "A .crt launcher starts through the Ultimate's REST "
    "run_crt endpoint. Enable the Ultimate's "
    "web/remote-control service (F2 -> Network Settings), "
    "or launch only .prg files."
)
_HINT_REST_OPTIONAL = (
    "REST powers reads (keyboard control), machine "
    "reset, and program launch; writes still work via "
    "DMA so DMA-rendered scenes play. Enable the "
    "Ultimate's web/remote-control service (F2 -> "
    "Network Settings) if you need those."
)


def _probe_connectivity(loaded: LoadResult) -> list[Diagnostic]:
    """Try `Ultimate64API(...)` once per system. Catches SocketDMAError
    so doctor mode completes even when no U64 is powered on. Also probes
    REU enable status when the per-system config opts into a REU-staged
    path (mic, video audio, or char-mode video) — those silently
    produce silent audio / garbled video when REU is disabled at the U64.
    """
    out: list[Diagnostic] = []
    for name, cfg in zip(loaded.names, loaded.cfgs, strict=True):
        out.extend(_probe_one_system(name, cfg))
    return out


def _probe_one_system(name: str, cfg: Config) -> list[Diagnostic]:
    """Connect one system's backend, probe it, and run the per-service
    probes that apply. Connection failures come back as diagnostics, not
    exceptions, so one dead system doesn't hide the others' reports."""
    from c64cast.hw.api import InvalidPasswordError, RestAuthError
    from c64cast.hw.backend import BackendSetupError, make_backend
    from c64cast.hw.socket_dma import SocketDMAError
    from c64cast.hw.teensyrom_dma import TRError

    url = cfg.ultimate64.url
    try:
        api = make_backend(cfg)
    except (InvalidPasswordError, BackendSetupError) as e:
        return [
            Diagnostic(
                level="error",
                category="connectivity",
                subject=name,
                message=f"cannot connect to {url}: {e}",
            )
        ]
    except SocketDMAError as e:
        return [
            Diagnostic(
                level="error",
                category="connectivity",
                subject=name,
                message=f"DMA connect to {url} failed: {e}",
                hint=_HINT_DMA_SERVICE,
            )
        ]
    except TRError as e:
        return [
            Diagnostic(
                level="error",
                category="connectivity",
                subject=name,
                message=f"TeensyROM connect failed: {e}",
                hint=_HINT_TR_CONNECT,
            )
        ]
    try:
        try:
            status = api.probe()
        except RestAuthError as e:
            return [
                Diagnostic(
                    level="error",
                    category="connectivity",
                    subject=name,
                    message=f"DMA reachable at {url} but {e}",
                    hint=_HINT_REST_PASSWORD,
                )
            ]
        if cfg.hardware.backend == "teensyrom":
            return _probe_tr_reachability(name, cfg, api, status)
        if status is None:
            return [_rest_down_diagnostic(name, cfg, url)]
        # REST has just answered, so the per-service probes below can judge the
        # device's actual config surface rather than the optimistic flags.
        api.refine_capabilities()
        return _probe_u64_services(name, cfg, api, url, status)
    finally:
        api.close()


def _probe_tr_reachability(
    name: str, cfg: Config, api: object, status: str | None
) -> list[Diagnostic]:
    """The TeensyROM has no REST surface; probe() is the ping/FW line. It
    also has no REU and no sampler, so the REST REU/SID-enable probes don't
    apply — instead flag a REU opt-in as ignored, and an explicit
    `[audio].backend = "sampler"` as played on the DAC. Its memory read still
    answers the system-timing check."""
    if status is None:
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=name,
                message="TeensyROM transport reachable but ping failed",
                hint="Writes may still work; check the firmware version.",
            )
        ]
    out = [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject=name,
            message=f"TeensyROM reachable ({status})",
        )
    ]
    out.extend(_probe_system_mode(name, cfg, api))
    out.extend(_probe_reu_unavailable(name, cfg, api))
    out.extend(_probe_sampler_status(name, cfg, api))
    return out


def _rest_down_diagnostic(name: str, cfg: Config, url: str) -> Diagnostic:
    """DMA answered but REST didn't. A .crt launch starts via the REST run_crt
    endpoint, so a config that needs the runner turns this into an error
    (that scene cannot run at all); otherwise it's a warning (writes and PRG
    kicks still work via DMA, so every other scene plays)."""
    wants_runner, runner_reasons = _wants_rest_runner(cfg)
    if wants_runner:
        return Diagnostic(
            level="error",
            category="connectivity",
            subject=name,
            message=(
                f"DMA reachable at {url} but REST probe failed "
                f"— scenes that launch a program cannot start "
                f"({', '.join(runner_reasons)})"
            ),
            hint=_HINT_REST_RUNNER,
        )
    return Diagnostic(
        level="warn",
        category="connectivity",
        subject=name,
        message=f"DMA reachable at {url} but REST probe failed",
        hint=_HINT_REST_OPTIONAL,
    )


def _probe_u64_services(
    name: str, cfg: Config, api: object, url: str, status: str
) -> list[Diagnostic]:
    """Both links up: report OK, then run the live per-service probes. REU
    status when the config opts into a REU-staged path; SID enable state when
    the config drives the SID (catches the U2+ "emulated SID disabled" case
    where every tune is silent while video + the oscilloscope still work);
    the Ultimate Audio sampler when video audio will use it; DAC calibration
    live (the offline _validate_dac_curve check can't know which physical SID
    socket is mapped to $D400 — this one is precise); and SID model
    autoconfig live (offline validation can only check the config names a
    known value; this reports what's actually socketed right now)."""
    out = [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject=name,
            message=f"DMA + REST reachable at {url} ({status})",
        ),
        _device_identity_diagnostic(name, api),
    ]
    out.extend(_probe_system_mode(name, cfg, api))
    out.extend(_probe_reu_status(name, cfg, api))
    out.extend(_probe_sid_status(name, cfg, api))
    out.extend(_probe_sampler_status(name, cfg, api))
    out.extend(_probe_master_volume(name, cfg, api))
    out.extend(_probe_dac_calibration_status(name, cfg, api))
    out.extend(_probe_sid_autoconfig_status(name, cfg, api))
    out.extend(_probe_menu_open(name, api))
    return out


def _probe_menu_open(name: str, api: object) -> list[Diagnostic]:
    """Warn when the Ultimate menu is open on the machine. It takes the
    keyboard, and it either freezes the machine and replaces the picture
    (Interface Type "Freeze") or covers part of it ("Overlay on HDMI"). A run's
    bring-up reset closes a Freeze menu but not an overlay one. Quiet when the
    menu is closed or the firmware cannot say (no ``menu_screen`` route, which
    refine_capabilities has already logged). Never presses the menu button:
    doctor does not change machine state. The decoded screen goes to the
    DEBUG log, for a bug report."""
    profile = getattr(api, "profile", None)
    if profile is None or not profile.supports_menu_screen:
        return []
    screen = api.read_menu_screen()  # type: ignore[attr-defined]
    if screen is None:
        return []
    log.debug("the Ultimate menu shows:\n%s", screen.text())
    return [
        Diagnostic(
            level="warn",
            category="connectivity",
            subject=f"{name} (menu)",
            message="the Ultimate menu is open on the machine",
            hint="While it is open it takes the keyboard and hides all or part "
            "of what c64cast draws. Close it with RUN/STOP or the menu button. "
            "Run with -v to log what it shows.",
        )
    ]


def _device_identity_diagnostic(name: str, api: object) -> Diagnostic:
    """Which unit answered and what firmware build it runs, build hash
    included when the firmware reports one (3.15a and later) — the line a bug
    report against a pre-release build needs. A device whose ``GET /v1/info``
    fails is still usable, so that is an ``ok`` saying so, not a warning."""
    identity = api.describe_device(detailed=True)  # type: ignore[attr-defined]
    return Diagnostic(
        level="ok",
        category="connectivity",
        subject=f"{name} (device)",
        message=identity or "identity not reported (GET /v1/info failed)",
    )


def _probe_reu_unavailable(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """On a backend whose REU registers the host cannot program (the
    TeensyROM), report which of a config's REU opt-ins it can run.
    session.build_stack fits them to the backend, so this is informational,
    not a failure. The sampler's REU ring is left to `_probe_sampler_status`,
    because `[audio].backend = "auto"` falls back to the DAC by design and
    there is no opt-in to remove."""
    wants, reasons = hw_provision.wants_reu(
        dataclasses.replace(cfg, audio=dataclasses.replace(cfg.audio, backend="dac")),
        kawari_staging=False,
    )
    profile = getattr(api, "profile", None)
    if not wants or profile is None or profile.reu_host_rec:
        return []
    return [
        Diagnostic(
            level="warn",
            category="connectivity",
            subject=f"{name} (REU)",
            message=f"config requests REU ({', '.join(reasons)}), but this "
            "backend's REU answers only the C64",
            hint="The REU pump stays on the host-DMA NMI DAC. Bitmap staging and "
            "the buffered ASID player use the REU only while REU emulation runs "
            "(Special IO set to an REU, on firmware with WriteREU).",
        )
    ]


# The emulated-SID enable state. Only U2/U2+/U2+L firmware registers the
# category — a U64's internal SID lives elsewhere and is normally on — so the
# probe below runs only where `refine_capabilities` found it.
# `c64cast/sid/emusid_mixer.py` owns the canonical names.
_AUDIO_CONFIG_CATEGORY = emusid_mixer.CAT_EMUSID
_SID_LEFT_FIELD = emusid_mixer.ITEM_ENABLE["emusid1"]
_SID_RIGHT_FIELD = emusid_mixer.ITEM_ENABLE["emusid2"]


def _wants_rest_runner(cfg: Config) -> tuple[bool, list[str]]:
    """Return (wants, reasons). True when the config has a launcher scene
    that may start a .crt, which goes through the Ultimate's REST `run_crt`
    endpoint and cannot start at all when REST is down, so on the Ultimate a
    failed REST probe with one present is an error, not a warning. A launcher
    counts unless every item of its `file` spec names a .prg, since a
    directory or glob may resolve to a cartridge.

    Every other scene, the SID player included, paints and kicks over DMA and
    keeps working without REST, so it does NOT escalate the probe failure.
    (`reset()` is also REST-only on the Ultimate, but it is caught +
    non-fatal — the picture still paints — so it is not on its own grounds
    for an error.) TR is handled on its own branch; its launcher uses
    LaunchFile, not REST.
    """
    if any(
        s.type == "launcher" and _may_name_a_cartridge(s.file) for _, s in scene_and_clip_cfgs(cfg)
    ):
        return True, ["launcher (.crt via run_crt) scene(s)"]
    return False, []


def _may_name_a_cartridge(spec: str | None) -> bool:
    return not spec or not all(item.lower().endswith(".prg") for item in split_file_spec(spec))


def _probe_sid_status(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """If the config will drive the SID, check the Ultimate's emulated-SID
    enable state via REST. On a U64 the internal SID is normally on; on a
    U2+ the emulated SID that snoops $D400 ships *disabled*, which makes
    every tune silent — and because video (DMA) and the host-emulated
    oscilloscope both keep working, the failure is easy to misread as a
    c64cast bug. Returns an empty list when no SID audio is requested, or
    when `refine_capabilities` did not find the emulated-SID category (a U64,
    or a device whose category list could not be read). Emits:
      * ok   — at least one SID (Left/Right) enabled
      * warn — both disabled while the config drives the SID
      * warn — REST query failed / unexpected shape
    A warn (not error) because a physical SID chip can still produce sound
    with the emulated SIDs off.
    """
    wants, reasons = hw_provision.wants_audio(cfg)
    if not wants:
        return []
    if not getattr(getattr(api, "profile", None), "supports_emusid_mixer", False):
        log.debug(
            "doctor: SID enable check skipped — no %r category found on this device",
            _AUDIO_CONFIG_CATEGORY,
        )
        return []

    subject = f"{name} (SID)"
    reason_str = ", ".join(reasons)

    section, _data, err = hw_provision.fetch_config_section(
        api, _AUDIO_CONFIG_CATEGORY, field_hint=_SID_LEFT_FIELD
    )
    if err is not None:
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=f"REST query for SID status failed: {err}",
                hint=(
                    f"Cannot confirm the SID is enabled. Config drives the SID "
                    f"({reason_str}). If audio is silent, check F2 -> "
                    "Audio Output Settings -> SID Left / SID Right."
                ),
            )
        ]

    left = section.get(_SID_LEFT_FIELD)
    right = section.get(_SID_RIGHT_FIELD)
    # Neither field present: an unrecognized firmware or variant, where a warning
    # would be misleading.
    if left is None and right is None:
        return []

    if left == "Enabled" or right == "Enabled":
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=f"SID enabled (Left={left}, Right={right}) ({reason_str})",
            )
        ]

    return [
        Diagnostic(
            level="warn",
            category="connectivity",
            subject=subject,
            message=(
                f"both SIDs disabled (Left={left!r}, Right={right!r}) but "
                f"config drives the SID ({reason_str}). The Ultimate's "
                "emulated SID won't sound $D400 writes — every tune is "
                "silent unless a physical SID chip is producing the audio."
            ),
            hint=(
                "On the Ultimate: F2 Menu -> Audio Output Settings -> "
                "SID Left -> Enabled (keep 'SID Left Base = Snoop $D400', "
                "Vol EmuSid1 and, on firmware 3.15+, Vol Master above OFF). A U64's internal SID is on by default; "
                "a U2+ ships its emulated SID disabled. A working physical SID "
                "chip can sound without this."
            ),
        )
    ]


def _probe_system_mode(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """Compare `[ultimate64].system` against the machine's live timing
    (`hw_provision.read_machine_timing`: System Mode, else the KERNAL flag).

    This one field sets the CPU clock, the frame rate, the DAC NMI latches and
    the SID PLAY rate all at once, and a wrong value is silent — everything
    just runs at the other standard's numbers. So report it wherever the
    machine can answer:
      * ok    — "auto" (it will be read at run time), or an explicit value that
                matches
      * error — an explicit value that disagrees with the machine
      * (quiet) — a backend with nothing to ask, or an unreadable answer
    """
    subject = f"{name} (system)"
    live, source = hw_provision.read_machine_timing(api)
    if live is None:
        return []
    configured = cfg.ultimate64.system
    if configured == "auto":
        resolved = Diagnostic(
            level="ok",
            category="connectivity",
            subject=subject,
            message=f"system = auto resolves to {live} on this machine (from its {source})",
        )
        # The offline rate check assumed NTSC for "auto".
        rate_rows = _nmi_rate_diagnostics(name, cfg, live) if live != "NTSC" else []
        return [resolved, *rate_rows]
    if configured.upper() == live:
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=f"system = {configured} matches the machine",
            )
        ]
    return [
        Diagnostic(
            level="error",
            category="connectivity",
            subject=subject,
            message=(
                f"[ultimate64].system = {configured} but the machine's {source} says {live} timing"
            ),
            hint="Frame rate, CPU clock, DAC NMI rate and SID PLAY rate are all "
            'computed from this. Set system = "auto" to read it from the '
            "machine, or change one of the two to agree.",
        )
    ]


def _plays_the_dac_in_bitmap_modes(api: object) -> bool:
    return bool(getattr(getattr(api, "profile", None), "supports_dac_in_bitmap_modes", True))


def _probe_reu_status(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """If the config wants REU, check the U64's REU setting via REST.
    Returns an empty list when REU isn't requested. Emits:
      * ok    — REU enabled, with the configured size
      * warn  — REU enabled but too small, and [ultimate64].auto_reu is off
      * error — REU disabled and [ultimate64].auto_reu is off
      * warn  — REST query failed; can't tell either way
    """
    wants, reasons = hw_provision.wants_reu(
        cfg, dac_in_bitmap_modes=_plays_the_dac_in_bitmap_modes(api)
    )
    if not wants:
        return []

    subject = f"{name} (REU)"
    reason_str = ", ".join(reasons)

    section, data, err = hw_provision.fetch_config_section(
        api, hw_provision.REU_CONFIG_CATEGORY, field_hint=hw_provision.REU_ENABLED_FIELD
    )
    if err is not None:
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=f"REST query for REU status failed: {err}",
                hint=(
                    f"Cannot confirm REU is enabled. Config requests REU "
                    f"({reason_str}). If audio is silent / video is garbled, "
                    "check F2 -> C64 and Cartridge Settings -> "
                    "RAM Expansion Unit on the U64."
                ),
            )
        ]
    if not section:
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=f"REU config endpoint returned unexpected shape: {type(data).__name__}",
                hint="Likely a U64 firmware mismatch — c64cast expects "
                "Ultimate firmware 3.x+. Check the firmware version.",
            )
        ]

    enabled = section.get(hw_provision.REU_ENABLED_FIELD)
    size = section.get(hw_provision.REU_SIZE_FIELD, "?")
    auto_reu = cfg.ultimate64.auto_reu
    too_small = (
        hw_provision.REU_SIZE_BYTES.get(str(size), 0)
        < hw_provision.REU_SIZE_BYTES[hw_provision.REU_PROVISION_SIZE]
    )
    if enabled == "Enabled" and not too_small:
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=f"REU enabled, size {size} ({reason_str})",
            )
        ]
    if enabled == "Enabled" and auto_reu:
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=(
                    f"REU enabled, size {size}; [ultimate64].auto_reu will grow it to "
                    f"{hw_provision.REU_PROVISION_SIZE} live for this run ({reason_str})."
                ),
            )
        ]
    if enabled == "Enabled":
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=(
                    f"REU enabled, size {size}, with [ultimate64].auto_reu off "
                    f"({reason_str}). REU-staged video needs "
                    f"{hw_provision.REU_PROVISION_SIZE} and [audio].use_reu_pump needs "
                    "2 MB; with less they fall back to host DMA."
                ),
                hint=(
                    "Set [ultimate64].auto_reu = true to grow it for the run, or on the "
                    "U64: F2 Menu -> C64 and Cartridge Settings -> REU Size -> "
                    f"{hw_provision.REU_PROVISION_SIZE}."
                ),
            )
        ]
    # REU off. With [ultimate64].auto_reu on, the run provisions it live at
    # startup, so this is informational; it is a hard error only for a user who
    # opted out. Reached only on a REST-reachable Ultimate, so supports_reu holds.
    if auto_reu:
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=(
                    f"REU is {enabled!r}, but [ultimate64].auto_reu will enable "
                    f"it (size {hw_provision.REU_PROVISION_SIZE}) live for this run ({reason_str})."
                ),
                hint=(
                    "Auto-provision is volatile (reverts on power-cycle) and "
                    "restored at teardown. Set [ultimate64].auto_reu = false to "
                    "manage the REU yourself in the F2 menu."
                ),
            )
        ]
    return [
        Diagnostic(
            level="error",
            category="connectivity",
            subject=subject,
            message=(
                f"REU is {enabled!r} but config requests REU ({reason_str}) and "
                "[ultimate64].auto_reu is off. REU-staged video and the REU audio "
                "pump fall back to host DMA, and the Ultimate Audio sampler plays "
                "silence."
            ),
            hint=(
                "Set [ultimate64].auto_reu = true to enable it automatically, or "
                "on the U64: F2 Menu -> C64 and Cartridge Settings -> "
                "RAM Expansion Unit -> Enabled (size 16 MB). It takes effect without "
                "a reboot; save it to keep it across a power cycle. "
                "Alternatively, turn off the REU opt-in in your TOML."
            ),
        )
    ]


def _probe_sampler_status(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """If the config will use the Ultimate Audio sampler for video audio, check
    the U64's sampler state via REST. Returns an empty list when not wanted.
    Emits:
      * ok    — sampler mapped + audible (high-fidelity path ready), OR mapped
                off / muted but the run will auto-enable it live, OR backend is
                'auto' on hardware without the feature (falls back to the DAC)
      * warn  — REST query failed, or an explicit 'sampler' on a no-sampler backend
      * error — the U64 firmware lacks the feature, and the backend is an
                explicit 'sampler' or a scene cannot play the DAC either
    """
    dac_in_bitmap_modes = _plays_the_dac_in_bitmap_modes(api)
    dac_refused = not dac_in_bitmap_modes and hw_provision.plays_a_file_in_a_bitmap_mode(cfg)
    wants, reasons = hw_provision.wants_sampler(cfg, dac_in_bitmap_modes=dac_in_bitmap_modes)
    if not wants:
        return []

    subject = f"{name} (Ultimate Audio sampler)"
    reason_str = ", ".join(reasons)
    backend = cfg.audio.backend
    supports = bool(getattr(getattr(api, "profile", None), "supports_sampler", False))

    if not supports:
        # A non-sampler backend (TeensyROM): 'auto' silently uses the DAC; an
        # explicit 'sampler' can't be honored.
        if backend == "sampler":
            return [
                Diagnostic(
                    level="warn",
                    category="connectivity",
                    subject=subject,
                    message="[audio].backend = 'sampler' but this backend has no "
                    "FPGA sampler — video audio uses the 4-bit DAC.",
                    hint="Set [audio].backend = 'dac' or 'auto' for this backend.",
                )
            ]
        return []

    state = hw_provision.read_sampler_config(api)
    if state.present is None:
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message="REST query for the Ultimate Audio sampler state failed.",
                hint=f"Config will use the sampler ({reason_str}). If video audio is "
                "silent, check F2 -> C64 and Cartridge Settings -> Map Ultimate "
                "Audio $DF20-DFFF, and Vol Sampler L/R (plus Vol Master on "
                "firmware 3.15+) under F2 -> Audio Mixer (U64) / Audio Output "
                "Settings (U2+).",
            )
        ]
    if not state.present:
        if dac_refused:
            return [
                Diagnostic(
                    level="error",
                    category="connectivity",
                    subject=subject,
                    message="this Ultimate II+ cannot play the 4-bit DAC beside a "
                    "bitmap or Kawari picture, and its firmware does not expose the Ultimate Audio "
                    "sampler that would play instead.",
                    hint="Update the firmware, set display to petscii or mcm, or set "
                    "audio = false on the scene.",
                )
            ]
        if backend == "sampler":
            return [
                Diagnostic(
                    level="error",
                    category="connectivity",
                    subject=subject,
                    message="[audio].backend = 'sampler' but this U64 firmware does "
                    "not expose the Ultimate Audio sampler.",
                    hint="Update the U64 firmware, or set [audio].backend = 'dac' / "
                    "'auto' (auto falls back to the 4-bit DAC).",
                )
            ]
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message="firmware has no Ultimate Audio sampler; [audio].backend = "
                "auto falls back to the 4-bit DAC.",
            )
        ]

    audible = hw_provision.sampler_audible(state)
    if state.map_enabled and audible:
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=f"Ultimate Audio mapped + audible — high-fidelity video "
                f"audio ({reason_str}).",
            )
        ]
    off_bits = []
    if not state.map_enabled:
        off_bits.append("$DF20 I/O map disabled")
    if not any(v != hw_provision.SAMPLER_VOL_OFF for v in state.volumes.values()):
        off_bits.append("Sampler mixer channels OFF")
    if hw_provision.master_mutes(state.master):
        off_bits.append(f"{hw_provision.MASTER_VOL_FIELD} OFF")
    return [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject=subject,
            message=f"{' + '.join(off_bits)}; will be enabled live for this run ({reason_str}).",
            hint="Auto-enable is volatile (reverts on power-cycle) and restored at "
            "teardown."
            + ("" if dac_refused else " Set [audio].backend = 'dac' to use the 4-bit DAC instead."),
        )
    ]


def _probe_master_volume(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """Report the Ultimate's ``Vol Master`` (firmware 3.15+) when the run
    wants audio. The firmware multiplies it into every source, so at OFF the
    machine is silent whatever the per-source levels say. Returns an empty
    list when audio isn't wanted, on a backend without the config API, or
    where the firmware has no master item (before 3.15, C64 Ultimate 1.1.0).
    Emits:
      * ok   — master above OFF, or OFF and the run will raise it live
      * warn — no candidate mixer category could be read
    """
    wants, reasons = hw_provision.wants_audio(cfg)
    if not wants or not getattr(getattr(api, "profile", None), "supports_config", False):
        return []
    master = hw_provision.read_master_volume(api)
    subject = f"{name} (master volume)"
    reason_str = ", ".join(reasons)
    if master.category is None:
        if not master.read_failed:
            return []
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=f"REST query for {hw_provision.MASTER_VOL_FIELD} failed.",
                hint=f"Config wants audio ({reason_str}). If the run is silent, check "
                f"{hw_provision.MASTER_VOL_FIELD} under F2 -> Audio Mixer (U64) / "
                "Audio Output Settings (U2+) on firmware 3.15+.",
            )
        ]
    if hw_provision.master_mutes(master.level):
        return [
            Diagnostic(
                level="ok",
                category="connectivity",
                subject=subject,
                message=f"{hw_provision.MASTER_VOL_FIELD} is OFF, which silences every "
                f"source; it will be raised to 0 dB live for this run ({reason_str}).",
                hint="Volatile (reverts on power-cycle) and restored at teardown. "
                f"It lives under F2 -> {master.category} -> "
                f"{hw_provision.MASTER_VOL_FIELD}.",
            )
        ]
    return [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject=subject,
            message=f"{hw_provision.MASTER_VOL_FIELD} at {(master.level or '').strip()}; "
            "every source level is relative to it.",
        )
    ]


def _wants_dac_calibration_check(cfg: Config) -> bool:
    """The run wants a DAC calibration check when audio is enabled and
    [audio].dac_curve is a system-aware curve ('auto' or 'calibrated')."""
    if not cfg.audio.enabled:
        return False
    return cfg.audio.dac_curve in ("auto", "calibrated")


def _probe_dac_calibration_status(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """If [audio].dac_curve is 'auto'/'calibrated', report the LIVE-resolved
    calibration: which key/file applies and whether it actually matches
    what's currently mapped to $D400 (a live SID-addressing read — the
    offline _validate_dac_curve check can't do this, so it's only
    approximate). Emits:
      * ok    — resolves to a calibrated table, or 'auto' cleanly falls back
                to the baked/linear default
      * error — [audio].dac_curve = 'calibrated' but no matching table
    """
    if not _wants_dac_calibration_check(cfg):
        return []
    from c64cast.audio import dac_curve_resolve

    subject = f"{name} (DAC calibration)"
    curve = cfg.audio.dac_curve
    try:
        resolved = dac_curve_resolve.resolve_dac_curve_for_backend(
            cfg,
            be=api,  # type: ignore[arg-type]
        )
    except ValueError as e:
        return [
            Diagnostic(
                level="error",
                category="connectivity",
                subject=subject,
                message=str(e),
                hint="Run `c64cast -u <target> --calibrate-dac`, or set "
                "[audio].dac_curve = 'auto'.",
            )
        ]
    label, key = resolved.label, resolved.key
    if resolved.table is not None:
        message = f"[audio].dac_curve = {curve!r} resolves to {label!r} (key {key!r})."
    elif curve == "auto" and cfg.audio.digi_boost:
        message = f"[audio].digi_boost holds 'auto' on {label!r}; no calibrated table is read."
    else:
        message = f"no calibration applies right now (key {key!r}); resolves to {label!r}."
    return [Diagnostic(level="ok", category="connectivity", subject=subject, message=message)]


def _wants_sid_autoconfig_check(cfg: Config) -> bool:
    """The run wants a SID model autoconfig check when [ultimate64].sid_model
    isn't 'off' and a scene will actually drive the SID player — a waveform
    scene, or a generative scene with audio_source = 'sid'
    (SidFileAudioSource; see sid_autoconfig.py's two call sites)."""
    return cfg.ultimate64.sid_model != "off" and has_sid_scene(cfg)


def _probe_sid_autoconfig_status(name: str, cfg: Config, api: object) -> list[Diagnostic]:
    """If [ultimate64].sid_model isn't 'off' and the config drives the SID
    player, report the resolved mode + what's currently socketed. Since
    doctor has no tune loaded, this can only report live socket/model
    detection — not a per-chip plan, which needs a header (see
    sid_autoconfig.apply_sid_autoconfig, run once a tune is actually
    playing). Emits:
      * ok   — mode + detected socket models
      * warn — REST query failed"""
    if not _wants_sid_autoconfig_check(cfg):
        return []
    from c64cast.sid import sid_hw_config

    subject = f"{name} (SID model autoconfig)"
    sid_model = cfg.ultimate64.sid_model
    try:
        socket1, socket2 = sid_hw_config.detect_socket_models(api)  # type: ignore[arg-type]
    except Exception as e:  # noqa: BLE001 — best-effort, matches sid_hw_config's own philosophy
        return [
            Diagnostic(
                level="warn",
                category="connectivity",
                subject=subject,
                message=f"REST query for socket model detection failed: {e}",
                hint=f"[ultimate64].sid_model = {sid_model!r}; cannot confirm what's socketed.",
            )
        ]
    detected = ", ".join(
        f"socket {n}={model or 'none'}" for n, model in ((1, socket1), (2, socket2))
    )
    return [
        Diagnostic(
            level="ok",
            category="connectivity",
            subject=subject,
            message=f"[ultimate64].sid_model = {sid_model!r}; detected {detected}.",
        )
    ]


_LEVEL_ORDER = {"error": 0, "warn": 1, "ok": 2}
_LEVEL_GLYPH = {"ok": "[ ok ]", "warn": "[WARN]", "error": "[ERR ]"}


def print_report(diagnostics: list[Diagnostic], file: IO[str] | None = None) -> int:
    """Print a grouped report and return an exit code (0 if no errors,
    1 if any error-level Diagnostic)."""
    out = file if file is not None else sys.stdout

    by_category: dict[str, list[Diagnostic]] = {}
    for d in diagnostics:
        by_category.setdefault(d.category, []).append(d)

    # Stable ordering by category, then error > warn > ok within each.
    category_order = [
        "environment",
        "config",
        "scene",
        "audio",
        "color",
        "recording",
        "control",
        "midi_control",
        "wled",
        "orchestrator",
        "extras",
        "connectivity",
    ]
    # A category not named above still has to reach the user, or a new probe
    # would look like it passed.
    category_order += sorted(set(by_category) - set(category_order))
    for cat in category_order:
        rows = by_category.get(cat)
        if not rows:
            continue
        print(f"\n{cat.upper()}", file=out)
        print("-" * len(cat), file=out)
        rows.sort(key=lambda d: (_LEVEL_ORDER[d.level], d.subject))
        for d in rows:
            print(f"{_LEVEL_GLYPH[d.level]} {d.subject}: {d.message}", file=out)
            if d.hint:
                print(f"       hint: {d.hint}", file=out)

    n_err = sum(1 for d in diagnostics if d.level == "error")
    n_warn = sum(1 for d in diagnostics if d.level == "warn")
    n_ok = sum(1 for d in diagnostics if d.level == "ok")
    print(f"\nsummary: {n_ok} ok, {n_warn} warn, {n_err} error", file=out)
    return 1 if n_err else 0
