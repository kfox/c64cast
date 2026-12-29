"""Waveform scene — plays a SID file on the U64 and visualizes the three
SID voices' waveforms in real-time across the full screen.

The real SID chip plays the tune (``api.run_sid_player``). SID I/O is
write-only and reads of $D400-$D418 return open-bus zeros, so live register
state comes instead from ``SidHostEmu``, which runs the same file on a
host-side py65 6502 and traps $D4xx writes into a 25-byte shadow; the poll
thread reads that shadow at the tune's *effective PLAY rate* and feeds
``SIDEmulator``, which emits the per-frame oscilloscope traces.

Display is 320x200 hires bitmap: three strips of 56 rows, one pixel per column
per voice, with the bottom 24 rows carrying a title row (song title + composer)
and a metadata row ("SONG xx/yy" + copyright, then the SID's clock + chip; a
clock differing from the playback system shows as "PAL→NTSC"). Coloring is
``per_voice`` (a fixed color each) or ``per_waveform`` (by waveform select).

The scene runs until ``duration_s`` elapses — the SID-play endpoint surfaces no
"finished" signal — or until ``_check_end_of_tune`` sees ``END_SILENCE_S`` of
all-voice silence after the tune has sounded, whichever comes first. SHIFT
cycles to the next subtune on multi-song SIDs (see ``cycle_style``), skipping
subtunes the SongLengths DB flags as shorter than ``MIN_CYCLE_SUBTUNE_S``.

See docs/architecture/sid.md#waveformpy--sidemupy--sid_host_emupy--sid-oscilloscope-scene.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING

import numpy as np

from c64cast._pollthread import PollThread
from c64cast._teardown import run_teardown_steps
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_handlers import RING_BUFFER_ADDR, RING_BUFFER_END
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import (
    CIA2,
    CPU,
    D018_HIRES_PAGE_A,
    SCREEN,
    SID,
    VIC_BANK_0,
    VIC_BANK_2,
    RegionID,
)
from c64cast.scenes.file_rotation import FileRotation
from c64cast.scenes.modulation import MusicModulation
from c64cast.scenes.scenes import Scene
from c64cast.video.palette import C64_COLORS

from .emusid_mixer import apply_emusid_model, apply_emusid_routing
from .sid_autoconfig import plan_model_config_for_header, required_models_for
from .sid_hold import SidHold

# Several of these are re-exported for back-compat: tests/test_waveform.py
# imports parse_sid_header / _play_bank_for_footprints from this module.
from .sid_host_emu import (
    ANALYSIS_BUDGET_S,
    MAX_SID_HEADER_BYTES,
    PREFLIGHT_TICKS,
    FootprintSample,
    HostEmuBudget,
    SidHostEmu,
    _overlaps,
    _play_bank_for_footprints,
    _sid_payload_extent,
    analyze_placement,
    backlog_outlasts_grace,
    describe_pass_cost,
    detect_play_rate_hz,
    detect_sid_addresses,
    init_truncation_notice,
    parse_sid_header,
    play_preflight_failure,
    ram_play_access_footprint,
    ram_write_footprint,
    run_catchup_passes,
    sustainable_poll_period_s,
)
from .sid_hw_config import (
    SidHwSession,
    apply_config,
    apply_sid_map,
    detect_socket_models,
)
from .sid_panning import apply_panning, sources_for_addresses
from .sid_resolved import host_chip_fit, log_resolved_audio
from .sid_volume import apply_volume
from .sidemu import (
    ACCUMULATOR_RANGE,
    ENV_SILENCE_EPS,
    SID_REG_COUNT,
    SIDEmulator,
    primary_waveform,
)

# The 3-voice oscilloscope renderer lives in voice_scope.py so MidiScene can
# share it.
from .voice_scope import (
    CELL_PX,
    LEFT_ARROW_SCREEN_CODE,
    META_ROW,
    METADATA_TEXT_COLOR,
    RANDOM_PERSISTENCE,
    TIME_BASE_WALLCLOCK,
    TITLE_ROW,
    TITLE_TEXT_COLOR,
    VoiceScopeRenderer,
    _layout_lr,
    _mirror_glyph_h,
    blank_bitmap_display,
    restore_vic_bank_0,
)

if TYPE_CHECKING:
    from .asid_sidmap import SidMap
    from .songlengths import LengthsDB

log = logging.getLogger(__name__)

# Placeholder swapped for the mirrored right-arrow glyph by _paint_metadata_row.
# sid_host_emu._decode_header_text keeps header text from carrying it.
_SYSTEM_MISMATCH_ARROW = "\x01"

# Bank 1 display addresses. The audio ring at $4000-$5FFF is dormant during a
# waveform scene (setup() stops it), so bank 1 is usable — but its low half is
# typically covered by the SID payload, so the bitmap goes at $6000 (bank+$2000)
# and the screen matrix at $5400 (bank+$1400), above a payload ending below
# $6000.
_BANK1_SCREEN = 0x5400
_BANK1_BITMAP = 0x6000
D018_BANK1 = 0x58  # matrix nibble 5 ($1400) + bitmap bit 3 ($2000)

# Cleared before a hard-relaunch cycle (see cycle_style) to mimic a C64 reset's
# RAMTAS, which zeroes $0002-$03FF: some tunes leave scratch here that the next
# subtune's INIT mis-reads. $00/$01 (the CPU port) are left alone. HW-verified
# necessary on Times of Lore.
_LOW_RAM_CLEAR_LO = 0x0002
_LOW_RAM_CLEAR_HI = 0x0400  # exclusive

# Candidate VIC banks in preference order: (screen_base, bitmap_base,
# dd00_value, d018_value). Bank 1 is the last resort (Galway's Times of Lore
# subtunes 2-11 put live song data in bank 2's $B400, leaving only bank 1 free).
# Bank 3 ($C000-$FFFF) overlaps I/O and the player/audio handlers, so it is
# omitted.
_DISPLAY_BANKS = (
    (VIC_BANK_0.SCREEN, VIC_BANK_0.BITMAP, CIA2.PORT_A_BANK_0, D018_HIRES_PAGE_A),
    (VIC_BANK_2.SCREEN, VIC_BANK_2.BITMAP, CIA2.PORT_A_BANK_2, D018_HIRES_PAGE_A),
    (_BANK1_SCREEN, _BANK1_BITMAP, CIA2.PORT_A_BANK_1, D018_BANK1),
)

# Upper bound on subtunes scanned by _choose_unified_display_layout. Each costs
# one host-emu footprint run (~0.25 s typically), and this cap bounds the
# *count* only — the seconds are bounded by sid_host_emu.ANALYSIS_BUDGET_S,
# which setup() opens once and threads through the whole scan. Above the cap,
# setup() keeps the per-subtune relocation behavior, which may move the display
# bank mid-cycle. Times of Lore (11 songs) fits.
_UNIFIED_LAYOUT_MAX_SONGS = 16


def _bank_payload_feasible(
    payload_lo: int, payload_hi: int, screen_base: int, bitmap_base: int
) -> bool:
    """True when the SID payload alone clears a bank's screen + bitmap
    regions (a cheap, footprint-free pre-check used by _load_sid_file)."""
    return not (
        _overlaps(payload_lo, payload_hi, screen_base, SCREEN.N_CELLS)
        or _overlaps(payload_lo, payload_hi, bitmap_base, SCREEN.BITMAP_BYTES)
    )


def _held_back_reason(exhausted: bool, examined: int, n: int) -> str:
    """Why the walk fell back to a candidate it had passed over.

    Three endings, not two. `_MAX_CYCLE_CANDIDATES` caps the walk at 16, so on
    a tune with more subtunes than that the loop can run out of iterations with
    candidates never looked at — and saying "no later candidate offered a whole
    one" there asserts something about subtunes nothing sampled."""
    if exhausted:
        return "the analysis budget ran out first"
    if examined < n - 1:
        return f"the walk stopped after {examined} of {n - 1} candidates"
    return "no later candidate offered a whole one"


def _partial_footprint_names(write_complete: bool, access_complete: bool) -> str:
    """Which footprint(s) came back a prefix, for the log line that says why
    the PLAY `$01` bank fell back to the address heuristic. Both can be, and
    naming only the write side understates the reason."""
    partial = [
        name
        for name, complete in (("write", write_complete), ("PLAY-access", access_complete))
        if not complete
    ]
    return " and ".join(partial)


def _any_display_bank_fits_payload(payload_lo: int, payload_hi: int) -> bool:
    """True when at least one candidate VIC bank's display regions clear the
    payload. Used by _load_sid_file to refuse only the truly hopeless tunes
    (payload covers every bank's display) — the footprint-aware bank choice
    is deferred to _choose_display_layout at setup()."""
    return any(
        _bank_payload_feasible(payload_lo, payload_hi, s, b) for s, b, _, _ in _DISPLAY_BANKS
    )


def _choose_display_layout(
    payload_lo: int, payload_hi: int, footprint: bytes | bytearray
) -> tuple[int, int, int, int]:
    """Pick (screen_base, bitmap_base, dd00, d018) for the waveform display.

    Returns the first candidate VIC bank whose screen + bitmap regions are
    clear of both the SID payload and the tune's runtime access footprint
    (`footprint` should be the PLAY read+write footprint from
    [ram_play_access_footprint] — a region PLAY merely *reads*, like Galway's
    per-song data at $B400, is live and must not be painted over). Raises
    ValueError when no bank is free. See _DISPLAY_BANKS."""
    for screen_base, bitmap_base, dd00, d018 in _DISPLAY_BANKS:
        screen_hi = screen_base + SCREEN.N_CELLS
        bitmap_hi = bitmap_base + SCREEN.BITMAP_BYTES
        blocked = (
            _overlaps(payload_lo, payload_hi, screen_base, SCREEN.N_CELLS)
            or _overlaps(payload_lo, payload_hi, bitmap_base, SCREEN.BITMAP_BYTES)
            or any(footprint[screen_base:screen_hi])
            or any(footprint[bitmap_base:bitmap_hi])
        )
        if not blocked:
            return screen_base, bitmap_base, dd00, d018
    raise ValueError(
        f"waveform: SID payload ${payload_lo:04X}-${payload_hi:04X} plus its "
        f"runtime footprint leave no free VIC bank for the display (tried "
        f"bank 0 $0400/$2000, bank 2 $8400/$A000, bank 1 $5400/$6000)"
    )


def _choose_unified_display_layout(
    sid_bytes: bytes,
    payload_lo: int,
    payload_hi: int,
    num_songs: int,
    budget: HostEmuBudget,
) -> tuple[int, int, int, int] | None:
    """Pick ONE VIC bank free for the UNION of every subtune's PLAY-access
    footprint, so SHIFT-cycling never has to relocate the display.

    Per-subtune `_choose_display_layout` (the fallback) can land different
    subtunes on different banks — Galway's Times of Lore puts song 1 on bank
    2 (bank 2 is free for *its* footprint and ranks ahead of bank 1) but
    songs 2-11 on bank 1 (they read per-song data from bank 2's $B400). The
    bank move during a live cycle glitches the matrix (garbled text). If a
    single bank clears the OR of all subtunes' PLAY footprints, using it for
    every subtune means the display is fixed for the whole tune and cycling
    only ever repaints — no $DD00/$D018 move.

    Returns the shared layout, or None when no single bank fits all subtunes
    (caller falls back to per-subtune `_choose_display_layout`). Cost is one
    host-emu footprint run per subtune, all charged to the caller's shared
    `budget`; the caller also bounds the song count.

    Returns None as soon as any subtune's footprint is incomplete, or the
    budget runs out mid-scan. The pin is only sound if the union really covers
    every subtune: it *suppresses* the per-subtune re-check in
    `_cycle_pick_candidate`, so a union built from a prefix of one subtune's
    behavior would silently paint the bitmap over live song data for the whole
    tune. Falling back to the per-subtune choice costs nothing but a possible
    bank move on a SHIFT."""
    union = np.zeros(0x10000, dtype=np.uint8)
    for song in range(1, num_songs + 1):
        sample = ram_play_access_footprint(sid_bytes, song=song, budget=budget)
        if not sample.complete:
            log.info(
                "waveform: no unified display bank — subtune %d/%d's PLAY footprint is "
                "only a partial sample, so the union can't be trusted for the others; "
                "choosing the display bank per subtune instead",
                song,
                num_songs,
            )
            return None
        union |= np.frombuffer(bytes(sample.ram), dtype=np.uint8)
    try:
        return _choose_display_layout(payload_lo, payload_hi, union.tobytes())
    except ValueError:
        return None


