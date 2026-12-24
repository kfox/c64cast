"""Live U64 hardware auto-provisioning over the Ultimate REST config API.

`session.build_stack` calls `provision_reu`/`provision_sampler`/
`provision_master_volume` on every run: when the config needs a feature the
firmware has switched off, they enable it LIVE + VOLATILE (never saved to
flash, so even a missed restore reverts on power-cycle) and hand back the
originals for the matching `restore_*` at teardown. The read-side helpers
resolve the "auto" settings (`settle_reu` for [video].use_reu_staged,
`sampler_is_available` for [audio].backend), and `wants_reu`/`wants_sampler`/
`wants_audio` are the single statement of which config shapes need each
feature — doctor's probes import them, so the `--doctor` report and the provisioner can never disagree about
what a run requires.

Everything is Ultimate-only and best-effort. Gates on `profile.supports_*`
make each entry point a no-op on backends without the feature (TeensyROM), a
`--skip-probe` run never writes config it couldn't first read back, and a
failed REST call logs + degrades instead of failing the run.

See docs/architecture/hardware-io.md#hw_provisionpy--live-reu--sampler-auto-provisioning.
"""

from __future__ import annotations

import dataclasses
import hashlib
import logging
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from c64cast.app.config import Config, SceneCfg, scene_and_clip_cfgs
from c64cast.hw import kawari, uci

from .backend import SYSTEM_MODE_CATEGORY

log = logging.getLogger(__name__)


def fetch_config_section(
    api: object,
    category: str,
    *,
    field_hint: str,
) -> tuple[dict[str, object], object, Exception | None]:
    """GET /v1/configs/<category> from the Ultimate and normalize the reply
    to its settings dict. Returns (section, raw_data, None) on success —
    `section` is {} when the response shape is unrecognized, which each caller
    treats on its own (SID stays quiet, REU warns). Returns ({}, None, None)
    when the device registers no such category, which both firmware
    generations report differently (see `api.read_config_category_body`).
    Returns ({}, None, exc) when the REST query itself failed, so the caller
    can build a probe-specific warning.

    Firmware 3.x returns
        {category: {<setting>: <value>, ...}, "errors": []};
    older / variant firmwares may return the section dict directly or as a
    single-item list. `field_hint` (a field expected in the flat shape) lets
    us recognize the direct-dict variant. This normalizer is firmware-coupled
    — single-sourced here so a response-shape change is a one-place fix (it
    previously lived, identically, in both probes).
    """
    import requests

    from .api import read_config_category_body

    try:
        # `api` is a real Ultimate64API; reuse its REST session + base URL.
        data = read_config_category_body(
            api.session,  # type: ignore[attr-defined]
            api.base_url,  # type: ignore[attr-defined]
            category,
        )
    except (requests.RequestException, ValueError) as e:
        return {}, None, e
    if data is None:
        return {}, None, None

    section: dict[str, object] = {}
    if isinstance(data, dict):
        nested = data.get(category)
        if isinstance(nested, dict):
            section = nested
        elif field_hint in data:
            section = data
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        section = data[0]
    return section, data, None


_KAWARI_DISPLAYS = ("kawari160", "kawari320")
_CHARACTER_DISPLAYS = ("petscii", "mcm", "blank")


def _scenes_and_clips(cfg: Config) -> list[SceneCfg]:
    return [scene for _, scene in scene_and_clip_cfgs(cfg)]


def wants_reu(
    cfg: Config, *, kawari_staging: bool = True, dac_in_bitmap_modes: bool = True
) -> tuple[bool, list[str]]:
    """Return (wants_reu, list of reasons). Reasons name which config flags
    flipped the want, so the doctor message can point the user at the right
    place to either turn the REU on at the U64 or flip the flag off.
    `kawari_staging` False leaves out the Kawari modes, which stage frames in
    the REU only over an Ultimate. `dac_in_bitmap_modes` is `wants_sampler`'s."""
    reasons: list[str] = []
    if cfg.audio.use_reu_pump:
        reasons.append("[audio].use_reu_pump = true")
    # Only an EXPLICIT `use_reu_staged = true` is a hard REU requirement: the
    # default "auto" falls back to host DMA when the REU is off, so it must not
    # make the doctor demand one. `is True` excludes the truthy "auto" string.
    if cfg.video.use_reu_staged is True:
        reasons.append("[video].use_reu_staged = true")
    # The Ultimate Audio sampler streams its PCM ring out of REU SDRAM, so a
    # run that will use it needs the REU enabled + sized. Forward ref to
    # wants_sampler (both are module-level; resolved at call time).
    wants_samp, _ = wants_sampler(cfg, dac_in_bitmap_modes=dac_in_bitmap_modes)
    if wants_samp:
        reasons.append("[audio].backend sampler (REU-backed PCM ring)")
    # A buffered ASID scene streams frame-slots out of a REU ring, so a run
    # with one (asid_buffered_player auto/on) needs the REU enabled + sized.
    # Unlike video's self-healing "auto", both auto and on are a hard want.
    if any(
        s.type == "asid" and s.asid_buffered_player in ("auto", "on")
        for s in _scenes_and_clips(cfg)
    ):
        reasons.append("[[scenes]] asid with asid_buffered_player (REU ring player)")
    if kawari_staging and any(s.display in _KAWARI_DISPLAYS for s in _scenes_and_clips(cfg)):
        reasons.append("[[scenes]] display = kawari160/kawari320 (frames staged in the REU)")
    return bool(reasons), reasons


# The Ultimate REST API returns the "RAM Expansion Unit" setting under
# this category path. Both the U64 and U2+ use the same category name.
REU_CONFIG_CATEGORY = "C64 and Cartridge Settings"
REU_ENABLED_FIELD = "RAM Expansion Unit"
REU_SIZE_FIELD = "REU Size"

# The firmware's "REU Size" enum labels (1541ultimate software/io/c64/c64.cc
# reu_size[]) → capacity in bytes. c64cast's highest REU offset is the video
# staging region near 14 MB (modes_irq.REU_VIDEO_TOP = $E4F3E7), and 16 MB
# is FPGA-backed, so the provisioner always sizes to max.
REU_SIZE_BYTES: dict[str, int] = {
    "128 KB": 128 << 10,
    "256 KB": 256 << 10,
    "512 KB": 512 << 10,
    "1 MB": 1 << 20,
    "2 MB": 2 << 20,
    "4 MB": 4 << 20,
    "8 MB": 8 << 20,
    "16 MB": 16 << 20,
}
REU_PROVISION_SIZE = "16 MB"


def read_reu_config(api: object) -> tuple[bool | None, str | None]:
    """Read the U64's REU state over REST. Returns ``(enabled, size_label)``.

    ``enabled`` is True/False, or None when the query failed or the field was
    absent (an unrecognized firmware shape) — i.e. "can't tell". ``size_label``
    is the raw "REU Size" string (e.g. ``"2 MB"``) or None. Reuses the shared
    `fetch_config_section` normalizer so it tracks firmware response-shape
    variants identically to the other probes."""
    section, _data, err = fetch_config_section(
        api, REU_CONFIG_CATEGORY, field_hint=REU_ENABLED_FIELD
    )
    if err is not None or not section:
        return None, None
    enabled_raw = section.get(REU_ENABLED_FIELD)
    enabled = None if enabled_raw is None else (enabled_raw == "Enabled")
    size_raw = section.get(REU_SIZE_FIELD)
    size = size_raw if isinstance(size_raw, str) else None
    return enabled, size


def reu_bytes(api: object) -> int | None:
    """The size of the REU the C64 has: what the link reported (a
    TeensyROM+'s REU emulation), else an Ultimate's "REU Size" while its REU
    is enabled. None when there is no REU or its size cannot be told."""
    profile = getattr(api, "profile", None)
    reported = getattr(profile, "reu_size_bytes", None)
    if reported is not None:
        return int(reported)
    enabled, size = read_reu_config(api)
    if not enabled:
        return None
    return REU_SIZE_BYTES.get(size or "")


def provision_reu(api: object, cfg: Config) -> dict[str, str] | None:
    """Auto-enable + size the U64 REU for a run that needs it — LIVE + VOLATILE.

    Returns the original ``{field: value}`` to hand back to `restore_reu` at
    teardown, or None when nothing was changed (so a no-op is cheap to detect).
    Gated entirely here so `session.build_stack` can call it unconditionally:

      * ``[ultimate64].auto_reu`` must be on (default true),
      * the backend must have an REU (``profile.supports_reu``) whose config
        it serves over REST (``profile.supports_config`` — Ultimate only; the
        TeensyROM's REU is a menu setting),
      * a probe must be allowed (not ``--skip-probe`` — we never write config we
        can't first read back to restore),
      * the config must either HARD-require the REU (`wants_reu`, the same
        condition that makes doctor's ``_probe_reu_status`` demand it), or have
        a scene the default ``use_reu_staged = "auto"`` stages
        (`scene_factory.stages_a_bitmap`).

    A hard requirement enables the REU if off and grows it to 16 MB if smaller.
    "auto" only grows one that is already on: with the REU off it falls back to
    the host-DMA page flip, which is tear-free too. The change is NOT
    saved to flash, so it reverts on the next power-cycle even if teardown's
    restore never runs. Best-effort: a REST failure logs a warning and returns
    whatever was changed so far (so teardown still restores it)."""
    if not cfg.ultimate64.auto_reu:
        return None
    profile = getattr(api, "profile", None)
    if profile is None or not getattr(profile, "supports_reu", False):
        return None
    if not getattr(profile, "supports_config", False):
        return None
    if cfg.debug.skip_probe:
        return None
    wants, reasons = wants_reu(
        cfg, dac_in_bitmap_modes=getattr(profile, "supports_dac_in_bitmap_modes", True)
    )
    if not wants:
        from c64cast.app.scene_factory import stages_a_bitmap

        if not stages_a_bitmap(cfg):
            return None
        reasons = ['bitmap scenes under [video].use_reu_staged = "auto"']

    import requests

    enabled, cur_size = read_reu_config(api)
    if not wants and not (enabled and cur_size in REU_SIZE_BYTES):
        return None
    if enabled is None:
        log.warning(
            "auto_reu: config needs the REU (%s) but the U64's REU state could "
            "not be read — leaving it unchanged.",
            ", ".join(reasons),
        )
        return None

    restore: dict[str, str] = {}
    if not enabled:
        try:
            api.put_config_item(REU_CONFIG_CATEGORY, REU_ENABLED_FIELD, "Enabled")  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("auto_reu: could not enable the U64 REU over REST: %s", e)
            return restore or None
        restore[REU_ENABLED_FIELD] = "Disabled"

    cur_bytes = REU_SIZE_BYTES.get(cur_size or "", 0)
    if cur_bytes < REU_SIZE_BYTES[REU_PROVISION_SIZE]:
        try:
            api.put_config_item(  # type: ignore[attr-defined]
                REU_CONFIG_CATEGORY, REU_SIZE_FIELD, REU_PROVISION_SIZE
            )
        except requests.RequestException as e:
            log.warning("auto_reu: could not set REU size to %s: %s", REU_PROVISION_SIZE, e)
        else:
            if cur_size is not None:
                restore[REU_SIZE_FIELD] = cur_size

    if restore:
        log.info(
            "auto_reu: U64 REU enabled (size %s) for this run (%s) — live, "
            "volatile (reverts on power-cycle), restored at teardown.",
            REU_PROVISION_SIZE,
            ", ".join(reasons),
        )
    return restore or None


def restore_reu(api: object, restore: dict[str, str] | None) -> None:
    """Put the REU config fields changed by `provision_reu` back to their
    original values (called once per stack at teardown). No-op when nothing was
    provisioned. Best-effort — a failed restore just logs (the change was
    volatile anyway, so a power-cycle clears it)."""
    if not restore:
        return

    import requests

    for fieldname, value in restore.items():
        try:
            api.put_config_item(REU_CONFIG_CATEGORY, fieldname, value)  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("auto_reu: could not restore U64 %s = %s: %s", fieldname, value, e)
        else:
            log.info("auto_reu: restored U64 %s = %s", fieldname, value)


def settle_reu(api: object, cfg: Config) -> None:
    """Fold the REU an Ultimate reports into its profile, as the TeensyROM's
    bring-up does for its own: `supports_reu` only with an REU that is on and
    whose size was read, and that size. Run after `provision_reu`, so it is the
    machine's answer that decides what may use the REU, not the PUT's success.

    A `--skip-probe` run leaves the profile alone, its size unknown."""
    profile = getattr(api, "profile", None)
    if profile is None or not getattr(profile, "supports_config", False):
        return
    if cfg.debug.skip_probe:
        return
    enabled, label = read_reu_config(api)
    size = REU_SIZE_BYTES.get(label or "") if enabled else None
    api.profile = dataclasses.replace(  # type: ignore[attr-defined]
        profile, supports_reu=size is not None, reu_size_bytes=size
    )
    if enabled is None:
        log.warning(
            "could not read the Ultimate's REU state, so REU-staged video, the REU "
            "audio pump and the buffered ASID player are not used"
        )
    elif not enabled:
        if cfg.video.use_reu_staged is not False:
            log.info(
                "the Ultimate's REU is off, so video stays on host DMA; turn it on at "
                "F2 -> C64 and Cartridge Settings -> RAM Expansion Unit to stage bitmap "
                "scenes through it"
            )
    elif size is None:
        log.warning(
            "the Ultimate reports an unrecognized REU size (%r), so REU-staged video, "
            "the REU audio pump and the buffered ASID player are not used",
            label,
        )