class WaveformScene(VoiceScopeRenderer, Scene):
    WANTS_AUDIO_LOCK = True

    # SHIFT-cycle "is this subtune worth showing" floor: many SIDs carry game
    # SFX as their tail subtunes (1-3 s blips). Applies only on SHIFT, and only
    # when the user did not pin duration_s.
    MIN_CYCLE_SUBTUNE_S = 5.0

    # Every voice envelope, on every chip, below sidemu.ENV_SILENCE_EPS for
    # END_SILENCE_S, after the tune has sounded at least once, ends the scene.
    # The window is generous so brief musical rests do not trip it.
    END_SILENCE_S = 6.0

    FALLBACK_DURATION_S = 180.0

    # The gate itself is sid_host_emu.play_preflight_failure, shared with
    # SidFileAudioSource; this scene runs it against the live `_host_emu` it is
    # about to render from rather than a throwaway. Aliasing PREFLIGHT_TICKS
    # keeps the tuning constant from drifting between the two callers.
    _PLAY_PREFLIGHT_TICKS = PREFLIGHT_TICKS

    # Upper bound on subtunes the SHIFT-cycle walk footprints before taking the
    # first candidate. Each rejected candidate costs a full
    # ram_play_access_footprint on the main render thread, and `num_songs` is a
    # raw 16-bit header field nothing else bounds.
    _MAX_CYCLE_CANDIDATES = 16

    # Upper bounds on one poll-thread wakeup's catch-up work (see _poll_regs).
    # The tick count bounds the burst after a long stall: a py65 PLAY pass is
    # ~0.2 ms for an ordinary tune, so 120 ticks (~2 s of music) cost ~25 ms, and
    # normal startup catch-up is 6-18 ticks. A count is not a time budget, and
    # the tune sets both the cost of a tick (a legal PLAY measured 15.8 ms, so
    # the same batch is 1.9 s) and the rate it is sized against (play_rate_hz
    # honors a CIA #1 Timer A latch up to 8x the video rate). So the batch also
    # stops once it has spent this fraction of one poll period.
    _MAX_CATCHUP_TICKS = 120
    _MAX_CATCHUP_PERIOD_FRACTION = 0.5

    def __init__(
        self,
        api: C64Backend,
        audio: AudioStreamer | None,
        file: str,
        song: int = 0,
        duration_s: float | None = None,
        target_fps: float | None = None,
        system: str = "NTSC",
        color_mode: str = "per_voice",
        voice_colors: list | None = None,
        waveform_colors: dict | None = None,
        time_base: str = TIME_BASE_WALLCLOCK,
        auto_cycles: float = 4.0,
        persistence: str = "off",
        scroll_columns: int | list[int] = 0,
        reg_poll_hz: float | None = None,
        songlengths_db: LengthsDB | None = None,
        sid_model: str = "auto",
        sid_panning: Sequence[int | str] | None = None,
        sid_volume: Sequence[int | str] | None = None,
        sid_play_rate: str | float | None = None,
    ):
        """Initialize the scene.

        file: a `resolve_file_spec` spec — single .sid path, a directory,
              a glob, or a comma-separated combination. A multi-entry pool
              picks a random candidate at each `setup()` (so single-scene
              loops rotate through the pool); a single literal path stays
              deterministic. Candidates whose payload overlaps the hires
              bitmap or screen RAM area are skipped at pick time with a
              log — bounded retries before the scene aborts.
        duration_s: if None, looks up the subtune's length in the
                    SongLengths DB (if provided); else defaults to 180s.
        songlengths_db: optional preloaded LengthsDB instance for
                    auto-duration lookup. See c64cast/sid/songlengths.py.
        time_base / auto_cycles / persistence / scroll_columns: see
                    PERSISTENCE_ECHOES and the per-voice render loop in
                    _render_hires(). Defaults match the redraw-from-scratch
                    wallclock-locked behavior of the prior implementation.
        """
        from c64cast.app.scene_factory import SID_EXTS, resolve_file_spec

        # Stashed so each setup() can re-pick and cycle_style() can re-resolve
        # the per-song duration the same way __init__ does the first one.
        self.file_spec = file
        self._song_arg = song
        self.songlengths_db = songlengths_db
        # 0 is the config's "run until stopped". Resolved here, not only by
        # build_scene's later `duration_s = inf`, which would otherwise differ
        # from the derived 0.0 and pass for a live DURATION change.
        self._explicit_duration_s = math.inf if duration_s == 0 else duration_s
        # "auto"/"6581"/"8580"/"off", already resolved to a plain string by
        # sid_autoconfig.resolve_sid_model_cfg. See _apply_sid_hw_config.
        self._sid_model = sid_model
        # [ultimate64].sid_panning — empty/None means the auto spread.
        self._sid_panning = list(sid_panning or ())
        # [ultimate64].sid_volume — empty/None means "0 dB for a source that
        # would otherwise be inaudible, leave a deliberate level alone".
        self._sid_volume = list(sid_volume or ())
        # The pool picker needs the backend profile and runs before
        # super().__init__ has set self.api.
        self._pick_api = api

        # (file, subtune) pairs whose truncated INIT has been reported. Declared
        # before the load below, which is what fills it.
        self._init_truncation_reported: set[tuple[str, int]] = set()

        # Raises on a bad spec (mirroring validate_scene_cfg) and when every
        # candidate fails the payload-extent check. setup() re-picks from a fresh
        # rescan, so directory contents can change between iterations.
        self._candidates = resolve_file_spec(file, SID_EXTS, label="waveform")
        self._rotation = FileRotation()
        self._host_fits: list[str] = []
        self._pick_and_load_sid()
        # A pool's setup() picks again, so this tune has not had its turn.
        self._rotation.forget()

        name = self.header.name.strip() or os.path.splitext(os.path.basename(self._sid_file))[0]
        super().__init__(api, audio, None, f"SID: {name} #{self.song}")
        # prepare_next() already picked+loaded this iteration's tune, so setup()
        # skips the re-pick. See VideoScene._prepared.
        self._prepared = False
        # Whether the loaded tune is a pick a re-run setup() may keep; a failed
        # re-pick leaves the previous tune loaded, which is rolled again.
        self._pick_held = True

        # Default target_fps: HALF the video rate, and an exact submultiple of it
        # so the wallclock phase-lock stays clean. It halves the per-frame DMA
        # write volume: three voice bitmap strips nearly all change every frame,
        # so full rate is ~170 writes/s, right at the ~200/s DMA ceiling. HW-verified 2026-06-09: at
        # ~170/s into a bank-2-relocated display ($A000-$BFFF) the U64
        # power-cycles itself mid-tune (Times_of_Lore); at half rate (~90/s) the
        # same tune plays its full length. Still reproduces on firmware 3.15a
        # (FPGA 125, 2026-10-03). See docs/caveats.md. The host-emu poll
        # rate is independent and stays at the full video rate.
        if target_fps is None:
            target_fps = 25.0 if system.upper() == "PAL" else 30.0
        self.target_fps = float(target_fps)
        self.system = system
        self._set_derived_duration(float(self._resolve_duration_for_current_sid()))
        # One displayed row of waveform covers exactly one display frame of audio
        # time (frame_time_s), locking the trace's visible phase to wall-clock.
        self._init_scope_knobs(
            color_mode=color_mode,
            voice_colors=voice_colors,
            waveform_colors=waveform_colors,
            time_base=time_base,
            auto_cycles=auto_cycles,
            persistence=persistence,
            scroll_columns=scroll_columns,
            frame_time_s=1.0 / self.target_fps,
        )

        # One SIDEmulator + scope window per SID chip the tune drives, rebuilt on
        # every setup() pick.
        self._reg_buf: bytes | None = None
        self._reg_lock = threading.Lock()
        self._rebuild_scope_for_sids()
        # Snapshotted before the address map changes, restored on teardown.
        self._sid_session = SidHwSession(self.api)
        self._hold = SidHold(self.api)
        # The host emulator must advance the song at the SAME rate the real
        # machine calls PLAY or the scope drifts out of sync with the audio: the
        # video rate for a vsync tune, its own faster rate for a CIA-timed
        # multispeed one, resolved per tune in _resolve_poll_rate(). Pinning
        # reg_poll_hz pins the rate but does not disable the probe, which is also
        # what prices a PLAY pass for the poll-period floor.
        self._user_reg_poll_hz = reg_poll_hz
        # Surfaced in the metadata row alongside the SID's composed-for standard
        # so a mismatch is visible.
        self._system = "PAL" if system.upper() == "PAL" else "NTSC"
        self._sid_play_rate = sid_play_rate
        # NOT the video frame rate: a vsync tune's PLAY rides the kernal jiffy
        # IRQ, ~60 Hz on both standards unless [ultimate64].sid_play_rate retunes
        # it. The backend does the retuning and is the authority; re-read in
        # setup() once the rate is settled.
        self._video_hz = api.sid_vsync_play_rate_hz()
        # The poll thread derives its PLAY-tick count from wall-clock elapsed
        # since the real SID started, not from the number of poll wakeups.
        self._sid_start_time = 0.0
        self._ticks_done = 0
        # One-shot latch for _warn_catchup_behind: the condition persists for as
        # long as the tune does, so it must not log per wakeup. Re-armed wherever
        # a new tune or subtune starts, since the next one's PLAY may be
        # affordable where this one's was not.
        self._catchup_warned = False
        self._resolve_poll_rate()

        self.start_time = 0.0
        # Armed only once the tune has produced sound, so a short non-looping
        # subtune does not hold a frozen flat scope for the rest of duration_s.
        self._ever_sounded = False
        self._silence_since: float | None = None

        # Resolved per tune in setup() by _choose_display_layout and per subtune
        # in cycle_style(); relocates off bank 0 when the payload or footprint
        # occupies its display.
        self._screen_base: int = VIC_BANK_0.SCREEN
        self._bitmap_base: int = VIC_BANK_0.BITMAP
        self._dd00: int = CIA2.PORT_A_BANK_0
        self._d018: int = D018_HIRES_PAGE_A
        # One display bank free for the UNION of every subtune's PLAY footprint,
        # so SHIFT-cycling never relocates the display — a live bank move garbles
        # the matrix. None = no single bank fits all subtunes, so the per-subtune
        # relocation fallback applies. _unified_layout_for caches the SID path so
        # a re-setup() with an unchanged pick does not recompute.
        self._unified_layout: tuple[int, int, int, int] | None = None
        self._unified_layout_for: str | None = None
        # Whether the song currently playing needs $01=$36 (BASIC out) for its
        # PLAY — i.e. it reads live data from RAM under BASIC ROM. cycle_style
        # uses this to decide between the fast in-place cue and a hard relaunch:
        # entering the $36 group from a $37 song needs the relaunch; cycling
        # within the group (or back out to a $37 song) works via cue. Set by
        # setup() and cycle_style. See cycle_style.
        self._current_needs_basic_out: bool = False

    # Bounded so a directory full of bad SIDs surfaces as a hard failure instead
    # of a silent retry.
    _MAX_PICK_ATTEMPTS = 8

    def _resolve_candidates(self) -> list[str]:
        """Re-resolve the spec at setup time so directory contents can
        change between iterations (newly dropped SIDs are picked up)."""
        from c64cast.app.scene_factory import SID_EXTS, resolve_file_spec

        return resolve_file_spec(self.file_spec, SID_EXTS, label="waveform")

    def _load_sid_file(self, path: str, budget: HostEmuBudget | None = None) -> None:
        """Load + parse + validate one SID at `path`. Raises ValueError on
        any rejection (header parse, song-out-of-range, payload overlap).
        On success sets self._sid_file, self.sid_bytes, self.header,
        self.song, self._host_emu and self._song_num_width.

        `budget` is the pool walk's shared analysis budget — see
        _pick_and_load_sid."""
        if not os.path.exists(path):
            raise ValueError(f"waveform: SID file not found: {path}")
        with open(path, "rb") as f:
            sid_bytes = f.read()
        header = parse_sid_header(sid_bytes)
        if self._song_arg < 0 or (self._song_arg > header.num_songs and self._song_arg != 0):
            raise ValueError(
                f"waveform: song {self._song_arg} out of range "
                f"0..{header.num_songs} for {os.path.basename(path)}"
            )
        # The cheap payload-only pre-filter, so a bad candidate can be skipped in
        # a multi-file pool; the footprint-aware bank choice happens at setup().
        # Only a tune spanning every bank (e.g. Last_Ninja_2 $2700-$CF8F) is
        # hopeless. See _DISPLAY_BANKS.
        payload_lo, payload_hi = _sid_payload_extent(sid_bytes)
        if not _any_display_bank_fits_payload(payload_lo, payload_hi):
            raise ValueError(
                f"waveform: SID payload ${payload_lo:04X}-${payload_hi:04X} "
                f"overlaps the display regions of every candidate VIC bank "
                f"(bank 0 $0400/$2000, bank 2 $8400/$A000, bank 1 $5400/$6000); "
                f"WaveformScene can't place the bitmap + screen RAM without "
                f"clobbering the tune. Pick a smaller SID."
            )

        self._sid_file = path
        self.sid_bytes = sid_bytes
        self.header = header
        self.song = self._song_arg if self._song_arg > 0 else header.start_song
        # From the PSID header, raised by an ``_NSID.sid`` filename hint.
        # See detect_sid_addresses.
        self._sid_addresses = detect_sid_addresses(path, sid_bytes)
        self._n_sids = len(self._sid_addresses)
        self._host_emu = self._build_host_emu(self.song, budget)
        self._report_init_truncation(self._host_emu, self.song)
        # Recomputed so a multi-pick scene gets the right padding per SID.
        self._song_num_width = len(str(max(self.header.num_songs, 1)))

    def _build_host_emu(self, song: int, budget: HostEmuBudget | None = None) -> SidHostEmu:
        """Build the parallel host emulator for `song` and pre-flight its PLAY.

        Raises ValueError when PLAY bails out of its budget on every one of
        `_PLAY_PREFLIGHT_TICKS` passes: such a tune spins on a raster/IRQ this
        pure-Python 6502 never provides, so the scope can't render it faithfully
        AND the C64-side player would hang — its `SEI; JSR init` sits with IRQs
        masked, so the kernal IRQ never fires, $028D stops updating, and the
        machine goes dead/silent (the Hollywood Poker Pro failure). A tune whose
        PLAY merely uses an opcode py65 can't execute is NOT refused here — see
        sid_host_emu.play_preflight_failure for why, and FootprintSample for
        what it does cost such a tune.

        Every construction site goes through here — the initial load, the
        SHIFT cue, and the $37→$36 hard relaunch — because INIT and PLAY are
        separate 6502 entry points per subtune: song 1 passing the gate says
        nothing about song 2, and the cue path used to re-INIT the real
        machine on an ungated subtune.

        The pre-flight leaves the emulator advanced by however many passes it
        took to reach a verdict. That head start is cosmetically irrelevant to
        the scope and not worth a rebuild.

        `budget` charges the INIT and the pre-flight passes to the caller's
        analysis budget. A pool walk passes one, because the per-pass cycle cap
        alone let a directory of crafted tunes cost ~1.1 s per candidate for
        _MAX_PICK_ATTEMPTS candidates on the thread that draws frames."""
        emu = SidHostEmu(self.sid_bytes, song=song, sid_bases=self._sid_addresses, budget=budget)
        refusal = play_preflight_failure(emu, self._PLAY_PREFLIGHT_TICKS, budget)
        if refusal is not None:
            raise ValueError(
                f"waveform: {os.path.basename(self._sid_file)} song {song} {refusal}. Refused."
            )
        return emu

    def _report_init_truncation(self, emu: SidHostEmu, song: int) -> None:
        """Say once that a subtune is being rendered from a truncated INIT.

        Called only where a tune is committed to — after `_load_sid_file`'s
        emulator is the scene's, and after a SHIFT cue's replacement survives
        its pre-flight — and never from `_build_host_emu`. The pool walk calls
        that once per candidate under one shared budget, so warning there
        announced tunes the walk then discarded, and blamed a later candidate
        for an INIT that capped because earlier candidates had spent the
        budget.

        Deduped per (file, subtune) because the SHIFT cue rebuilds the
        emulator every time it is pressed, and the same cue re-pressed is the
        same fact. A different subtune is a different INIT and does get its
        own line. Same reason `_report_undecodable_opcode` warns once per
        emulator: the pre-flight alone runs 50 passes.
        """
        notice = init_truncation_notice(emu)
        if notice is None:
            return
        key = (self._sid_file, song)
        if key in self._init_truncation_reported:
            return
        self._init_truncation_reported.add(key)
        log.warning(
            "waveform: %s song %d: %s; the scope may not match what the SID plays",
            os.path.basename(self._sid_file),
            song,
            notice,
        )

    def _host_fit_of(self, path: str) -> bool | None:
        """One candidate's host-chip verdict from its PSID header alone, or
        None when the machine declares nothing to judge against.

        Only the header is read (`MAX_SID_HEADER_BYTES`), so ordering a large
        directory costs a few hundred short reads rather than loading every
        tune. A file that can't be read or parsed counts as a miss: it is going
        to fail `_load_sid_file` too, and sorting it to the back means the real
        error is reported by the loader that can describe it properly."""
        try:
            with open(path, "rb") as f:
                head = f.read(MAX_SID_HEADER_BYTES)
            header = parse_sid_header(head)
            addresses = detect_sid_addresses(path, head)
        except (OSError, ValueError):
            return False
        required = required_models_for(self._sid_model, header.sid_models, len(addresses))
        return host_chip_fit(self._pick_api, addresses, required)

    def _order_by_host_fit(self, pool: list[str]) -> list[str]:
        """Apply `[hardware].host_sid_tune_match` to an already-shuffled pool —
        tunes the machine's own SID chips can play as authored first
        ("prefer"), or those alone ("require").

        "require" still falls back to the full pool when nothing fits, with a
        warning. A mis-declared machine (or a directory of tunes for a chip
        model the user doesn't have) is a configuration mistake, and degrading
        to today's behavior surfaces it as a line in the log instead of a scene
        that can never start."""
        self._host_fits = []
        mode = getattr(self._pick_api.profile, "host_sid_tune_match", "off")
        if mode == "off" or len(pool) < 2:
            return pool
        fits: list[str] = []
        misses: list[str] = []
        for path in pool:
            fit = self._host_fit_of(path)
            if fit is None:
                # No-opinion is a property of the machine's declarations rather
                # than of this tune, so the first candidate settles it for all.
                return pool
            (fits if fit else misses).append(path)
        if not misses:
            return pool
        if fits:
            log.info(
                "waveform: host_sid_tune_match=%s — %d of %d candidates play as "
                "authored on this machine's own SID chips",
                mode,
                len(fits),
                len(pool),
            )
            # The misses may never play, so the fits keep a round of their own.
            fits = self._host_fits = self._rotation.order(fits)
            return fits if mode == "require" else fits + misses
        log.warning(
            "waveform: host_sid_tune_match=%s but none of the %d candidates match "
            "this machine's declared SID chips — playing an unmatched tune rather "
            "than nothing; check [hardware].host_sid_chips / host_sid_model against "
            "the chips actually fitted",
            mode,
            len(pool),
        )
        return pool

    def _pick_and_load_sid(self) -> None:
        """Re-resolve the spec, load the next candidate in rotation. Retries
        on ValueError up to _MAX_PICK_ATTEMPTS with the offending file
        removed from the shuffled pool. Raises if every attempt fails.

        The shuffle happens before `_order_by_host_fit` so that mode's grouping
        is a bias on top of a random order, not a reordering that would make one
        tune the deterministic pick for a whole class of machines.

        ONE analysis budget covers the whole walk, not one per candidate. Each
        candidate costs an INIT plus _PLAY_PREFLIGHT_TICKS PLAY passes, and the
        tune sets what those cost — a directory of crafted tunes measured ~1.1 s
        each, so _MAX_PICK_ATTEMPTS of them bound the walk only at ~8.8 s. With
        a shared budget, a pool that expensive runs out of candidates instead of
        running out of the show; the raise below is the same "none could be
        loaded" the caller already handles."""
        self._candidates = self._resolve_candidates()
        pool = self._order_by_host_fit(self._rotation.order(self._candidates))
        budget = HostEmuBudget()
        last_error: Exception | None = None
        for path in pool[: self._MAX_PICK_ATTEMPTS]:
            self._rotation.take(path)
            try:
                self._load_sid_file(path, budget)
            except ValueError as e:
                log.warning("waveform: skipping %s: %s", os.path.basename(path), e)
                last_error = e
                continue
            if len(self._candidates) > 1:
                log.info(
                    "waveform: picked %s from %d candidates",
                    os.path.basename(path),
                    len(self._candidates),
                )
            return
        # Re-raise the last error so the caller sees a real message rather than
        # a generic "no SID loaded".
        raise ValueError(
            f"waveform: file spec {self.file_spec!r} resolved to "
            f"{len(self._candidates)} candidate(s) but none could be "
            f"loaded; last error: {last_error}"
        )

    def _rebuild_scope_for_sids(self) -> None:
        """(Re)build one SIDEmulator + scope window per SID chip the current
        tune drives, and reflow the split scope. Called from __init__ and each
        setup() after the tune is (re-)picked — a different tune may need a
        different chip count. Single-SID → one window (identity render, byte-for
        byte the pre-multi-SID output). The scope's ``_render_voice_fast`` samples
        window ``c`` from ``self._emulators[c]``; ``self.emulator`` stays the
        primary ($D400) chip for the single-window/back-compat paths."""
        n = self._n_sids
        self._emulators = [SIDEmulator(system=self.system) for _ in range(n)]
        self.emulator = self._emulators[0]
        self._set_window_count(n)
        # -1 forces the first paint.
        self._last_window_wave: list[list[int]] = [[-1] * n for _ in range(3)]

    def _adopt_live_duration(self) -> None:
        """Make a `duration_s` set from the live menu the explicit duration,
        so the next song's length lookup leaves it alone, as it leaves a
        configured one. A later live change replaces it the same way, whether
        the explicit value came from the config or an earlier live change."""
        if self._duration_set_live():
            self._explicit_duration_s = self.duration_s

    def _resolve_duration_for_current_sid(self) -> float:
        """Compute the playback duration for self.sid_bytes + self.song.
        Order: explicit user duration_s > songlengths DB > fallback default."""
        if self._explicit_duration_s is not None:
            return float(self._explicit_duration_s)
        if self.songlengths_db is not None:
            looked_up = self.songlengths_db.lookup(self.sid_bytes, self.song)
            if looked_up is not None:
                log.info(
                    "waveform: songlengths matched %s #%d → %.1fs",
                    os.path.basename(self._sid_file),
                    self.song,
                    looked_up,
                )
                return float(looked_up)
            # A DB is configured but this tune is not in it. "No DB at all" is
            # the expected silent state for anyone without HVSC's SongLengths.md5.
            log.warning(
                "waveform: %s #%d not found in songlengths DB — using %.0fs fallback duration",
                os.path.basename(self._sid_file),
                self.song,
                self.FALLBACK_DURATION_S,
            )
        return self.FALLBACK_DURATION_S

    @property
    def wled_label(self) -> str:
        # An unnamed multi-entry pool re-picks each setup(), so self.name is a moving
        # target: a stable pool label keeps the WLED dropdown from churning and
        # keeps a preset named from it from promising one tune.
        if len(self._candidates) > 1 and not self.name_pinned:
            return "SID: random pool"
        return self.name

    def _repick_sid(self) -> bool:
        """Multi-entry pool: re-pick + load a tune so directories rotate
        between iterations, then refresh derived state (duration, title row,
        content name — with the SID's embedded title, extension-stripped
        basename fallback) to reflect it. Returns False if every candidate
        was rejected / the directory is now empty."""
        self._adopt_live_duration()
        self._pick_held = False
        try:
            self._pick_and_load_sid()
        except ValueError as e:
            self.report_setup_failure(log, "waveform: %s", e)
            return False
        self._pick_held = True
        self._set_derived_duration(float(self._resolve_duration_for_current_sid()))
        name = self.header.name.strip() or os.path.splitext(os.path.basename(self._sid_file))[0]
        self.name_after_content(f"SID: {name} #{self.song}")
        return True

    def prepare_next(self) -> None:
        """Pick + load the upcoming tune now (multi-entry pools only) so the
        preceding interstitial shows the real SID title rather than the
        previously-played tune. setup() consumes this pick — the SID isn't
        loaded twice."""
        if len(self._candidates) > 1 and self._repick_sid():
            self._prepared = True

    def keep_pick_for_resetup(self) -> None:
        self._prepared = self._pick_held

    def play_next_file(self) -> bool:
        rotating = self._host_fits if self._sid_file in self._host_fits else self._candidates
        if not self._pick_held or len(rotating) < 2:
            return False
        self.is_done = True
        return True

    def setup(self):
        self.is_done = False
        # A single-entry pool keeps __init__'s pick and any cycle_style mutation
        # of self.song: re-loading the same SID would reset the subtune to
        # start_song on every repeat.
        if self._prepared:
            self._prepared = False
        elif len(self._candidates) > 1 and not self._repick_sid():
            super().setup()
            self.is_done = True
            return
        self.start_time = time.time()
        # Before any painting: a pool re-pick may have loaded a tune with a
        # different chip count.
        self._rebuild_scope_for_sids()
        self._ever_sounded = False
        self._silence_since = None
        overlay_names = [getattr(ov, "name", type(ov).__name__) for ov in self.overlays]
        ov_str = ", ".join(overlay_names) if overlay_names else "no overlays"
        # So a `persistence = "random"` config leaves a trace of the pick.
        persist_label = self.persistence
        if self.persistence_config == RANDOM_PERSISTENCE:
            persist_label = f"{self.persistence} (random)"
        log.info(
            "scene %r: SID color_mode=%s duration=%.1fs @ %.0ffps "
            "time_base=%s persistence=%s scroll=%s [%s]",
            self.name,
            self.color_mode,
            self.duration_s,
            self.target_fps,
            self.time_base,
            persist_label,
            self.scroll_columns,
            ov_str,
        )

        # The SID is about to write $D418 itself.
        if self.audio is not None:
            try:
                self.audio.stop()
            except Exception:
                log.exception("waveform: pre-SID audio stop failed")

        # Two footprint views on a throwaway host emu:
        #   * the INIT+PLAY *write* footprint places the player's relocation hole
        #     (the player MC must survive INIT too — tunes like Beat_Dis use the
        #     page past their payload as INIT scratch).
        #   * the PLAY *read+write* footprint drives the display-bank choice: the
        #     bitmap is painted after INIT and refreshed every frame, so a region
        #     the tune only scratches at INIT is paintable, but a region PLAY
        #     *reads* every frame is live data. Galway's Times of Lore copies a
        #     per-song block into bank 2's $B400 at INIT and reads it back there
        #     on every PLAY, which the write-only view cannot see.
        #
        # One budget covers the whole analysis — both runs here and the
        # per-subtune scan below. analyze_placement owns what a truncated sample
        # is allowed to place.
        budget = HostEmuBudget()
        placement = analyze_placement(
            self.sid_bytes,
            song=self.song,
            budget=budget,
            what=f"waveform: {os.path.basename(self._sid_file)} song {self.song}",
        )
        footprint = placement.avoid
        display_footprint = placement.display
        payload_lo, payload_hi = _sid_payload_extent(self.sid_bytes)
        # The budget is a deadline, and the launch below spends it too: probed
        # after that, a multispeed tune can find none left and get the video rate.
        rate_probe = self._probe_play_rate(budget)

        # Pin ONE display bank free for the union of every subtune's PLAY
        # footprint, so SHIFT-cycling never relocates the display: a bank move on
        # a live cycle garbles the matrix, and Times of Lore song 1 wants bank 2
        # while songs 2-11 want bank 1. Cached per SID path. None = no single
        # bank fits all, so the per-subtune choice below applies.
        n_songs = self.header.num_songs
        if 1 < n_songs <= _UNIFIED_LAYOUT_MAX_SONGS:
            if self._unified_layout_for != self._sid_file:
                self._unified_layout = _choose_unified_display_layout(
                    self.sid_bytes, payload_lo, payload_hi, n_songs, budget
                )
                self._unified_layout_for = self._sid_file
        else:
            self._unified_layout = None
            self._unified_layout_for = None

        # $DD00 selects the bank and $D018 the sub-bank screen/bitmap offset. On
        # no free bank, abort the scene so the playlist advances — the same
        # graceful path as a playback failure.
        try:
            if self._unified_layout is not None:
                (self._screen_base, self._bitmap_base, self._dd00, self._d018) = (
                    self._unified_layout
                )
                log.info(
                    "waveform: display bank pinned for all %d subtunes "
                    "(screen=$%04X bitmap=$%04X $DD00=$%02X $D018=$%02X) "
                    "— SHIFT-cycle won't relocate",
                    n_songs,
                    self._screen_base,
                    self._bitmap_base,
                    self._dd00,
                    self._d018,
                )
            else:
                (self._screen_base, self._bitmap_base, self._dd00, self._d018) = (
                    _choose_display_layout(payload_lo, payload_hi, display_footprint)
                )
        except ValueError as e:
            self.report_setup_failure(log, "waveform: %s — scene aborting.", e)
            self.is_done = True
            return
        if self._dd00 != CIA2.PORT_A_BANK_0:
            log.info(
                "waveform: display relocated to VIC bank @ "
                "screen=$%04X bitmap=$%04X ($DD00=$%02X $D018=$%02X) — "
                "payload $%04X-$%04X / PLAY footprint occupies bank 0's "
                "display",
                self._screen_base,
                self._bitmap_base,
                self._dd00,
                self._d018,
                payload_lo,
                payload_hi,
            )

        # The player must avoid the tune's footprint, this scene's chosen display
        # regions, and the audio ring.
        avoid = bytearray(footprint)
        for lo, hi in (
            (self._screen_base, self._screen_base + SCREEN.N_CELLS),
            (self._bitmap_base, self._bitmap_base + SCREEN.BITMAP_BYTES),
            (RING_BUFFER_ADDR, RING_BUFFER_END),
        ):
            avoid[lo:hi] = b"\x01" * (hi - lo)

        # $36 (BASIC out) when this subtune reads live song data from RAM under
        # BASIC ROM, else None for the address heuristic. Derived inside
        # analyze_placement so a prefix footprint cannot produce one.
        play_bank = placement.play_bank
        self._current_needs_basic_out = play_bank == CPU.PORT_BASIC_OUT

        # Map the extra SID chips BEFORE the C64-side player runs INIT, so INIT's
        # writes to them land on mapped cores rather than open bus. On a backend
        # without a SID config API the scope still shows every chip and only
        # $D400 sounds. Restored in teardown.
        self._apply_sid_hw_config()

        # The audible start is deferred so the oscilloscope is on screen before
        # the first note. Backend ordering differs and defer_audio /
        # begin_sid_audio honor both: the TeensyROM loads the player silent and
        # starts it with a $0314 vector-swap at begin_sid_audio; the Ultimate's
        # run_prg is a synchronous reset that re-inits VIC to text mode, so it
        # starts audio here and the bitmap is re-asserted right after
        # (begin_sid_audio is a no-op there). See api.run_sid_player.
        try:
            self.api.run_sid_player(
                self.sid_bytes,
                song=self.song,
                avoid=avoid,
                play_bank=play_bank,
                defer_audio=True,
                play_rate=self._sid_play_rate,
            )
        except Exception as e:
            self.report_setup_failure(
                log,
                "waveform: SID playback failed to start (%s) — "
                "scene aborting. PSID-only; RSIDs, SIDs that load "
                "below $0820, and SIDs under KERNAL ROM "
                "($E000-$FFFF) are rejected.",
                e,
            )
            self.is_done = True
            return

        # Before the audio release below, while the SID is still silent on a
        # deferring backend.
        self.api.invalidate_cache()
        self._setup_hires()

        # The host-emu clock is anchored to when the real SID actually started,
        # which the backend records (TR: this instant; U64: during
        # run_sid_player, before _setup_hires), so the poll thread's PLAY-tick
        # count stays locked to the audio rather than drifting.
        self.api.begin_sid_audio()
        self._sid_start_time = self.api.sid_audio_start_time() or time.time()
        self._ticks_done = 0
        self._catchup_warned = False

        # Re-read the vsync rate first: run_sid_player has settled whether this
        # tune's PLAY was retuned to its native frame rate or left on the kernal
        # jiffy, and the scope has to advance the song at whichever won.
        self._video_hz = self.api.sid_vsync_play_rate_hz()
        self._resolve_poll_rate(rate_probe)
        self._poll.start()

    def _apply_sid_hw_config(self) -> None:
        """Route the U64's SID chips to a multi-SID tune's own $Dxxx addresses,
        match each chip's model to what the tune's header requests
        ([ultimate64].sid_model), and set the mixer up so the result is
        actually audible. Everything shares ONE snapshot taken before any
        change is applied — restoring an intermediate state (e.g. a snapshot
        taken after address routing but before model autoconfig) would leave
        the address-routing change stuck at teardown instead of reverting it.

        **Multi-SID routes and matches models in one pass.**
        `plan_sid_map_for_addresses` takes the header's per-chip model
        requirements, so a socket only claims an address when it carries the
        model that chip wants. Running a separate model-correction pass
        afterwards (as this did originally) means two planners deciding chip
        placement from different premises: on a 6581-socketed machine a 3×8580
        tune got chips 0-1 routed to the sockets, then moved to the UltiSID
        cores by the model pass — which unmapped the core the *third* chip had
        been given, leaving it addressed to nothing while both sockets stayed
        enabled and answering alongside the cores. HW-confirmed silent chip.

        Single-SID tunes still use the standalone model pass: there is no
        address to route (the $D400 chip already plays there), but a tune
        requesting 8580 on a 6581-socketed $D400 still needs remapping. The
        fallback canonical layout (`plan_sid_map`, when the tune's exact
        addresses aren't realizable) is model-blind, so it takes that pass too.
        An already-matching single-SID tune with mode="auto" must still produce
        NO REST traffic at all, not a snapshot-then-restore-to-the-same-values
        round trip.

        On a backend with the emulated-stereo-SID surface instead (U2+), the
        routing step is :func:`~c64cast.sid.emusid_mixer.apply_emusid_routing` —
        retarget a spare enabled side to any uncovered chip address — followed
        by :func:`~c64cast.sid.emusid_mixer.apply_emusid_model`, which sets each
        snooping side to the model that chip asked for. Panning/volume ride the
        same calls as the U64 path. On a backend with neither surface
        (TeensyROM) all of it is a no-op — the scope still shows every chip;
        only $D400 sounds there. Best-effort throughout; a REST failure never
        aborts the scene."""
        if not getattr(self.api.profile, "supports_sid_config", False):
            if getattr(self.api.profile, "supports_emusid_mixer", False):
                self._sid_session.fold(apply_emusid_routing(self.api, self._sid_addresses))
                self._sid_session.fold(
                    apply_emusid_model(self.api, self._sid_addresses, self._required_sid_models())
                )
                self._apply_sid_panning(None)
                self._apply_sid_volume(None)
                log_resolved_audio(self.api, self._sid_addresses, self._required_sid_models())
                return
            if self._n_sids >= 2:
                log.info(
                    "waveform: %d-SID tune but backend has no SID config API — "
                    "showing every chip's scope",
                    self._n_sids,
                )
            if self._sid_model != "off":
                log.info(
                    "sid autoconfig: mode=%s but backend has no SID config API "
                    "— cannot verify or correct chip model",
                    self._sid_model,
                )
            log_resolved_audio(self.api, self._sid_addresses, self._required_sid_models())
            return

        sid_map, model_blind = self._plan_multi_sid_map() if self._n_sids >= 2 else (None, False)

        # A single-SID tune has nothing to route, and the canonical fallback
        # layout routes without consulting models, so both still need the
        # standalone model pass. The model-aware planner has already matched.
        wants_model_pass = self._sid_model != "off" and (sid_map is None or model_blind)
        model_plan = None
        if wants_model_pass and sid_map is None:
            model_plan = plan_model_config_for_header(self.api, self.header, self._sid_model)

        if sid_map is not None or model_plan:
            self._sid_session.snapshot()

        if sid_map is not None:
            apply_sid_map(self.api, sid_map)
            log.info(
                "waveform: mapped %d SID chip(s) → %s",
                self._n_sids,
                ", ".join(
                    f"${a:04X} ({s})"
                    for a, s in zip(sid_map.addresses, sid_map.sources, strict=False)
                ),
            )
            if wants_model_pass:
                # Addressing just moved and this layout was chosen blind to the
                # header, so the model plan is re-derived against the now-current
                # addressing to see where each chip actually landed.
                model_plan = plan_model_config_for_header(self.api, self.header, self._sid_model)

        if model_plan:
            apply_config(self.api, model_plan)

        self._apply_sid_panning(sid_map)
        self._apply_sid_volume(sid_map)
        log_resolved_audio(self.api, self._sid_addresses, self._required_sid_models())

    def _required_sid_models(self) -> tuple[str | None, ...]:
        """The chip model each of the tune's chips requires, parallel to
        `_sid_addresses` (which detect_sid_addresses may resolve to a different
        count than the raw header declares) — except under
        `sid_model = "off"`, where `required_models_for` returns an EMPTY tuple
        regardless of chip count because model matching is disabled entirely.
        Index it only after checking, or the parallelism will not hold."""
        return required_models_for(
            self._sid_model, self.header.sid_models, len(self._sid_addresses)
        )

    def _plan_multi_sid_map(self) -> tuple[SidMap | None, bool]:
        """Plan the hardware map for a multi-SID tune. Returns the map and
        whether it was chosen *blind* to the tune's model requirements — true
        only for the canonical fallback, which the caller then follows with the
        standalone model pass."""
        from .asid_sidmap import plan_sid_map, plan_sid_map_for_addresses

        socket_models = detect_socket_models(self.api)
        sid_map = plan_sid_map_for_addresses(
            self._sid_addresses,
            socket_models=socket_models,
            required_models=self._required_sid_models(),
        )
        if sid_map is not None:
            return sid_map, False

        # The tune's exact addresses are not realizable on 2 sockets + 2 cores,
        # so the canonical layout at least lets the consecutive-address chips
        # sound. The scope is driven by the host emu, not the hardware map, so it
        # stays correct either way.
        log.warning(
            "waveform: SID addresses %s not exactly realizable on this U64 — "
            "using canonical %d-SID layout (some chips may be silent)",
            ", ".join(f"${a:04X}" for a in self._sid_addresses),
            self._n_sids,
        )
        sid_map = plan_sid_map(
            self._n_sids,
            socket1_present=socket_models[0] is not None,
            socket2_present=socket_models[1] is not None,
            socket_models=socket_models,
        )
        return sid_map, True

    def _sid_sources(self, sid_map: SidMap | None) -> Sequence[str | None]:
        """The mixer source playing each of the tune's chips, in chip order. A
        remapped multi-SID tune takes them straight from the map it just
        applied; a single-SID (or unrealizable) tune has no map, so we ask the
        live config which source answers each address."""
        if sid_map is not None and sid_map.sources:
            return sid_map.sources
        return sources_for_addresses(self.api, self._sid_addresses)

    def _apply_sid_panning(self, sid_map: SidMap | None) -> None:
        """Pan each of the tune's SID chips across the U64 mixer's stereo field
        ([ultimate64].sid_panning; auto-spread when unset). Runs after routing,
        so the source each chip landed on reflects the map applied above, and
        the scope's columns are reordered to run left-to-right across the
        stereo field."""
        panning = apply_panning(self.api, self._sid_sources(sid_map), self._sid_panning)
        self.set_window_chip_order(panning.window_order)
        self._sid_session.fold(panning.originals)

    def _apply_sid_volume(self, sid_map: SidMap | None) -> None:
        """Make every source the tune plays on audible and mute the rest
        ([ultimate64].sid_volume). Without this a chip routed onto an UltiSID
        core is silent whenever that core's mixer level is OFF — which is how
        many machines sit, and which produces no error anywhere: the chip is
        mapped, the player writes to it, and nothing comes out."""
        self._sid_session.fold(apply_volume(self.api, self._sid_sources(sid_map), self._sid_volume))

    def _restore_sid_hw_config(self) -> None:
        """Restore the SID address config snapshotted by _apply_sid_hw_config."""
        self._sid_session.restore()

    def freeze(self) -> bool:
        return self._hold.freeze(self._host_emu, self._poll)

    def unfreeze(self, held_s: float) -> None:
        stood_still = self._hold.unfreeze()
        self.start_time += held_s
        if self._silence_since is not None:
            self._silence_since += held_s
        self._sid_start_time += stood_still
        # The chips' envelopes ran on, muted, through the pause.
        with self._reg_lock:
            for emu in self._emulators:
                emu.advance_envelopes_through_pause(stood_still)
        self._poll.start()

    def teardown(self):
        # Order: vector first, then silence, then the SID-config restore.
        # Silencing before the vector restore lets the IRQ fire between the
        # volume-clear and the gate-clears and rewrite both. Every tune chip is
        # silenced at the address it played, and only THEN is the config
        # restored: the restore may re-point a U2+ emulated SID at its home base,
        # and a side moved home mid-note keeps ringing where no write can reach
        # it — a machine reset does not clear the emulation's voice state
        # (HW-verified). The flushes make each step land before the next.
        #
        # The PLAY-rate restore puts CIA #1 Timer A back to the kernal default so
        # the jiffy clock / SCNKEY / cursor blink resume at ~60 Hz for the next
        # scene.
        steps: list[tuple[str, Callable[[], object]]] = [
            ("base teardown", super().teardown),
            ("poll stop", self._poll.stop),
            ("kernal IRQ vector restore", self.api.restore_kernal_irq_vector),
            ("kernal PLAY rate restore", self.api.restore_kernal_play_rate),
            ("flush vector restore", self.api.flush),
        ]
        steps += [
            (f"silence SID at ${base:04X}", partial(self._silence_chip, base))
            for base in self._sid_addresses
            if base != SID.BASE
        ]
        steps.append(("primary SID silence", self.api.silence_sid))
        if self._dd00 != CIA2.PORT_A_BANK_0:
            # The tune is what sits where bank 0's bitmap would be.
            steps.append(("relocated display off", partial(blank_bitmap_display, self.api)))
        steps += [
            ("VIC bank restore", partial(restore_vic_bank_0, self.api)),
            ("flush silence", self.api.flush),
            ("SID hardware config restore", self._restore_sid_hw_config),
        ]
        run_teardown_steps(log, type(self).__name__, steps)

    def _silence_chip(self, base: int) -> None:
        self.api.write_regs(f"{base:04X}", *bytes(SID_REG_COUNT))

    def cycle_style(self, api: C64Backend) -> str | None:
        """SHIFT handler: advance to the next subtune in the SID.

        Single-subtune SIDs return None (nothing to cycle to). For
        multi-subtune SIDs the sequence is: cue the C64-side re-INIT
        stub (uploaded by `api.run_sid_player` at scene setup) to call
        INIT(new song) on the next kernal IRQ tick, rebuild the host
        emulator on the new song, reset the duration timer, re-point the
        display to a VIC bank free for the new subtune, and repaint. The
        player MC + audio stay put — no run_prg, no machine reset, no
        flicker — just one IRQ tick (≤16ms NTSC / ≤20ms PAL) of audible gap.

        Candidates are skipped (and the next tried, bounded at n-1
        attempts) when either: the SongLengths DB knows the length and it's
        below MIN_CYCLE_SUBTUNE_S (a game SFX — best-effort, no DB → no
        skip), OR the subtune's PLAY footprint leaves no free VIC bank for
        the display (e.g. a subtune whose live data covers every bank). If
        every candidate is rejected, the first is taken anyway so SHIFT
        always changes the song — the scope may not render but audio plays.

        Note: the C64-side player keeps the RAM location chosen at setup()
        from the START song's write footprint — cue_song_reinit doesn't
        re-upload it. A different subtune that uses that RAM as scratch
        could disturb the player; re-footprinting the *player* per cycle
        would mean a full run_sid_player round-trip and reintroduce the
        flicker this cue path exists to avoid. The display bank IS
        re-chosen per cycle (cheap — just VIC regs + a repaint). Acceptable
        best-effort for v1.
        """
        n = self.header.num_songs
        if n <= 1:
            return None

        # Before the candidate walk, which skips short subtunes only when no
        # duration is explicit.
        self._adopt_live_duration()
        self._cycle_silence_current()
        # One budget for everything this SHIFT press emulates — the candidate
        # walk and the chosen subtune's write footprint. Per-run deadlines would
        # let _MAX_CYCLE_CANDIDATES rejections cost 16 of them on the render
        # thread, which is the freeze the candidate cap exists to bound.
        budget = HostEmuBudget()
        new_song, chosen_duration, chosen_layout, chosen_access_fp = self._cycle_pick_candidate(
            n, budget
        )

        # $36 when PLAY reads RAM the tune wrote under BASIC ROM. Only for a
        # chosen, renderable candidate: the write footprint run is skipped for
        # the all-rejected fallback, where cue restores the heuristic default.
        chosen_play_bank: int | None = None
        if chosen_access_fp is not None:
            write_fp = ram_write_footprint(self.sid_bytes, song=new_song, budget=budget)
            if write_fp.complete and chosen_access_fp.complete:
                chosen_play_bank = _play_bank_for_footprints(write_fp.ram, chosen_access_fp.ram)
            else:
                # A prefix on EITHER side can create or destroy the
                # under-BASIC-ROM intersection, and getting $36 wrong on a cue is
                # a silent tune. None is the address heuristic, the same default
                # the all-rejected path takes. The access side reaches here only
                # when a unified layout is pinned; without one, such a candidate
                # was already skipped above.
                log.info(
                    "waveform: cycle keeping the default PLAY $01 bank for song %d/%d "
                    "— its %s footprint is only a partial sample",
                    new_song,
                    n,
                    _partial_footprint_names(write_fp.complete, chosen_access_fp.complete),
                )

        # So it cannot tick the host emulator while that is being rebuilt. The
        # outgoing subtune was already silenced, before the candidate
        # footprinting.
        self._poll.stop()

        # Built and pre-flighted BEFORE anything re-INITs the real machine: each
        # subtune is its own INIT/PLAY pair, so a tune whose song 1 passed the
        # load-time gate can still hand song 2 a PLAY that dead-machines the
        # C64-side player. Not charged to this SHIFT's budget, which bounds work
        # whose COUNT the file sets: this is one INIT plus one pre-flight, and a
        # budget the walk already spent would turn "the search took too long"
        # into "the scene is over", since a refused pre-flight aborts.
        try:
            new_emu = self._build_host_emu(new_song)
        except ValueError as e:
            log.error("waveform: %s — scene aborting rather than cueing it.", e)
            self.is_done = True
            return None

        new_needs_basic_out = chosen_play_bank == CPU.PORT_BASIC_OUT
        if new_needs_basic_out and not self._current_needs_basic_out:
            relaunched = self._cycle_hard_relaunch(new_song, chosen_duration, n, new_emu)
            if relaunched is not None:
                self._report_init_truncation(new_emu, new_song)
            return relaunched

        if not self._cycle_cue(api, new_song, chosen_play_bank):
            return None
        self._current_needs_basic_out = new_needs_basic_out
        self._cycle_rebuild_emulator(new_emu, chosen_duration)
        # After the cue, not before it: _cycle_cue and _cycle_hard_relaunch can
        # both still bail out with is_done set, and this must not announce a
        # scope that will never be drawn — the dedupe key would be spent on it.
        self._report_init_truncation(new_emu, new_song)
        self._cycle_reset_render_state()
        self._cycle_repoint_display(chosen_layout)
        return f"song {self.song}/{n}"

    def _cycle_silence_current(self) -> None:
        """Silence the outgoing subtune FIRST, before the (CPU-bound) candidate
        footprinting. cycle_style runs on the main render thread, so that
        footprinting blocks process_frame and the scope visibly freezes the
        instant SHIFT is handled — silencing here cuts the audio in lockstep
        with that freeze instead of letting the old tune sound through the
        footprint + cue / hard-relaunch work (the lingering audio the user
        hears otherwise). Order mirrors teardown: unhook our IRQ first (else
        the next PLAY tick rewrites the SID), flush so the vector lands, then
        zero $D418 + gates. cue_song_reinit / setup()'s run_sid_player
        re-installs the vector and restarts PLAY for the new subtune. The
        host-emu poll thread keeps ticking until the _poll.stop() that follows
        the candidate walk — harmless, since the blocked main thread paints
        nothing.

        Two independent promises, so two steps: under one `try` a failed vector
        restore skipped the silencing, which is the half that stops the old
        tune sounding through the footprint work — the exact lingering audio
        the order above exists to prevent."""

        def unhook_irq() -> None:
            self.api.restore_kernal_irq_vector()
            self.api.flush()

        def silence() -> None:
            self.api.silence_sid()
            self.api.flush()

        run_teardown_steps(
            log,
            "waveform cycle pre-silence",
            (
                ("kernal IRQ vector", unhook_irq),
                ("SID silence", silence),
            ),
        )

    def _cycle_pick_candidate(
        self, n: int, budget: HostEmuBudget
    ) -> tuple[int, float | None, tuple[int, int, int, int] | None, FootprintSample | None]:
        """Walk candidates from the next subtune, skipping ones that are too
        short (SFX, when the DB knows) or un-renderable (no free VIC bank for
        this subtune's PLAY footprint). Returns ``(new_song, duration, layout,
        access_footprint)``; the chosen subtune's layout is captured so the
        caller doesn't re-footprint it. Bounded at n-1 attempts, at
        _MAX_CYCLE_CANDIDATES, and at `budget`: if every candidate is rejected
        (or either bound is hit), the first is returned with layout=None so
        SHIFT still changes the song and keeps the current display bank (the
        new subtune may render imperfectly, but audio plays).

        A candidate whose PLAY footprint came back incomplete is rejected the
        same way an unrenderable one is — but only when a bank is about to be
        chosen from it. The bitmap is a prefix, so that bank can be RAM the
        subtune is live in, and unlike setup's one-off choice this one is made
        while the audience is watching. When `_unified_layout` pinned one bank
        for every subtune at setup, nothing is chosen from this sample and
        that reason does not apply: the candidate is kept, and its only other
        consumer — the caller's PLAY `$01` bank intersection — refuses a
        prefix on its own, exactly as it already does for a prefix *write*
        footprint. Discarding the subtune there was stricter than the safe
        fallback it already had, and it cost a playable subtune per prefix.
        It is still the *last* choice under a pin, though: a prefix-sampled
        candidate is held back and only used when no later candidate offers a
        whole sample, since a whole one yields a measured `$01` bank and a
        prefix leaves the address heuristic to guess."""
        payload_lo, payload_hi = _sid_payload_extent(self.sid_bytes)
        first_candidate = (self.song % n) + 1
        new_song = first_candidate
        chosen_duration: float | None = None
        chosen_layout: tuple[int, int, int, int] | None = None
        chosen_access_fp: FootprintSample | None = None
        skipped_short: list[tuple[int, float]] = []
        skipped_unrender: list[int] = []
        skipped_partial: list[int] = []
        # Passed over under a pin rather than skipped: still named, or the walk
        # spends footprint time on candidates the log never mentions. Every other
        # rejection here logs its own reason.
        held_partial: list[int] = []
        # A pinned-layout candidate whose sample is a prefix: usable, but only
        # if nothing better turns up. See the docstring.
        held_back: tuple[int, float | None, FootprintSample] | None = None
        candidate = first_candidate
        exhausted = False
        chose = False
        took_held_back = False
        # The loop has three endings and the log has to tell them apart: a spent
        # budget, the candidate cap running out with subtunes left unexamined,
        # and every candidate actually looked at. Only the third licenses "no
        # later candidate offered a whole one".
        examined = 0
        for _ in range(min(n - 1, self._MAX_CYCLE_CANDIDATES)):
            if budget.expired():
                exhausted = True
                break
            examined += 1
            looked_up: float | None = None
            if self._explicit_duration_s is None and self.songlengths_db is not None:
                looked_up = self.songlengths_db.lookup(self.sid_bytes, candidate)
                if looked_up is not None and looked_up < self.MIN_CYCLE_SUBTUNE_S:
                    skipped_short.append((candidate, looked_up))
                    candidate = (candidate % n) + 1
                    continue
            sample = ram_play_access_footprint(self.sid_bytes, song=candidate, budget=budget)
            if self._unified_layout is not None:
                # One bank was pinned for every subtune at setup(), so nothing
                # relocates: a per-subtune _choose_display_layout could pick an
                # earlier-preference bank and reintroduce the live bank move this
                # pin exists to avoid. The union fits every subtune, so no
                # candidate is unrenderable here, and nothing is placed from this
                # sample, so a prefix does not disqualify it — the caller's PLAY
                # $01 bank step refuses the prefix instead.
                if not sample.complete:
                    if held_back is None:
                        held_back = (candidate, looked_up, sample)
                    held_partial.append(candidate)
                    candidate = (candidate % n) + 1
                    continue
                layout = self._unified_layout
            elif not sample.complete:
                # Same answer an unrenderable candidate gets: this footprint is a
                # prefix, so a bank chosen from it may be RAM the subtune is live
                # in, and the bitmap would paint over song data for as long as it
                # plays. Skipping costs a candidate; there are more, and the
                # all-rejected fallback keeps the bank already on screen.
                skipped_partial.append(candidate)
                candidate = (candidate % n) + 1
                continue
            else:
                try:
                    layout = _choose_display_layout(payload_lo, payload_hi, sample.ram)
                except ValueError:
                    skipped_unrender.append(candidate)
                    candidate = (candidate % n) + 1
                    continue
            new_song = candidate
            chosen_duration = looked_up
            chosen_layout = layout
            chosen_access_fp = sample
            chose = True
            break

        # Not a `for ... else`: the budget-expired `break` above would skip it,
        # and that is the pass most likely to be holding a candidate back — a
        # spent budget is itself what truncates a sample into the prefix that
        # got it held. The held-back subtune beats the all-rejected fallback
        # below either way: it carries the pinned layout and a real sample,
        # where the fallback keeps whatever bank is on screen and has none.
        if not chose and held_back is not None:
            new_song, chosen_duration, chosen_access_fp = held_back
            chosen_layout = self._unified_layout
            log.info(
                "waveform: cycle taking song %d/%d on a partial PLAY footprint — %s, "
                "and the pinned display bank does not come from it",
                new_song,
                n,
                _held_back_reason(exhausted, examined, n),
            )
            took_held_back = True

        for sn, sl in skipped_short:
            log.info(
                "waveform: cycle skipping song %d/%d (%.1fs < %.1fs min)",
                sn,
                n,
                sl,
                self.MIN_CYCLE_SUBTUNE_S,
            )
        for sn in skipped_unrender:
            log.info(
                "waveform: cycle skipping song %d/%d (no free VIC bank for its PLAY footprint)",
                sn,
                n,
            )
        for sn in skipped_partial:
            log.info(
                "waveform: cycle skipping song %d/%d (its PLAY footprint is only a "
                "partial sample — placing the display bank from it isn't safe)",
                sn,
                n,
            )
        for sn in held_partial:
            if sn == new_song:
                continue  # the held-back line above already named it
            log.info(
                "waveform: cycle passing over song %d/%d (its PLAY footprint is only a "
                "partial sample — playable under the pinned bank, but a whole sample "
                "is preferred)",
                sn,
                n,
            )
        if exhausted:
            # The two endings differ in what the display does, which is the
            # part an operator sees: a held-back candidate carries the pinned
            # layout, so nothing moves; with nothing held back the walk has no
            # layout at all and the bank already on screen stays.
            log.warning(
                "waveform: cycle candidate search gave up after %.1fs of host emulation "
                "— taking song %d/%d and %s",
                ANALYSIS_BUDGET_S,
                new_song,
                n,
                "keeping its pinned display bank"
                if took_held_back
                else "keeping the current display bank",
            )
        return new_song, chosen_duration, chosen_layout, chosen_access_fp

    def _cycle_hard_relaunch(
        self, new_song: int, chosen_duration: float | None, n: int, new_emu: SidHostEmu
    ) -> str | None:
        """The $37→$36 crossing: a hard relaunch, needed only when ENTERING the
        under-BASIC-ROM group ($36) from a song that didn't need it.
        HW-verified on Times of Lore: cueing song 1 ($37, payload-based data) →
        song 2 ($36, reads $B400) only beeps then goes silent — song 1's fresh
        INIT leaves the machine in a state the in-place re-INIT into the $B400
        mechanism can't recover. But once inside the group, cueing $36→$36
        (2→3) and even back out $36→$37 (→song 1) both play fine. So: clear low
        RAM (what a reset's RAMTAS zeroes), then let setup() re-DMA a pristine
        payload + re-run the full player startup + rebuild display/emu/poll.
        NOT a machine reset — just a brief VIC-mode flash from run_prg.
        Everything else uses the fast, flicker-free cue path.

        `new_emu` is installed here because setup() constructs no host
        emulator: its only load path is `_load_sid_file`, which `_prepared`
        below deliberately suppresses. Leaving the old one in place left the
        scope rendering the previous subtune's registers under the new song's
        audio — and `_check_end_of_tune` watching the wrong song's envelopes
        decay, so the scene could end early."""
        self.song = new_song
        self._host_emu = new_emu
        try:
            self.api.write_memory_file(
                f"{_LOW_RAM_CLEAR_LO:04X}", bytes(_LOW_RAM_CLEAR_HI - _LOW_RAM_CLEAR_LO)
            )
            self.api.flush()
        except Exception:
            log.exception("waveform: cycle low-RAM clear failed")
        # _prepared keeps self.song (no pool re-pick); setup() re-chooses the
        # display bank + play_bank, re-DMAs the payload, re-runs the player,
        # rebuilds host emu + poll, and resets start_time to the full duration.
        self._prepared = True
        self.setup()
        if self.is_done:
            return None
        if self._explicit_duration_s is not None:
            self._set_derived_duration(float(self._explicit_duration_s))
        elif chosen_duration is not None:
            self._set_derived_duration(float(chosen_duration))
        log.info(
            "waveform: cycle hard-relaunched song %d/%d (reads RAM "
            "under BASIC ROM — needs $36 + a clean INIT)",
            self.song,
            n,
        )
        return f"song {self.song}/{n}"

    def _cycle_cue(self, api: C64Backend, new_song: int, play_bank: int | None) -> bool:
        """Fast flicker-free path for normal subtunes: cue the C64-side re-INIT
        stub. Patches the stub's song operand, patches the player MC's
        playBank for the new subtune (cue_song_reinit doesn't rebuild the MC,
        so a $36-needing subtune would otherwise keep the prior song's $37 and
        play silent — though those go through the relaunch path), then
        atomically swaps $0314/$0315 to the stub; the very next kernal IRQ tick
        runs it (JSR init / restore $D418 / restore $0314 to the PLAY handler /
        chain to $EA31). PLAY resumes on the new subtune. Returns False (with
        is_done set) when the cue write fails."""
        try:
            api.cue_song_reinit(new_song, play_bank=play_bank)
        except Exception:
            log.exception("waveform: cycle_style cue_song_reinit failed for song %d", new_song)
            self.is_done = True
            return False
        self.song = new_song
        return True

    def _cycle_rebuild_emulator(self, new_emu: SidHostEmu, chosen_duration: float | None) -> None:
        """Install the new song's host emulator (built + pre-flighted by
        cycle_style before the cue) and re-resolve duration.
        Explicit user value always wins. Otherwise use the length the skip
        loop already looked up (so we don't re-query the DB for the same
        song). On a DB miss or all-skipped fall-through, keep the prior
        duration_s — per-song lookup miss shouldn't truncate, and the
        all-skipped case is rare enough that "use whatever we had" is the
        least-surprising fallback."""
        self._host_emu = new_emu
        if self._explicit_duration_s is not None:
            self._set_derived_duration(float(self._explicit_duration_s))
        elif chosen_duration is not None:
            self._set_derived_duration(float(chosen_duration))
            log.info(
                "waveform: songlengths matched %s #%d → %.1fs",
                os.path.basename(self._sid_file),
                self.song,
                self.duration_s,
            )

    def _cycle_reset_render_state(self) -> None:
        """Reset clocks so the new song gets its full duration and the
        envelope dt doesn't accumulate the cycle-induced gap; zero per-voice
        persistent state so a scroll trail or echo history from the prior
        subtune doesn't ghost-merge into the new one (only the in-memory
        buffers — the U64 bitmap catches up on the next _render_hires());
        re-anchor the host-emu clock to when the backend cued the re-INIT (the
        cue returns only once it has settled the PLAY rate, ~0.3 s later);
        re-arm the one-shot catch-up warning, since the new subtune's PLAY may
        be affordable where the old one's was not; and rebuild + restart the
        poll thread at the new subtune's PLAY rate (it may be vsync vs the old one's CIA
        multispeed — _resolve_poll_rate builds a fresh PollThread; stop+start
        is the supported restart pattern)."""
        now = time.time()
        self.start_time = now
        self._last_window_wave = [[-1] * self._n_sids for _ in range(3)]
        self._ever_sounded = False
        self._silence_since = None
        if self._strips is not None:
            for s in self._strips:
                if s is not None:
                    s.fill(False)
        if self._echo_history is not None:
            for h in self._echo_history:
                h.clear()
        if self._last_y is not None:
            for i in range(len(self._last_y)):
                self._last_y[i] = None
        self._sid_start_time = self.api.sid_audio_start_time() or now
        self._ticks_done = 0
        self._catchup_warned = False
        # The new subtune may carry a different PSID speed flag, so the cue's
        # re-tune decision may have landed differently.
        self._video_hz = self.api.sid_vsync_play_rate_hz()
        self._resolve_poll_rate()
        self._poll.start()

    def _cycle_repoint_display(self, chosen_layout: tuple[int, int, int, int] | None) -> None:
        """Re-point the display if the new subtune needs a different VIC bank
        than the current one (e.g. Times of Lore: song 1 → bank 2, songs 2-11
        → bank 1). cue_song_reinit doesn't touch VIC, so we move $DD00/$D018,
        clear the new bank, and repaint via _apply_display_bank. When the bank
        is unchanged (or no renderable candidate was found), just repaint the
        metadata row so the song number updates — the delta cache is still
        valid (bitmap + screen RAM weren't disturbed). The title row
        (name/composer) is identical across subtunes, so it isn't touched."""
        if chosen_layout is not None and chosen_layout != (
            self._screen_base,
            self._bitmap_base,
            self._dd00,
            self._d018,
        ):
            (self._screen_base, self._bitmap_base, self._dd00, self._d018) = chosen_layout
            log.info(
                "waveform: cycle relocated display to screen=$%04X "
                "bitmap=$%04X ($DD00=$%02X $D018=$%02X) for song %d",
                self._screen_base,
                self._bitmap_base,
                self._dd00,
                self._d018,
                self.song,
            )
            self.api.invalidate_cache()
            self._apply_display_bank()
        else:
            self._paint_metadata_row()

    def _probe_play_rate(
        self, budget: HostEmuBudget | None = None
    ) -> tuple[SidHostEmu, float | None]:
        """Run the current tune on a THROWAWAY host emulator until it shows its
        PLAY rate. Returns that emulator, for `_detect_play_rate_hz` to read the
        rate from, and what one PLAY pass cost.

        Many multispeed players program CIA #1 Timer A from their PLAY routine
        rather than INIT (Galway's Times of Lore writes it on the first PLAY — a
        ~2x multispeed), so SidHostEmu.play_rate_hz only reports the true rate
        once PLAY has run at least once. Reading it straight after a fresh INIT
        ticks the scope at HALF the song's real rate.

        The probe runs on its own emu so the scene's real host emu keeps its
        exact song position (the wall-clock catch-up in _poll_regs owns that).

        `budget` is the caller's analysis budget, so one setup() does not draw
        ANALYSIS_BUDGET_S twice. It is a wall-clock deadline: setup() probes
        while it is fresh, because routing the SID and launching the tune spend
        it as well, and a probe that finds it gone reports the video rate. None
        opens a fresh one, for the callers with no analysis to charge it to:
        __init__, and cycle_style's subtune switch, whose budget bounds a walk
        whose length the file chooses (see the note at its _build_host_emu
        call).

        See sid_host_emu.detect_play_rate_hz for the loop and for what
        `pass_cost_s = None` means."""
        if budget is None:
            budget = HostEmuBudget()
        probe = SidHostEmu(self.sid_bytes, song=self.song, budget=budget)
        _rate, pass_cost_s = detect_play_rate_hz(
            probe,
            video_hz=self._video_hz,
            clock_hz=self.emulator.clock,
            budget=budget,
        )
        return probe, pass_cost_s

    def _detect_play_rate_hz(
        self, probed: tuple[SidHostEmu, float | None] | None = None
    ) -> tuple[float, float | None]:
        """Return ``(rate_hz, pass_cost_s)`` for the current tune, from `probed`
        (a `_probe_play_rate` result) or a probe of its own.

        The rate is read here rather than kept from the probe, because a vsync
        tune's is `_video_hz`, which setup() only learns after the launch.

        A pinned reg_poll_hz wins the RATE outright, but does not skip the
        probe: what a PLAY pass costs is a property of the tune and the host,
        not of who chose the tick rate, and it is what _resolve_poll_rate
        floors the poll period against. Pinning 400 Hz does not make a 10 ms
        pass affordable."""
        probe, pass_cost_s = self._probe_play_rate() if probed is None else probed
        if self._user_reg_poll_hz is not None:
            return float(self._user_reg_poll_hz), pass_cost_s
        return float(probe.play_rate_hz(self._video_hz, self.emulator.clock)), pass_cost_s

    def _resolve_poll_rate(self, probed: tuple[SidHostEmu, float | None] | None = None) -> None:
        """Set the host-emu PLAY tick rate to the current tune's real rate and
        (re)build the poll thread at that period.

        The real U64 calls PLAY once per video frame for a vsync tune, but at
        its programmed CIA #1 Timer A rate for a CIA-timed (multispeed) tune —
        which can be ~1.5x+ the frame rate. The host emulator must advance the
        song at the same rate or the scope drifts behind the audio (a late-
        entering voice appears on screen well after you hear it). The rate is
        derived from the host emulator (which has run INIT) via
        SidHostEmu.play_rate_hz, using the U64's system clock. A pinned
        reg_poll_hz wins the rate; it does not skip the probe, which is also
        what prices a PLAY pass for the period floor below.

        Called from __init__ and again whenever the tune changes (setup()'s
        pool re-pick, cycle_style()'s subtune switch) since the new tune may
        have a different rate. run_first=True so the first wakeup catches the
        host emulator up immediately (covering the _setup_hires bitmap-clear
        gap). See _poll_regs for the wall-clock catch-up model, and
        _detect_play_rate_hz for what `probed` is."""
        rate, pass_cost_s = self._detect_play_rate_hz(probed)
        if self._user_reg_poll_hz is None and abs(rate - self._video_hz) > 0.5:
            log.info(
                "waveform: %s is CIA-timed (multispeed) — host "
                "emulator PLAY rate %.1f Hz (%.2fx video) to track "
                "the real chip's audio",
                os.path.basename(self._sid_file),
                rate,
                rate / self._video_hz,
            )
        self._reg_poll_hz = float(rate)
        # Must match the tick RATE, so the envelope tracks the song rather than
        # the thread.
        self._poll_dt = 1.0 / max(rate, 5.0)
        # How often the thread actually wakes: normally the same number, but
        # floored so one measured PLAY pass fits inside
        # _MAX_CATCHUP_PERIOD_FRACTION of it. The tune sets both the rate and the
        # pass cost, and a 400 Hz CIA latch against a 10 ms pass would make one
        # indivisible pass 4x the whole period, so the batch's time bound would
        # bound nothing and the thread would run back to back under the GIL.
        # Stretching the wakeups makes the scope fall behind the audio, which
        # _warn_catchup_behind reports and the audience can see; a saturated core
        # is neither.
        self._poll_period = sustainable_poll_period_s(
            self._poll_dt, pass_cost_s, self._MAX_CATCHUP_PERIOD_FRACTION
        )
        if self._poll_period > self._poll_dt:
            log.warning(
                "waveform: %s song %d — %s, more than this "
                "tune's %.1f Hz PLAY rate allows; waking the host emulator every "
                "%.1f ms instead so the render thread keeps its share of the CPU. "
                "The oscilloscope will lag the audio.",
                os.path.basename(self._sid_file),
                self.song,
                describe_pass_cost(pass_cost_s),
                rate,
                self._poll_period * 1000.0,
            )
        self._poll = PollThread(
            self._poll_regs, period=self._poll_period, name="sid-reg-poll", run_first=True
        )

    def _poll_regs(self) -> None:
        """Advance the host emulator to the PLAY-tick count wall-clock says
        the real SID has reached, snapshotting its $D400-$D418 shadow and
        stepping the SIDEmulator register/ADSR state on EACH caught-up tick
        — all on this thread, which sees EVERY PLAY tick.

        The tick count is derived from elapsed wall-clock since the real SID
        started (self._sid_start_time), NOT from the number of poll wakeups.
        A naive "one PLAY per wakeup" loop runs slightly under the SID's PLAY
        cadence (each wakeup is wait(period) + the py65 PLAY cost) and starts
        late (this thread only spins up after _setup_hires clears the 8 KB
        bitmap, while the real SID has been playing since run_sid_player), so
        the scope drifts progressively behind the audio — most visible as a
        voice's trace staying flat for a beat after you hear it come in.
        Catching up to the wall-clock target each wakeup pins voice onsets +
        envelopes to what the audience hears.

        Register tracking + envelope advance run per caught-up tick (not just
        on the final snapshot) so a gate that pulses on then off within the
        catch-up batch isn't missed — otherwise a percussive/arp voice's
        envelope would stay stuck at 0 and its strip flat. The render thread
        only reads voice state and advances the display-phase accumulator
        (both under self._reg_lock)."""
        target = round((time.time() - self._sid_start_time) * self._reg_poll_hz)
        n = target - self._ticks_done
        if n <= 0:
            # Ahead of (or exactly on) schedule — let wall-clock catch up.
            return
        n = min(n, self._MAX_CATCHUP_TICKS)
        batch_s = self._poll_period * self._MAX_CATCHUP_PERIOD_FRACTION
        batch = run_catchup_passes(
            self._host_emu,
            self._absorb_play_tick,
            ticks=n,
            seconds=batch_s,
        )
        self._ticks_done += batch.passes
        if self.api.profile.supports_read:
            self._host_emu.follow_machine_rolls(self.api.read_memory, self._reg_poll_hz)
        backlog = target - self._ticks_done
        if batch.overran or (
            batch.passes < n
            and backlog_outlasts_grace(
                batch, backlog, tick_dt_s=self._poll_dt, wakeup_s=self._poll_period + batch_s
            )
        ):
            self._warn_catchup_behind(backlog)

    def _absorb_play_tick(self) -> None:
        """Fold the host emulator's post-PLAY state into every chip's scope
        emulator. One shadow + emulator per SID chip: single-SID is the bank-0
        path, a multi-SID tune updates every chip window's source. `_reg_buf`
        mirrors the primary chip for back-compat readers.

        The lock is taken per tick rather than once around the catch-up batch
        on purpose: the render thread wants the same lock, and holding it
        across a whole burst would starve exactly the thread the batch's time
        bound exists to protect."""
        with self._reg_lock:
            for bank, emu in enumerate(self._emulators):
                snapshot = self._host_emu.regs(bank)
                emu.update_registers(snapshot, retrigger=self._host_emu.retriggers(bank))
                emu.advance_envelopes(self._poll_dt)
            self._reg_buf = self._host_emu.regs(0)

    def _warn_catchup_behind(self, shortfall: int) -> None:
        """Say once that this tune's PLAY is too expensive to emulate in real
        time. The scope falls behind the audio from here on; nothing else is
        wrong, so this is a one-shot warning rather than a per-wakeup log.

        Fires on a backlog too long to clear AND on a batch that overran its time bound while
        still running every pass it was asked for — with one pass requested,
        those look identical in the pass count, and only the second says a
        single indivisible PLAY outlasts the bound."""
        if self._catchup_warned:
            return
        self._catchup_warned = True
        log.warning(
            "waveform: %s song %d — the host emulator can't keep up with its own PLAY "
            "rate (%.1f Hz, %d ticks behind after a catch-up batch that used its whole "
            "time bound); the oscilloscope will lag the audio",
            os.path.basename(self._sid_file),
            self.song,
            self._reg_poll_hz,
            max(shortfall, 0),
        )

    def _apply_display_bank(self):
        """Point VIC at the current display bank ($DD00/$D018), clear its
        bitmap + screen matrix, repaint the per-voice colors + load the
        charset (all in VoiceScopeRenderer._apply_vic_hires_bank), then paint
        the song title/metadata rows (WaveformScene-specific content). Shared
        by _setup_hires (initial) and cycle_style (per-subtune bank switch — a
        different subtune may free a different VIC bank). Does NOT (re)allocate
        the per-voice persistent buffers: those depend only on the render
        modes, not the bank. Callers must invalidate_cache first so a bank
        switch over the same addresses gets a clean baseline."""
        self._apply_vic_hires_bank()
        self._paint_title_row()
        self._paint_metadata_row()

    def _setup_hires(self):
        self._apply_display_bank()
        self._alloc_scope_buffers()

    def features(self) -> MusicModulation | None:
        """Live music features from the primary SID emulator, for process-wide
        reactive sinks (the WLED audio-sync broadcaster). Mirrors
        SidFeatureStream.features()'s math but reads the scope's own emulator —
        no second host emulation. `onset`/`beat_phase`/`bpm` are 0: the WLED
        broadcaster derives peak flashes from voice-gate edges itself, so the
        scope doesn't need to track them. Returns None before setup builds the
        emulator."""
        emu = getattr(self, "emulator", None)
        if emu is None:
            return None
        clk = emu.clock
        with self._reg_lock:
            voices = emu.voices
            freqs = (
                voices[0].freq * clk / ACCUMULATOR_RANGE,
                voices[1].freq * clk / ACCUMULATOR_RANGE,
                voices[2].freq * clk / ACCUMULATOR_RANGE,
            )
            gates = (voices[0].gated(), voices[1].gated(), voices[2].gated())
            level = min(1.0, sum(v.envelope_level for v in voices) / len(voices))
        return MusicModulation(
            level=level,
            onset=0.0,
            beat_phase=0.0,
            bpm=0.0,
            voice_freqs=freqs,
            voice_gates=gates,
        )

    def process_frame(self, current_time: float) -> bool:
        if self.is_done:
            return False
        if (current_time - self.start_time) >= self.duration_s:
            return False

        # Register tracking and ADSR advancement happen on the poll thread (see
        # _poll_regs); this only reads the resulting voice state under the lock.
        # Env levels span every chip so the silence check does not end a tune
        # whose primary chip rests while another plays.
        window_emus = self._scope_emulators()
        with self._reg_lock:
            window_controls = [[emu.voices[v].control for emu in window_emus] for v in range(3)]
            env_levels = [v.envelope_level for emu in self._emulators for v in emu.voices]

        # A short non-looping subtune that has gone fully silent ends the scene
        # early instead of holding a flat scope.
        if self._check_end_of_tune(current_time, env_levels):
            return False

        # Emitted only when a window's waveform select actually changes.
        if self.color_mode == "per_waveform":
            for v_idx in range(3):
                changed = False
                colors: list[int] = []
                for c, ctrl in enumerate(window_controls[v_idx]):
                    wave_now = primary_waveform(ctrl)
                    if wave_now != self._last_window_wave[v_idx][c]:
                        changed = True
                        self._last_window_wave[v_idx][c] = wave_now
                    colors.append(self._voice_color_now(v_idx, window_emus[c]))
                if changed:
                    self._paint_strip_color_row(v_idx, colors)

        self._render_hires()
        return True

    def _check_end_of_tune(self, current_time: float, env_levels: list[float]) -> bool:
        """Return True when the tune has been silent long enough to end the
        scene. Arms only after the first audible envelope (so a slow-to-start
        tune isn't killed), tracks the start of the current all-silent
        window, and fires after END_SILENCE_S of continuous silence."""
        sounding = any(e >= ENV_SILENCE_EPS for e in env_levels)
        if sounding:
            self._ever_sounded = True
            self._silence_since = None
            return False
        if not self._ever_sounded:
            return False
        if self._silence_since is None:
            self._silence_since = current_time
            return False
        if current_time - self._silence_since >= self.END_SILENCE_S:
            log.info(
                "waveform: %r silent %.1fs after sounding — ending scene",
                self.name,
                self.END_SILENCE_S,
            )
            return True
        return False

    def _build_title_line(self) -> str:
        """Return the 40-char title row: song title left-justified, composer
        right-justified. The song number lives on the metadata row now (see
        _build_metadata_line), so this row is stable across subtune switches."""
        name = (self.header.name.strip() or os.path.basename(self._sid_file)).upper()
        author = self.header.author.strip().upper() or "?"
        return _layout_lr(name, author)

    def _build_clock_display(self) -> str:
        """Return the right-justified metadata field: the SID's composed-for
        video standard + chip (e.g. "PAL 8580"). When the SID targets one
        definite standard that differs from the current playback system, show
        the mismatch as "native→system" (e.g. "PAL→NTSC 8580") — the arrow is a
        mirrored left-arrow glyph, placed by _paint_metadata_row. Ambiguous
        ("PAL+NTSC"), unknown, or matching standards show the native value
        alone."""
        native = (self.header.clock or "").upper()
        chip = self.header.sid_model or "?"
        if native in ("PAL", "NTSC") and native != self._system:
            clock = f"{native}{_SYSTEM_MISMATCH_ARROW}{self._system}"
        else:
            clock = native or "?"
        return f"{clock} {chip}"

    def _build_metadata_line(self) -> str:
        """Return the 40-char metadata row: "SONG xx/yy" + copyright left-
        justified, clock + chip right-justified. The song number is zero-padded
        to the width of num_songs (so "01/11" not "1/11") — keeps the SHIFT-
        update window a constant width regardless of which subtune is current."""
        w = self._song_num_width
        song_str = f"{self.song:0{w}d}"
        copyright_str = (self.header.released.strip() or "?").upper()
        left = f"SONG {song_str}/{self.header.num_songs}  {copyright_str}"
        return _layout_lr(left, self._build_clock_display())

    def _paint_title_row(self) -> None:
        line = self._build_title_line()
        fg = C64_COLORS.get(TITLE_TEXT_COLOR, C64_COLORS["white"])
        self._paint_text_row(
            TITLE_ROW, line, fg, RegionID.WAVE_TITLE_BITMAP, RegionID.WAVE_TITLE_SCREEN
        )

    def _paint_metadata_row(self) -> None:
        line = self._build_metadata_line()
        fg = C64_COLORS.get(METADATA_TEXT_COLOR, C64_COLORS["light gray"])
        # The mismatch arrow is a right-arrow synthesized by horizontally
        # mirroring the ROM left-arrow (← screen code $1F) — the charset has no
        # native → cell. Only build the override when the sentinel is present.
        glyph_overrides: dict[str, bytes] | None = None
        if _SYSTEM_MISMATCH_ARROW in line:
            assert self._glyphs is not None
            left_arrow = self._glyphs[
                LEFT_ARROW_SCREEN_CODE * CELL_PX : (LEFT_ARROW_SCREEN_CODE + 1) * CELL_PX
            ]
            glyph_overrides = {_SYSTEM_MISMATCH_ARROW: _mirror_glyph_h(left_arrow)}
        self._paint_text_row(
            META_ROW,
            line,
            fg,
            RegionID.WAVE_META_BITMAP,
            RegionID.WAVE_META_SCREEN,
            glyph_overrides=glyph_overrides,
        )