# Ultimate Audio FPGA PCM sampler ($DF20-$DFFF). The $DF20 I/O map lives in
# "C64 and Cartridge Settings"; the stereo mixer routing/level in a mixer
# category. The presence of these config keys is the only way to detect that
# the firmware exposes the sampler at all (sampler.py).
_SAMPLER_MAP_CATEGORY = REU_CONFIG_CATEGORY  # "C64 and Cartridge Settings"
_SAMPLER_MAP_FIELD = "Map Ultimate Audio $DF20-DFFF"
# The category carrying the "Vol Sampler L/R" channels differs across the
# Ultimate family: the U64 has a dedicated "Audio Mixer"; the Ultimate II+
# (firmware 3.x) folds the same fields into "Audio Output Settings". Probed in
# order because a category the device doesn't have reads as an empty section
# (200-empty before firmware 3.15, 404 with a JSON error from 3.15), so a fixed
# name reads "sampler absent" on the other device.
_SAMPLER_MIXER_CATEGORIES = ("Audio Mixer", "Audio Output Settings")
_SAMPLER_VOL_FIELDS = ("Vol Sampler L", "Vol Sampler R")
# The mixer volume enum's audible "0 dB" label. The firmware's volumes[] table
# (u64_config.cc) stores it with a LEADING SPACE (" 0 dB", index 24); the REST
# GET returns it verbatim and the PUT expects the same label.
MIXER_VOL_UNITY = " 0 dB"
MIXER_VOL_OFF = "OFF"
_SAMPLER_VOL_AUDIBLE = MIXER_VOL_UNITY
SAMPLER_VOL_OFF = MIXER_VOL_OFF
# Firmware 3.15 (GideonZ/1541ultimate#693) adds a master level to the same mixer
# categories, which the firmware multiplies into every source's gain (OFF on
# either side is silence). Earlier firmware and C64 Ultimate 1.1.0 have no such
# item, which reads as unity.
MASTER_VOL_FIELD = "Vol Master"
# Composite restore-key separator: provision_sampler spans two config
# categories (map vs mixer), so the restore dict keys are "category\x1ffield".
_RESTORE_SEP = "\x1f"


class SamplerConfig(NamedTuple):
    """Live Ultimate Audio sampler state (see :func:`read_sampler_config`)."""

    present: bool | None
    map_enabled: bool | None
    volumes: dict[str, str]
    mixer_category: str | None
    master: str | None = None


def master_volume(section: Mapping[str, object]) -> str | None:
    """The ``Vol Master`` label in a mixer category's settings, or None when
    the firmware has no such item (before 3.15, and C64 Ultimate 1.1.0)."""
    level = section.get(MASTER_VOL_FIELD)
    return level if isinstance(level, str) else None


def master_mutes(level: str | None) -> bool:
    """Whether a ``Vol Master`` label silences every source. None (no such
    item) is unity."""
    return level == MIXER_VOL_OFF


def sampler_audible(state: SamplerConfig) -> bool:
    """Whether the sampler's mixer levels let it be heard: at least one
    Sampler channel above OFF, and the master not OFF."""
    channel_up = any(v != SAMPLER_VOL_OFF for v in state.volumes.values())
    return channel_up and not master_mutes(state.master)


def _read_sampler_mixer(
    api: object,
) -> tuple[str | None, dict[str, str], str | None, bool]:
    """The (category, volumes, master) of the first candidate mixer category
    carrying the Sampler channels, or ``(None, {}, None, any_read_failed)``
    when none does."""
    any_read_failed = False
    for category in _SAMPLER_MIXER_CATEGORIES:
        mixer, _data, err = fetch_config_section(api, category, field_hint=_SAMPLER_VOL_FIELDS[0])
        if err is not None:
            any_read_failed = True
            continue
        if all(f in mixer for f in _SAMPLER_VOL_FIELDS):
            volumes = {f: v for f in _SAMPLER_VOL_FIELDS if isinstance(v := mixer.get(f), str)}
            return category, volumes, master_volume(mixer), False
    return None, {}, None, any_read_failed


def read_sampler_config(api: object) -> SamplerConfig:
    """Read the Ultimate Audio sampler state over REST.

    * ``present`` — True if the firmware exposes the sampler config keys (it
      has the feature), False if absent, None if a REST query failed.
    * ``map_enabled`` — the $DF20 I/O-map enable (None when not present).
    * ``volumes`` — current ``{field: value}`` for the Sampler mixer channels
      (for restore). Reuses `fetch_config_section` so it tracks firmware
      response-shape variants identically to the REU/SID probes.
    * ``mixer_category`` — the category carrying those channels on this
      device (see ``_SAMPLER_MIXER_CATEGORIES``); the target every mixer PUT
      and composite restore key must use.
    * ``master`` — that category's ``Vol Master`` label, None where the
      firmware has no master level."""
    cart, _d1, err1 = fetch_config_section(
        api, _SAMPLER_MAP_CATEGORY, field_hint=_SAMPLER_MAP_FIELD
    )
    mixer_category, volumes, master, mixer_read_failed = _read_sampler_mixer(api)
    if err1 is not None or (mixer_category is None and mixer_read_failed):
        return SamplerConfig(None, None, {}, None)
    map_raw = cart.get(_SAMPLER_MAP_FIELD)
    if map_raw is None or mixer_category is None:
        return SamplerConfig(False, None, {}, None)
    return SamplerConfig(True, map_raw == "Enabled", volumes, mixer_category, master)


def sampler_is_available(api: object) -> bool | None:
    """True iff the firmware exposes the Ultimate Audio sampler AND it is
    currently usable (the $DF20 I/O map is enabled and `sampler_audible`).
    None when the REST query failed; False when the feature is absent /
    mapped-off / muted.

    Used by `session._resolve_sampler_available` to resolve [audio].backend — None
    or False degrades to the 4-bit DAC. Run AFTER `provision_sampler` so a box
    this run just enabled reads as available."""
    state = read_sampler_config(api)
    if state.present is None:
        return None
    if not state.present:
        return False
    return bool(state.map_enabled) and sampler_audible(state)


def wants_sampler(cfg: Config, *, dac_in_bitmap_modes: bool = True) -> tuple[bool, list[str]]:
    """Return (wants_sampler, reasons). The run wants the sampler when audio is
    enabled, [audio].backend is auto/sampler (not the forced DAC), and a scene is
    wired to play through it: a ``video`` scene, an interleaved clip, or a ``generative`` scene with
    ``audio_source = "file"`` (a decoded track — the DAC path is staticky, so it
    routes through the sampler too). Provisioning uses this to enable the FPGA
    map, so missing a sampler-routed scene here leaves it silent.
    `dac_in_bitmap_modes` False (`HardwareProfile.supports_dac_in_bitmap_modes`)
    adds the bitmap ones among those scenes under the forced DAC too."""
    reasons: list[str] = []
    if not cfg.audio.enabled:
        return False, reasons
    backend = cfg.audio.backend
    if backend == "dac":
        if not dac_in_bitmap_modes and plays_a_file_in_a_bitmap_mode(cfg):
            reasons.append("bitmap-mode video, where this machine cannot play the DAC")
        return bool(reasons), reasons
    if any(s.type == "video" for s in _scenes_and_clips(cfg)):
        reasons.append(f"[audio].backend = {backend!r} + video scene(s)")
    if cfg.playlist.interleave_videos:
        reasons.append(f"[audio].backend = {backend!r} + interleaved videos")
    if any(s.type == "generative" and s.audio_source == "file" for s in _scenes_and_clips(cfg)):
        reasons.append(f'[audio].backend = {backend!r} + generative audio_source="file" scene(s)')
    return bool(reasons), reasons


def draws_a_bitmap(scene: SceneCfg) -> bool:
    """Whether the scene's picture is a bitmap or Kawari one, which C64-side
    interrupts copy in. An unset `display` is one on every scene type."""
    return scene.type != "blank" and scene.display not in _CHARACTER_DISPLAYS


def plays_a_file_in_a_bitmap_mode(cfg: Config) -> bool:
    return cfg.playlist.interleave_videos or any(
        (s.type == "video" or (s.type == "generative" and s.audio_source == "file"))
        and s.audio is not False
        and draws_a_bitmap(s)
        for s in _scenes_and_clips(cfg)
    )


def provision_sampler(api: object, cfg: Config) -> dict[str, str] | None:
    """Auto-enable the Ultimate Audio sampler for a run that will use it —
    LIVE + VOLATILE (mirrors `provision_reu`). Enables the $DF20 I/O map if off
    and unmutes the Sampler mixer channels if OFF, capturing the originals for
    `restore_sampler` at teardown. Returns the restore dict (composite keys
    ``"category\\x1ffield" -> original``) or None when nothing was changed.

    Gated on ``profile.supports_sampler`` + not ``--skip-probe`` + `wants_sampler`.
    The change is NOT saved to flash, so it reverts on power-cycle even if the
    restore is missed. Best-effort: a REST failure logs and returns what changed
    so far (so teardown still restores it)."""
    profile = getattr(api, "profile", None)
    if profile is None or not getattr(profile, "supports_sampler", False):
        return None
    if cfg.debug.skip_probe:
        return None
    wants, reasons = wants_sampler(
        cfg, dac_in_bitmap_modes=getattr(profile, "supports_dac_in_bitmap_modes", True)
    )
    if not wants:
        return None

    import requests

    state = read_sampler_config(api)
    if state.present is None:
        log.warning(
            "sampler: config wants the Ultimate Audio sampler (%s) but its state "
            "could not be read — leaving it unchanged.",
            ", ".join(reasons),
        )
        return None
    if not state.present or state.mixer_category is None:
        # Firmware doesn't expose the sampler; resolve falls back to the DAC.
        return None

    restore: dict[str, str] = {}
    if not state.map_enabled:
        try:
            api.put_config_item(_SAMPLER_MAP_CATEGORY, _SAMPLER_MAP_FIELD, "Enabled")  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("sampler: could not enable %s over REST: %s", _SAMPLER_MAP_FIELD, e)
            return restore or None
        restore[f"{_SAMPLER_MAP_CATEGORY}{_RESTORE_SEP}{_SAMPLER_MAP_FIELD}"] = "Disabled"

    for fieldname, cur in state.volumes.items():
        if cur != SAMPLER_VOL_OFF:
            continue
        try:
            api.put_config_item(state.mixer_category, fieldname, _SAMPLER_VOL_AUDIBLE)  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("sampler: could not unmute %s: %s", fieldname, e)
        else:
            restore[f"{state.mixer_category}{_RESTORE_SEP}{fieldname}"] = cur

    if restore:
        log.info(
            "sampler: Ultimate Audio enabled for this run (%s) — live, volatile "
            "(reverts on power-cycle), restored at teardown.",
            ", ".join(reasons),
        )
    return restore or None


def restore_sampler(api: object, restore: dict[str, str] | None) -> None:
    """Put the sampler config fields changed by `provision_sampler` back to
    their originals at teardown. No-op when nothing was provisioned. Best-effort
    — a failed restore just logs (the change was volatile anyway)."""
    _restore_composite(api, restore, "sampler")


def _restore_composite(api: object, restore: dict[str, str] | None, what: str) -> None:
    """PUT each ``"category\x1ffield" -> original`` back, logging under `what`."""
    if not restore:
        return

    import requests

    for key, value in restore.items():
        category, _, fieldname = key.partition(_RESTORE_SEP)
        try:
            api.put_config_item(category, fieldname, value)  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("%s: could not restore %s = %s: %s", what, fieldname, value, e)
        else:
            log.info("%s: restored %s = %s", what, fieldname, value)


_SID_DRIVING_SCENE_TYPES = ("waveform", "midi", "asid", "launcher")


def wants_audio(cfg: Config) -> tuple[bool, list[str]]:
    """Return (wants_audio, reasons): whether the run will try to make the
    machine produce sound at all — [audio].enabled (video audio, the DAC),
    or a scene that drives the SID even with audio disabled (a SID player, an
    ASID stream, a launched program). `provision_master_volume` and doctor's SID and master-volume
    probes share it."""
    reasons: list[str] = []
    if cfg.audio.enabled:
        reasons.append("[audio].enabled = true")
    types = {s.type for s in _scenes_and_clips(cfg)}
    reasons.extend(f"{t} scene(s)" for t in _SID_DRIVING_SCENE_TYPES if t in types)
    if any(s.type == "generative" and s.audio_source == "sid" for s in _scenes_and_clips(cfg)):
        reasons.append('generative audio_source="sid" scene(s)')
    return bool(reasons), reasons


class MasterVolume(NamedTuple):
    """The machine's ``Vol Master`` (see :func:`read_master_volume`)."""

    level: str | None
    category: str | None
    read_failed: bool


def read_master_volume(api: object) -> MasterVolume:
    """Find ``Vol Master`` in the candidate mixer categories (U64 ``Audio
    Mixer``, U2+ ``Audio Output Settings``). ``level`` and ``category`` are
    None when no readable category carries it — firmware before 3.15 and C64
    Ultimate 1.1.0 — and ``read_failed`` then says whether a REST query
    failed on the way, which makes "absent" a guess."""
    any_read_failed = False
    for category in _SAMPLER_MIXER_CATEGORIES:
        section, _data, err = fetch_config_section(api, category, field_hint=MASTER_VOL_FIELD)
        if err is not None:
            any_read_failed = True
            continue
        level = master_volume(section)
        if level is not None:
            return MasterVolume(level, category, False)
    return MasterVolume(None, None, any_read_failed)


def provision_master_volume(api: object, cfg: Config) -> dict[str, str] | None:
    """Raise ``Vol Master`` from OFF to ``" 0 dB"`` for a run that wants
    audio — LIVE + VOLATILE, like `provision_sampler`. Any level other than
    OFF is left alone: a master trimmed down is a deliberate choice, and the
    per-source levels c64cast sets are relative to it. Returns the composite
    restore dict for `restore_master_volume`, or None when nothing changed.

    Gated on ``profile.supports_config`` + not ``--skip-probe`` + `wants_audio`.
    Where the firmware has no master item nothing is written; the skip is
    logged at debug, since unity is what that firmware does anyway."""
    profile = getattr(api, "profile", None)
    if profile is None or not getattr(profile, "supports_config", False):
        return None
    if cfg.debug.skip_probe:
        return None
    wants, reasons = wants_audio(cfg)
    if not wants:
        return None

    import requests

    master = read_master_volume(api)
    if master.category is None:
        if master.read_failed:
            log.warning(
                "master volume: could not read %s — leaving it unchanged; if the run "
                "is silent, check it in the F2 menu's audio mixer.",
                MASTER_VOL_FIELD,
            )
        else:
            log.debug("master volume: firmware has no %s — unity", MASTER_VOL_FIELD)
        return None
    if not master_mutes(master.level):
        return None
    try:
        api.put_config_item(master.category, MASTER_VOL_FIELD, MIXER_VOL_UNITY)  # type: ignore[attr-defined]
    except requests.RequestException as e:
        log.warning("master volume: could not raise %s from OFF: %s", MASTER_VOL_FIELD, e)
        return None
    log.info(
        "master volume: %s was OFF, which silences every source — raised to 0 dB "
        "for this run (%s); live, volatile, restored at teardown.",
        MASTER_VOL_FIELD,
        ", ".join(reasons),
    )
    return {f"{master.category}{_RESTORE_SEP}{MASTER_VOL_FIELD}": MIXER_VOL_OFF}


def restore_master_volume(api: object, restore: dict[str, str] | None) -> None:
    """Put back what `provision_master_volume` changed. Best-effort, like
    `restore_sampler`."""
    _restore_composite(api, restore, "master volume")


# The Ultimate's "System Mode" labels do not select a video standard: the
# *suffix* selects machine timing and the *prefix* only the analog chroma
# encoding (firmware 1541ultimate software/u64/color_timings.cc, cross-checked
# by measuring phi2 + the VIC raster line count on a real unit):
#
#   PAL, NTSC-50, NTSC-50/L  -> 63 cycles/line, 312 lines, phi2 985248  (PAL)
#   NTSC, PAL-60, PAL-60/L   -> 65 cycles/line, 263 lines, phi2 1022727 (NTSC)
#
# The table below therefore looks backwards and is not. See
# docs/architecture/sid.md#system-timing--palntsc-play-rate-and-the-ultimates-system-mode.
SYSTEM_MODE_FIELD = "System Mode"

SYSTEM_MODE_TIMING: dict[str, str] = {
    "PAL": "PAL",
    "NTSC-50": "PAL",
    "NTSC-50/L": "PAL",
    "NTSC": "NTSC",
    "PAL-60": "NTSC",
    "PAL-60/L": "NTSC",
}

# Which System Mode to select for a target timing, by analog chroma preference.
# Keyed (timing, chroma) -> firmware label. Over HDMI both columns are the same
# picture; the choice only matters on the composite/S-Video output, where the two
# hybrids (NTSC-50, PAL-60) are the classic non-standard combinations and PAL-60
# is the more widely tolerated.
SYSTEM_MODE_FOR: dict[tuple[str, str], str] = {
    ("PAL", "pal"): "PAL",
    ("PAL", "ntsc"): "NTSC-50",
    ("NTSC", "pal"): "PAL-60",
    ("NTSC", "ntsc"): "NTSC",
}

# A /L choice is not carried across a retime: every /L mode is a hybrid, and
# retiming a hybrid lands on the other standard's plain mode, which has no
# locked form. See docs/architecture/sid.md#system-timing--palntsc-play-rate-and-the-ultimates-system-mode.

# The HDMI upscaler, in the same category. Present only on the newer U64 board
# (firmware u64_config.cc guards it behind `#if U64 == 2`), so the read has to
# tolerate it being absent. It matters because of capture devices, not the C64:
# at SD, PAL timing puts 576p50 on the wire and some HDMI capture devices
# cannot lock to it, while the same machine upscaled to 720p50/1080p50 captures
# cleanly (HW-verified on two capture devices that disagreed at SD and agreed
# at HD).
HDMI_RESOLUTION_FIELD = "HDMI Scan Resolution"

# The Ultimate's loaded palette file, in the same category as System Mode.
# Empty means the firmware is driving its built-in table (which is what
# palette.U64_PALETTE_BGR transcribes); non-empty names a .vpl the user loaded
# onto the machine, whose contents live in the Ultimate's own flash and are not
# reachable over the REST API — `read_active_palette` asks the machine itself
# for the colors.
PALETTE_FIELD = "Palette Definition"
HDMI_RESOLUTION_SD = "SD (480p/576p)"
# What "auto" raises SD to: the lower of the two HW-verified modes. The four
# "PC" modes are exposed but not verified under PAL timing.
HDMI_RESOLUTION_AUTO_TARGET = "HD (720p)"
# The firmware's scan_modes[] labels, in order (u64_config.cc).
HDMI_RESOLUTION_CHOICES: tuple[str, ...] = (
    HDMI_RESOLUTION_SD,
    "HD (720p)",
    "FullHD (1080p)",
    "PC 800 x 600",
    "PC 1024 x 768",
    "PC 1280 x 1024",
)

# Holding C= (or CTRL) plus P (PAL) or N (NTSC) at Ultimate boot forces System
# Mode back, for a display or capture device that can't show what it was set
# to: the firmware scans the keyboard once during configurator init and
# overrides CFG_SYSTEM_MODE (u64_config.cc: key 0x10 -> index 0 = PAL, 0x0E ->
# index 1 = NTSC). C= and CTRL are interchangeable because keyboard_c64.cc's
# keymaps[] points both modifiers, and every combination of them, at one
# keymap_control table. It resets System Mode only, not the scan resolution.
SYSTEM_MODE_BOOT_OVERRIDE_HINT = (
    "If a video mode leaves you with no picture, hold C= and P (PAL) or C= and "
    "N (NTSC) at Ultimate boot to force System Mode back; c64cast's changes are "
    "volatile and clear on a power-cycle either way."
)


def read_system_mode(api: object) -> str | None:
    """Read the Ultimate's live "System Mode" label (e.g. ``"NTSC-50"``), or
    None when it can't be read (see `read_video_output`)."""
    return read_video_output(api)[0]


def read_system_timing(api: object) -> str | None:
    """The machine's *timing* standard (``"PAL"``/``"NTSC"``) from its live
    System Mode, or None when it can't be read or the label is unknown to
    `SYSTEM_MODE_TIMING` (a firmware that grew a new mode — better to fall back
    to the configured value than to guess)."""
    label = read_system_mode(api)
    if label is None:
        return None
    timing = SYSTEM_MODE_TIMING.get(label)
    if timing is None:
        log.warning(
            "system: unrecognized System Mode %r — cannot derive PAL/NTSC timing "
            "from it. Set [ultimate64].system explicitly.",
            label,
        )
    return timing


# The KERNAL's CINT sets this from a raster probe at every reset; a cartridge
# that skips CINT, or a program that reuses the byte, leaves something else
# there, which is why only 0 and 1 are believed.
KERNAL_PAL_NTSC_FLAG = 0x02A6
KERNAL_PAL_NTSC_TIMING: dict[int, str] = {0: "NTSC", 1: "PAL"}


def read_kernal_timing(api: object) -> str | None:
    """The machine's timing standard from the KERNAL's PAL/NTSC flag, or None
    when the read fails or the byte holds anything but 0 or 1."""
    data = api.read_memory(KERNAL_PAL_NTSC_FLAG, 1)  # type: ignore[attr-defined]
    if data is None or len(data) != 1:
        return None
    return KERNAL_PAL_NTSC_TIMING.get(data[0])


class MachineTiming(NamedTuple):
    """What `read_machine_timing` learned. `source` names the surface that was
    asked, None when the backend has none; `timing` is None when there was no
    surface or its answer was unusable."""

    timing: str | None
    source: str | None


def read_machine_timing(api: object) -> MachineTiming:
    """Ask the machine for its PAL/NTSC timing: the Ultimate 64's System Mode
    where it has one, else the KERNAL flag in C64 RAM.

    An unreadable System Mode does not fall through to the KERNAL flag: on the
    Ultimate both are REST reads, so whatever failed one fails the other."""
    profile = getattr(api, "profile", None)
    if getattr(profile, "supports_system_mode", False):
        return MachineTiming(read_system_timing(api), "System Mode")
    if getattr(profile, "supports_read", False):
        return MachineTiming(
            read_kernal_timing(api), f"KERNAL PAL/NTSC flag (${KERNAL_PAL_NTSC_FLAG:04X})"
        )
    return MachineTiming(None, None)


def read_video_output(api: object) -> tuple[str | None, str | None]:
    """Read the Ultimate's live ``(System Mode, HDMI Scan Resolution)`` labels.

    Either element is None when it can't be read: the whole category is absent
    (the Ultimate II+ has none), the query failed, or — for the scan resolution
    specifically — the board is an older U64 whose firmware doesn't register
    that field at all. One GET covers both; they share a category."""
    section, _data, err = fetch_config_section(
        api, SYSTEM_MODE_CATEGORY, field_hint=SYSTEM_MODE_FIELD
    )
    if err is not None or not section:
        return None, None
    mode = section.get(SYSTEM_MODE_FIELD)
    res = section.get(HDMI_RESOLUTION_FIELD)
    return (
        mode if isinstance(mode, str) else None,
        res if isinstance(res, str) else None,
    )


def provision_video_output(api: object, cfg: Config) -> dict[str, str] | None:
    """Set the Ultimate's video output up for this run — LIVE + VOLATILE.

    Two related fields, one category, one restore dict:

      * **System Mode** (opt-in, ``[ultimate64].sid_video_mode``) — retimes the
        machine so its PAL/NTSC standard matches ``[ultimate64].system``. That
        corrects SID *pitch*, since phi2 differs 3.8% between the standards.
        Playback *tempo* is a separate lever needing no video change at all —
        see `[ultimate64].sid_play_rate` and
        `c64cast.hw.api.Ultimate64API.run_sid_player`.
      * **HDMI Scan Resolution** (``[ultimate64].hdmi_scan_resolution``) — the
        upscaler. Its default, ``"auto"``, exists to clean up after the switch
        above: PAL timing at SD puts 576p50 on the wire, which some capture
        devices cannot lock to, and the same machine at 720p50 captures fine.
        So "auto" raises SD to HD *only when this function also changed the
        timing* — c64cast fixes what it broke and leaves a machine it didn't
        retime alone. ``"keep"`` never touches it; an explicit label sets it
        for the run — but only once the current video config could actually
        be read back (see the early return below): this function never
        writes config against an unknown starting state, explicit label or
        not.

    Returns the original ``{field: value}`` for `restore_video_output`, or None
    when nothing changed. Gated so `session.build_stack` can call it
    unconditionally: the backend must expose the category
    (`profile.supports_system_mode` — Ultimate 64 only) and a probe must be
    allowed (never write config we can't first read back).

    The System Mode change retunes the HDMI output, so it is resolved once per
    run rather than per scene: every switch costs the capture device a re-lock.
    Callers reset the C64 afterwards so the KERNAL re-runs its PAL/NTSC
    autodetect against the new timing. Best-effort throughout — a failed REST
    call logs and returns whatever was changed so far, so teardown still
    restores it."""
    profile = getattr(api, "profile", None)
    if profile is None or not getattr(profile, "supports_system_mode", False):
        return None
    if cfg.debug.skip_probe:
        return None
    want_res = cfg.ultimate64.hdmi_scan_resolution
    if cfg.ultimate64.sid_video_mode == "off" and want_res in ("auto", "keep"):
        return None

    import requests

    current_mode, current_res = read_video_output(api)
    if current_mode is None:
        log.warning(
            "sid_video_mode: the Ultimate's video output config could not be "
            "read — leaving it unchanged."
        )
        return None

    restore: dict[str, str] = {}
    retimed = False
    if cfg.ultimate64.sid_video_mode != "off":
        retimed = _switch_system_mode(api, cfg, current_mode, restore)

    # Raise SD only when we just retimed the machine (see the docstring); an
    # explicit label applies either way.
    target_res = want_res
    if want_res == "auto":
        target_res = (
            HDMI_RESOLUTION_AUTO_TARGET if retimed and current_res == HDMI_RESOLUTION_SD else "keep"
        )
    if target_res != "keep" and current_res is not None and target_res != current_res:
        try:
            api.put_config_item(SYSTEM_MODE_CATEGORY, HDMI_RESOLUTION_FIELD, target_res)  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("hdmi_scan_resolution: could not set %s: %s", target_res, e)
        else:
            restore[HDMI_RESOLUTION_FIELD] = current_res
            log.info(
                "hdmi_scan_resolution: %s -> %s%s — live, volatile, restored at teardown.",
                current_res,
                target_res,
                " (SD at this timing is what some capture devices fail to lock to)"
                if want_res == "auto"
                else "",
            )
    return restore or None


def _switch_system_mode(api: object, cfg: Config, current: str, restore: dict[str, str]) -> bool:
    """Apply the System Mode half of `provision_video_output`. Records the
    original in `restore` and returns True when the machine was actually
    retimed."""
    import requests

    cur_timing = SYSTEM_MODE_TIMING.get(current)
    if cur_timing is None:
        return False
    want_timing = "NTSC" if cfg.ultimate64.system.upper() == "NTSC" else "PAL"
    if cur_timing == want_timing:
        return False
    # Keep the analog chroma encoding the machine is already set for; over
    # HDMI it makes no difference either way.
    chroma = "ntsc" if current.startswith("NTSC") else "pal"
    target = SYSTEM_MODE_FOR[(want_timing, chroma)]
    try:
        api.put_config_item(SYSTEM_MODE_CATEGORY, SYSTEM_MODE_FIELD, target)  # type: ignore[attr-defined]
    except requests.RequestException as e:
        log.warning("sid_video_mode: could not set System Mode to %s: %s", target, e)
        return False
    restore[SYSTEM_MODE_FIELD] = current
    log.info(
        "sid_video_mode: System Mode %s -> %s (%s timing) for this run — live, "
        "volatile (reverts on power-cycle), restored at teardown. The HDMI "
        "output mode changes with it; your capture device has to re-lock. %s",
        current,
        target,
        want_timing,
        SYSTEM_MODE_BOOT_OVERRIDE_HINT,
    )
    return True


def restore_video_output(api: object, restore: dict[str, str] | None) -> None:
    """Put the video-output fields changed by `provision_video_output` back at
    teardown. No-op when nothing was provisioned. Best-effort — a failed restore
    just logs (the change was volatile anyway, so a power-cycle clears it)."""
    if not restore:
        return

    import requests

    for fieldname, value in restore.items():
        try:
            api.put_config_item(SYSTEM_MODE_CATEGORY, fieldname, value)  # type: ignore[attr-defined]
        except requests.RequestException as e:
            log.warning("video output: could not restore U64 %s = %s: %s", fieldname, value, e)
        else:
            log.info("video output: restored U64 %s = %s", fieldname, value)


def resolve_system(cfg: Config, api: object) -> None:
    """Settle `[ultimate64].system = "auto"` against the machine's live timing
    (`read_machine_timing`), and fold the result back into the already-built
    hardware profile.

    Must run after the backend exists rather than inside `make_backend`: the
    profile bakes `default_fps` + `host_sid_model` from the system at
    construction time, which is before there is any API to ask. So those fields
    are rebuilt in place once the answer is known.

    An explicitly configured system always wins — it stays the way to describe
    a machine nothing can read (`--skip-probe`, a backend with no read path, a
    KERNAL that never set its flag) — but it is checked against the live
    timing and a disagreement is warned about, because every timing constant
    in the run derives from this one field.
    """
    from .backend import resolve_host_sid_model

    profile = getattr(api, "profile", None)
    # Normalize once: load canonicalizes the spelling, but a Config built in
    # code skips load, and make_backend's own fold normalizes the same way —
    # see the comment there for why a bare comparison is a trap.
    configured = cfg.ultimate64.system.upper()
    if profile is None or cfg.debug.skip_probe:
        live, source = None, None
    else:
        live, source = read_machine_timing(api)
    if configured == "AUTO":
        if live is not None:
            log.info("[ultimate64].system = auto -> %s (read from the machine's %s)", live, source)
        else:
            if cfg.debug.skip_probe:
                why = "the machine is not asked under --skip-probe"
            elif source is None:
                why = f"the {getattr(profile, 'name', 'connected')} backend can't report it"
            else:
                why = f"could not read it from the machine's {source}"
            log.info(
                "[ultimate64].system = auto: PAL/NTSC timing unknown (%s) — "
                "assuming NTSC. Set it explicitly if that's wrong (every "
                "frame-rate and clock constant depends on it).",
                why,
            )
        cfg.override_for_run("ultimate64", "system", live or "NTSC")
    elif live is not None and live != configured:
        log.warning(
            "[ultimate64].system = %s but the machine's %s says %s timing. "
            "Frame rate, CPU clock and SID PLAY rate will all be computed for "
            "the wrong standard. Use 'auto', or fix one of the two.",
            configured,
            source,
            live,
        )

    if profile is None:
        return
    # The profile was built from the pre-resolution value.
    system = cfg.ultimate64.system.upper()
    host_model, host_model_assumed = resolve_host_sid_model(cfg.hardware.host_sid_model, system)
    if profile.host_sid_chips:
        host_model_assumed = False
    api.profile = dataclasses.replace(  # type: ignore[attr-defined]
        profile,
        system=system,
        default_fps=60.0 if system == "NTSC" else 50.0,
        host_sid_model=host_model,
        host_sid_model_assumed=host_model_assumed,
    )


def read_palette_definition(api: object) -> str | None:
    """The Ultimate's loaded palette filename, ``""`` for its built-in table, or
    None when the field can't be read (not a U64, query failed, older firmware).

    Distinguishing ``""`` from None is the point: the empty string is a positive
    answer that the firmware palette is in effect, None is no answer at all.
    """
    section, _data, err = fetch_config_section(
        api, SYSTEM_MODE_CATEGORY, field_hint=SYSTEM_MODE_FIELD
    )
    if err is not None or not section:
        return None
    value = section.get(PALETTE_FIELD)
    return value if isinstance(value, str) else None


def read_active_palette(api: object) -> tuple[tuple[int, int, int], ...] | None:
    """The 16 colors this Ultimate is driving right now, as a BGR table, or
    None when it can't say (older firmware, a backend with no memory bus, a
    failed read).

    Unlike `read_palette_definition` this answers with the colors themselves,
    so a machine carrying a custom .vpl reports what it actually emits.
    """
    if not all(hasattr(api, attr) for attr in ("read_memory", "write_memory", "flush")):
        return None
    rgb = uci.read_palette_rgb(api)  # type: ignore[arg-type]
    if rgb is None:
        return None
    return tuple((b, g, r) for r, g, b in rgb)


def live_palette_name(table: Sequence[Sequence[int]], source: str = "u64") -> str:
    """A name for a live-read palette that changes when its colors do.

    Two machines reporting different colors would otherwise both be called
    `u64-live`, and the ensemble mismatch warning names the two palettes it is
    comparing.
    """
    digest = hashlib.sha256(bytes(v & 0xFF for color in table for v in color)).hexdigest()
    return f"{source}-live:{digest[:6]}"


def detect_kawari(cfg: Config, api: object) -> kawari.Kawari | None:
    """The C64's VIC-II Kawari, asked once per run and kept as `api.kawari`
    for the palette and anything else that drives it. None for a stock
    VIC-II, under --skip-probe, on an Ultimate 64 (whose VIC is its own FPGA
    core) and on a backend that cannot read memory."""
    profile = getattr(api, "profile", None)
    found = None
    if (
        not cfg.debug.skip_probe
        and profile is not None
        and not getattr(profile, "supports_system_mode", False)
        and getattr(profile, "supports_read", False)
    ):
        found = kawari.probe(api)  # type: ignore[arg-type]
    if found is not None and found.info.configurable_rgb:
        found = _undo_a_dead_runs_palette(found)
    if found is not None:
        info = found.info
        log.info(
            "VIC-II Kawari: %s, firmware %d.%d, variant %r, capabilities $%02X",
            info.model,
            *info.version,
            info.variant,
            info.cap_lo,
        )
        api.kawari = found  # type: ignore[attr-defined]
    return found


def _undo_a_dead_runs_palette(found: kawari.Kawari) -> kawari.Kawari:
    """`found`, unless a run that ended early left its colors on it; then a
    `Kawari` whose palette is the one that run found, now back on the machine,
    so `host_palette = "auto"` and `[color].hardware_palette` both take it as
    the machine's own."""
    from c64cast.app.paths import kawari_palette_record_path

    from .hardware_palette import put_back_a_dead_runs_kawari_palette

    own = put_back_a_dead_runs_kawari_palette(found, kawari_palette_record_path())
    return found if own is None else own


def resolve_palette(cfg: Config, api: object) -> None:
    """Settle `[hardware].host_palette` and point the render pipeline at the
    colors this machine emits.

    Runs from the same place as `resolve_system` and for the same reason: what
    the machine reports about itself can only be read once the backend exists.
    Everything downstream reads the palette through
    :mod:`c64cast.video.palette`, so this is the one place that has to get it
    right — quantization, dither error diffusion, fades, and flicker-pair
    eligibility all measure distances against it.

    A configured value always wins, and is the only way to describe a machine
    that can't answer: a real C64 behind a TeensyROM+, or an Ultimate whose
    firmware predates the UCI palette command, where a custom .vpl lives in
    flash out of reach and host_palette has to point at a local copy of it.
    """
    import numpy as np

    from c64cast.video.palette import C64_PALETTE_BGR, active_host_palette_name, set_host_palette

    global _palette_resolved
    detect_kawari(cfg, api)
    name, table = _resolve_palette_table(cfg, api)
    if _palette_resolved:
        # The active palette is process-wide (see `palette.set_host_palette`),
        # so an ensemble of machines that render the 16 colors differently can
        # only be right about one of them.
        active = active_host_palette_name()
        if not np.array_equal(np.asarray(table, dtype=np.float32), C64_PALETTE_BGR):
            log.warning(
                "ensemble: this system's palette (%s) differs from the one "
                "already in effect (%s), and the color pipeline holds one "
                "palette for the whole process — keeping %s, so colors are "
                "matched against the wrong 16 on the other machine.",
                name,
                active,
                active,
            )
        return
    _palette_resolved = True
    set_host_palette(table, name=name)


def forget_resolved_palette() -> None:
    """Let the next `resolve_palette` settle the palette afresh, as the first
    system of a new session does."""
    global _palette_resolved
    _palette_resolved = False


def _resolve_palette_table(cfg: Config, api: object) -> tuple[str, Sequence[Sequence[int]]]:
    """``(name, BGR table)`` for this machine — see `resolve_palette`."""
    from c64cast.video.palette import HOST_PALETTES, resolve_host_palette

    configured = cfg.hardware.host_palette
    if configured != "auto":
        log.info("[hardware].host_palette = %s", configured)
        return configured, resolve_host_palette(configured)

    profile = getattr(api, "profile", None)
    is_u64 = profile is not None and getattr(profile, "supports_system_mode", False)
    if cfg.debug.skip_probe:
        log.debug("[hardware].host_palette = auto -> pepto (nothing asked under --skip-probe)")
        return "pepto", HOST_PALETTES["pepto"]
    if not is_u64:
        # Every other machine in reach is a real C64 — the Ultimate II+ and the
        # TeensyROM+ both drive one, and neither has a palette of its own — but
        # its VIC may be a Kawari, which can say what it drives.
        found: kawari.Kawari | None = getattr(api, "kawari", None)
        if found is not None:
            table = tuple((b, g, r) for r, g, b in found.info.palette_rgb)
            name = live_palette_name(table, source="kawari")
            log.info(
                "[hardware].host_palette = auto -> %s (live, Kawari as %s)",
                name,
                found.info.model,
            )
            return name, table
        log.debug("[hardware].host_palette = auto -> pepto (real VIC-II assumed)")
        return "pepto", HOST_PALETTES["pepto"]

    live = read_active_palette(api)
    if live is not None:
        name = live_palette_name(live)
        log.info("[hardware].host_palette = auto -> %s (live, read over UCI)", name)
        return name, live

    loaded = read_palette_definition(api)
    if loaded:
        log.warning(
            "[hardware].host_palette = auto: this Ultimate has the custom "
            "palette %r loaded, and did not answer the UCI read that would "
            "have returned it — assuming the built-in table instead, so colors "
            "will be matched against the wrong 16. Point host_palette at a "
            "local copy of that .vpl to fix it.",
            loaded,
        )
    log.info("[hardware].host_palette = auto -> u64 (built-in table)")
    return "u64", HOST_PALETTES["u64"]


# Whether resolve_palette has already set the process-wide palette this session.
_palette_resolved = False
