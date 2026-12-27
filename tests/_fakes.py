"""Shared test doubles. Import these instead of redefining per-file FakeAPIs.

The unified `FakeAPI` exposes the full write/read surface of
`Ultimate64API` (write_memory, write_memory_file, write_regs, write_region,
invalidate_cache, read_memory, close, flush) plus the waveform-specific
helpers (run_sid_player, cue_song_reinit, silence_sid, restore_kernal_irq_vector).

Snapshots: tests inspect the last-write-per-address via `regions`, `regs`,
`mem_files`, `memories`. Chronology: `writes` is a flat list of every
write_memory_file call as (addr_upper, bytes). Read injection: set
`canned_regs` to drive read_memory($D400, 25); other reads return None.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import time
import unittest
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import Any
from unittest import mock

from c64cast import _midi
from c64cast._wire_log import LogThrottle
from c64cast.hw import vdc
from c64cast.hw.backend import DacPacing, HardwareProfile, NmiSampleStore
from c64cast.hw.c64 import DEFAULT_DAC_SAMPLE_RATE, actual_rate_for_latch, kernal_cia1_latch


def _save_logging_state() -> Callable[[], None]:
    """Snapshot what `configure_logging` writes, and return the function that
    puts it back: the root logger's handlers and level, and the level and
    filter list of every logger in `cli_commands.HELD_BACK_LOGGERS`. A root
    handler added after the snapshot is closed on restore, so a `--log-file`
    the code under test opened does not stay open for the worker's lifetime.
    """
    from c64cast.app import cli_commands

    held_back = [name for names, _ in cli_commands.HELD_BACK_LOGGERS for name in names]
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    saved = {
        name: (logging.getLogger(name).level, logging.getLogger(name).filters[:])
        for name in held_back
    }

    def restore() -> None:
        for handler in root.handlers[:]:
            if handler not in handlers:
                handler.close()
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, (lvl, filters) in saved.items():
            logger = logging.getLogger(name)
            logger.setLevel(lvl)
            logger.filters[:] = filters

    return restore


class RestoresLogging(unittest.TestCase):
    """Base class for a test that calls `configure_logging`.

    That function moves the root logger's handlers and level, and writes a
    level and a poll filter onto every logger in
    `cli_commands.HELD_BACK_LOGGERS` — all of which belong to the process and
    outlive the test. The held-back names are read from the subject rather
    than listed here, so a logger added to that table is restored without
    anyone remembering to add it twice; a test module asserting *which*
    loggers move still spells its own list out.
    """

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(_save_logging_state())


@contextlib.contextmanager
def quiet_logging() -> Iterator[None]:
    """Swallow log records for the duration of the block, and undo any
    logging reconfiguration the code under test performs — the same state
    `RestoresLogging` restores.

    Use this only where the log line is incidental to what the test asserts.
    Where the message *is* the documented behavior, `assertLogs` says so and
    silences it at the same time — prefer that. (`logging.disable` outranks
    `assertLogs`, so the two must not nest.)

    Restoring the root logger is the half that matters beyond the test's own
    output: `cli.main()` calls `configure_logging`, which clears the root
    handlers and installs its own. That handler outlives the test, so every
    later INFO record in the same worker process — from modules with no
    connection to the CLI — prints to the console mid-run.
    """
    restore = _save_logging_state()
    previous = logging.getLogger().manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(previous)
        restore()


@contextlib.contextmanager
def tmp_cwd() -> Iterator[str]:
    """Run the block from an empty temporary directory, restoring cwd after.

    For anything that resolves a *relative* default — `assets/videos/`,
    `assets/pictures/`, `./c64cast.toml`. The suite runs from the checkout, so
    those probes otherwise answer from whatever media the developer happens to
    keep there: a test asserting "this scene cannot be resolved" passes on a
    clean checkout and on CI, and would quietly assert the opposite on a
    machine with a video in `assets/videos/`. The filesystem sandbox
    (`tests/_fs_sandbox.py`) now rejects that read outright, and this is the
    fix it points at.
    """
    previous = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            yield tmp
        finally:
            os.chdir(previous)


@contextlib.contextmanager
def no_inherited_git_env(*, isolate_config: bool = False) -> Iterator[None]:
    """Drop every ``GIT_*`` variable for the block, so a `git` subprocess acts
    on the repository it was *told* to act on.

    The suite runs inside the pre-commit hook, and ``git commit`` exports
    ``GIT_DIR`` and ``GIT_INDEX_FILE`` to its hooks. Those outrank ``-C``, so a
    fixture that builds a scratch repo and calls ``git -C <tmp> config …``
    writes to the **real checkout's** ``.git`` instead — which is how
    ``user.name = Test`` came to author 17 commits across four branches before
    anyone noticed. ``tests/_fs_sandbox.git_env_conflict`` now fails a test that
    does it; this is the fix it points at.

    ``isolate_config=True`` additionally points ``GIT_CONFIG_GLOBAL`` at an
    empty file and ``GIT_CONFIG_SYSTEM`` at ``os.devnull``, for a test that
    *reads* config. Dropping those two is not enough on its own: unset is what
    tells git to fall back to the developer's own ``~/.gitconfig`` and to
    ``/etc/gitconfig``, so a value there would decide what the test asserts.
    """
    environ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if isolate_config:
        empty = os.path.join(tempfile.mkdtemp(), "gitconfig")
        with open(empty, "w", encoding="utf-8") as fh:
            fh.write("")
        environ["GIT_CONFIG_GLOBAL"] = empty
        environ["GIT_CONFIG_SYSTEM"] = os.devnull
    with mock.patch.dict(os.environ, environ, clear=True):
        yield


class MachineSettingsIsolation:
    """Point **both** of ``paths.py``'s environment overrides into a private
    temporary directory *fresh for this module*.

    The suite-wide redirect in ``tests/_fs_sandbox.py`` already points both
    somewhere throwaway for every module, so hermeticity no longer depends on
    remembering this — what this adds is a directory nothing else has written
    to, which is what a module that itself writes machine settings or
    calibrations wants. Use from a module's ``setUpModule``/``tearDownModule``:

        _iso = MachineSettingsIsolation()
        def setUpModule():
            _iso.start()
        def tearDownModule():
            _iso.stop()

    ``$C64CAST_SETTINGS`` points at a path that does not exist (the settings
    file is *read*, and "absent" is the state a defaults test wants).
    ``$C64CAST_DATA_DIR`` points at a real, empty directory (the data dir is
    *written*, and its writers create it). It covered only the first when it
    was added, which the name did not say.
    """

    def __init__(self) -> None:
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._patch: object | None = None

    def start(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        missing = os.path.join(self._tmp.name, "no-such-settings.toml")
        data_dir = os.path.join(self._tmp.name, "data")
        os.makedirs(data_dir, exist_ok=True)
        self._patch = mock.patch.dict(
            os.environ, {"C64CAST_SETTINGS": missing, "C64CAST_DATA_DIR": data_dir}
        )
        self._patch.start()  # type: ignore[attr-defined]

    def stop(self) -> None:
        if self._patch is not None:
            self._patch.stop()  # type: ignore[attr-defined]
            self._patch = None
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


class FakeSocketDMA:
    """Stand-in for the `socket_dma` attribute on Ultimate64API. Records
    REUWRITE calls so tests can verify what went to the REU."""

    def __init__(self):
        self.reuwrites: list[tuple[int, bytes]] = []

    def reuwrite(self, reu_offset: int, data: bytes) -> None:
        self.reuwrites.append((reu_offset, bytes(data)))


class FakeAPI:
    def prioritize_writes_from_this_thread(self) -> None:
        self.prioritized_threads.append(threading.current_thread().name)

    def __init__(self):
        self.prioritized_threads: list[str] = []
        self.regions: dict[int, bytes] = {}
        self.regs: dict[str, tuple[int, ...]] = {}
        self.mem_files: dict[str, bytes] = {}
        self.memories: dict[str, str] = {}
        self.writes: list[tuple[str, bytes]] = []
        # Sequential (op_name, *args) log for cross-surface ORDER assertions;
        # the per-surface attributes below are last-write-wins.
        self.ops: list[tuple] = []
        self.cache_invalidations = 0
        self.nmi_consumer_notes: list[bool] = []
        self.nmi_consumer_stores: list[NmiSampleStore | None] = []
        self.nmi_period_notes: list[tuple[NmiSampleStore, object]] = []
        self.region_invalidations: list[int] = []
        self.sid_played: tuple[bytes, int] | None = None
        self.cue_song_reinits: list[int] = []
        self.cue_song_reinit_play_banks: list[int | None] = []
        self.canned_regs: bytes = bytes(25)
        self.socket_dma = FakeSocketDMA()
        # Ultimate REST config surface: tests opt in with a
        # `supports_config=True` profile and seed `config_store`.
        self.config_puts: list[tuple[str, str, str]] = []
        self.config_store: dict[str, dict[str, str]] = {}
        self.device_info: dict[str, str] | None = None
        # Mirrors the real backends' `profile`; `supports_reu=False` models
        # the TeensyROM.
        self.profile = HardwareProfile(name="Fake", family="fake")
        # C64Backend.delivery_epoch; a test bumps it to model a lost write.
        self._delivery_epoch = 0
        self._thread_losses: dict[int, int] = {}

    @property
    def delivery_epoch(self) -> int:
        return self._delivery_epoch

    @delivery_epoch.setter
    def delivery_epoch(self, value: int) -> None:
        """A rise is a lost write, charged to the thread that raised it, as
        `write_loss_mark` charges a real backend's losses."""
        ident = threading.get_ident()
        self._thread_losses[ident] = self._thread_losses.get(ident, 0) + max(
            0, value - self._delivery_epoch
        )
        self._delivery_epoch = value

    def write_loss_mark(self) -> int:
        return self._thread_losses.get(threading.get_ident(), 0)

    def writes_lost_since(self, mark: int) -> bool:
        return self.write_loss_mark() != mark

    @classmethod
    def ultimate(cls, *, supports_config: bool = True) -> FakeAPI:
        """A FakeAPI presenting as a config-capable Ultimate — the profile
        the SID volume / panning / autoconfig and DAC-calibration paths gate
        on. The multi-SID surface flag tracks `supports_config` because this
        factory models a U64, where the two arrive together (a U2+-shaped
        fake sets `supports_sid_config=False` explicitly). Seed `config_store`
        afterward to model mixer items / sockets."""
        api = cls()
        api.profile = HardwareProfile(
            name="Fake U64",
            family="fake",
            supports_config=supports_config,
            supports_sid_config=supports_config,
            supports_system_mode=supports_config,
        )
        return api

    @classmethod
    def u2plus(cls) -> FakeAPI:
        """A FakeAPI presenting as a refined Ultimate II+: config API present,
        no multi-SID surface, emulated-stereo-SID surface granted (the state
        refine_capabilities leaves a real U2+ in). Seed
        `config_store["Audio Output Settings"]` to model the topology."""
        api = cls()
        api.profile = HardwareProfile(
            name="Fake U2+",
            family="fake",
            supports_config=True,
            supports_sid_config=False,
            supports_emusid_mixer=True,
        )
        return api

    def write_memory(self, addr, data_hex):
        self.memories[str(addr).upper()] = data_hex
        self.ops.append(("write_memory", str(addr).upper(), data_hex))

    def write_memory_file(self, addr, data):
        b = bytes(data)
        key = str(addr).upper()
        self.mem_files[key] = b
        self.writes.append((key, b))
        self.ops.append(("write_memory_file", key, b))

    def write_regs(self, base, *vals):
        self.regs[str(base).upper()] = tuple(vals)
        self.ops.append(("write_regs", str(base).upper(), tuple(vals)))

    def write_region(self, addr, data, region_id=None):
        b = bytes(data)
        self.regions[addr] = b
        self.ops.append(("write_region", addr, b, region_id))
        return len(b)

    def reu_write(self, reu_offset, data):
        self.socket_dma.reuwrite(reu_offset, data)

    def invalidate_cache(self):
        self.cache_invalidations += 1

    def dac_pacing(self, *, bitmap, multicolor, staged=False):
        tempo = (0.88 if multicolor else 0.89) if bitmap else 1.0
        return DacPacing(DEFAULT_DAC_SAMPLE_RATE, tempo)

    def note_nmi_consumer(self, active, store=None):
        self.nmi_consumer_notes.append(active)
        self.nmi_consumer_stores.append(store)

    def note_nmi_period(self, store):
        self.nmi_period_notes.append((store, self.regs.get("DD04")))

    def invalidate_region(self, region_id):
        self.region_invalidations.append(region_id)

    def read_memory(self, address, length, timeout=1.0):
        if address == 0xD400 and length == 25:
            return self.canned_regs
        return None

    def run_sid_player(
        self,
        sid_bytes,
        song=0,
        timeout=5.0,
        *,
        avoid=None,
        play_bank=None,
        defer_audio=False,
        play_rate=None,
    ):
        self.sid_played = (bytes(sid_bytes), song)
        self.sid_played_avoid = avoid
        self.sid_played_play_rate = play_rate
        self.sid_played_play_bank = play_bank
        self.sid_deferred = defer_audio
        # Mirrors the real backends: deferred audio starts at begin_sid_audio().
        if not defer_audio:
            self._sid_audio_start = time.time()

    def begin_sid_audio(self):
        self.sid_audio_began = True
        if getattr(self, "_sid_audio_start", None) is None:
            self._sid_audio_start = time.time()

    def sid_audio_start_time(self):
        return getattr(self, "_sid_audio_start", None)

    def cue_song_reinit(self, song, *, play_bank=None):
        self.cue_song_reinits.append(song)
        self._sid_audio_start = time.time()
        self.cue_song_reinit_play_banks.append(play_bank)

    def put_config_item(self, category, item, value, *, timeout=3.0):
        self.config_puts.append((category, item, value))
        self.config_store.setdefault(category, {})[item] = value

    def get_config_category(self, category, *, timeout=3.0):
        return dict(self.config_store.get(category, {}))

    def get_device_info(self, *, timeout=3.0):
        # `device_info` None mirrors firmware with no GET /v1/info (raises).
        if self.device_info is None:
            raise RuntimeError("no device info (fake)")
        return dict(self.device_info)

    def set_sid_play_enabled(self, enabled):
        self.ops.append(("set_sid_play_enabled", enabled))

    def silence_sid(self):
        self.regs["SILENCE"] = ()

    def restore_kernal_irq_vector(self):
        self.regs["RESTORE_IRQ"] = ()

    def restore_kernal_play_rate(self):
        self.regs["RESTORE_PLAY_RATE"] = ()

    def sid_vsync_play_rate_hz(self):
        # Kernal jiffy rate, ~60 Hz on both standards; a fake never retunes it.
        return actual_rate_for_latch(kernal_cia1_latch(self.profile.system), self.profile.system)

    def close(self):
        pass

    def flush(self, timeout=5.0):
        pass


def sid_images(api: FakeAPI, base: int = 0xD400) -> Iterator[bytes]:
    """The SID's 25 registers at `base` after each write in `api.ops` that
    reached any of them."""
    chip = bytearray(25)
    for op, addr, *rest in api.ops:
        if op == "write_regs":
            values = bytes(rest[0])
        elif op == "write_memory":
            values = bytes.fromhex(rest[0])
        else:
            continue
        start = int(addr, 16) - base
        if 0 <= start < len(chip):
            chip[start : start + len(values)] = values
            yield bytes(chip)


def sid_is_audible(image: bytes) -> bool:
    waveforms = (image[0x04] | image[0x0B] | image[0x12]) & 0xF0
    return bool(waveforms or image[0x18])


def mock_backend(**attrs: Any) -> mock.MagicMock:
    """A MagicMock backend with a real `HardwareProfile`: a scene looks its
    screen aspect up by `profile.system`, which a MagicMock attribute is not
    a key for."""
    api = mock.MagicMock(**{"hardware_palette": None, **attrs})
    api.profile = HardwareProfile(name="Fake", family="fake")
    return api


def make_psid(
    *,
    magic: bytes = b"PSID",
    load: int = 0x1000,
    init: int = 0x1000,
    play: int = 0x1001,
    num_songs: int = 1,
    start_song: int = 1,
    second_sid_addr: int = 0,
    model: str | None = None,
    second_model: str | None = None,
    clock: str | None = None,
    speed: int = 0,
    payload: bytes | tuple[int, ...] | list[int] = (0x60, 0x60),
) -> bytes:
    """Minimal runnable PSID v2: real header fields + payload, enough for
    parse_psid_for_player + SidHostEmu to run INIT/PLAY (the defaults are an
    RTS init and play). A nonzero `second_sid_addr` ($D420-style base) makes
    it a v3 2SID header. `model` / `second_model` ("6581"/"8580") set the
    per-chip model bits in the v2+ flags field, `clock` ("PAL"/"NTSC"/
    "PAL+NTSC") the clock bits, and `speed` the per-subtune speed word (bit N
    set = subtune N+1 is CIA-timed). PSID is a real external format
    — its byte offsets live here once, so a typo'd field fails every consumer
    instead of just the one file that happened to re-type it."""
    header = bytearray(124)
    header[0:4] = magic
    header[4:6] = (2).to_bytes(2, "big")  # version
    header[6:8] = (124).to_bytes(2, "big")  # data offset (v2 header size)
    header[8:10] = load.to_bytes(2, "big")
    header[10:12] = init.to_bytes(2, "big")
    header[12:14] = play.to_bytes(2, "big")
    header[14:16] = num_songs.to_bytes(2, "big")
    header[16:18] = start_song.to_bytes(2, "big")
    header[0x12:0x16] = speed.to_bytes(4, "big")
    if second_sid_addr:
        header[4:6] = (3).to_bytes(2, "big")  # secondSIDAddress is v3+
        header[0x7A] = (second_sid_addr >> 4) & 0xFF
    # v2+ flags $76-$77 (big-endian): sidModel1 = bits 4-5, sidModel2 = bits
    # 6-7 of low byte $77; 1 = 6581, 2 = 8580.
    bits = {"6581": 1, "8580": 2}
    # clock is bits 2-3 of the same low byte: 1 = PAL, 2 = NTSC, 3 = both.
    clock_bits = {"PAL": 1, "NTSC": 2, "PAL+NTSC": 3}
    flags = (
        bits.get(model or "", 0) << 4
        | bits.get(second_model or "", 0) << 6
        | clock_bits.get(clock or "", 0) << 2
    )
    header[0x76:0x78] = flags.to_bytes(2, "big")
    return bytes(header) + bytes(payload)


def make_websid(extra_sids: Sequence[int], *, terminated: bool = True, **psid_fields: Any) -> bytes:
    """A `make_psid` tune under the unofficial websid header (version $4E),
    whose `extra_sids` words, `(address byte << 8) | flags`, run from $7A to the
    payload."""
    psid = make_psid(**psid_fields)
    words = [*extra_sids, 0] if terminated else extra_sids
    header = bytearray(psid[:0x7A]) + b"".join(word.to_bytes(2, "big") for word in words)
    header[4:6] = (0x4E).to_bytes(2, "big")
    header[6:8] = len(header).to_bytes(2, "big")
    return bytes(header) + psid[124:]


def fake_system_stack(name: str, scenes: list | None = None):
    """A SystemStack with every non-trivial field mocked — the ensemble and
    orchestrator tests only exercise `name` (and `cfg.scenes` when given)."""
    from c64cast.app.ensemble import SystemStack

    cfg = mock.MagicMock(name=f"cfg-{name}")
    cfg.scenes = scenes or []
    return SystemStack(
        name=name,
        cfg=cfg,
        api=mock.MagicMock(name=f"api-{name}"),
        audio=None,
        source=None,
        playlist=mock.MagicMock(name=f"playlist-{name}"),
        key_poller=mock.MagicMock(name=f"keyboard-{name}"),
        framebuffer=None,
        preview_window=None,
        recorder=None,
    )


def new_streamer(**overrides):
    """A bare-bones AudioStreamer over a FakeAPI (no thread started), built
    through the real __init__ — the PR #227 post-mortem: a __new__ plus
    hand-copied-state fixture went stale every time a field was added, and
    the missing field surfaced as an AttributeError deep inside a worker
    thread rather than as a fixture error. host_dma_servo defaults off so
    worker-path tests stay open-loop (no R reads); override per test."""
    from typing import cast

    from c64cast.audio.audio import AudioStreamer
    from c64cast.hw.api import Ultimate64API

    kwargs: dict = {"sample_rate": 12000, "system": "NTSC", "host_dma_servo": False}
    kwargs.update(overrides)
    return AudioStreamer(cast(Ultimate64API, FakeAPI()), **kwargs)


def discard_retired(streamer) -> None:
    """Run the DAC worker's collect once over the queue as it stands, which
    discards every blob a flush has retired, as the running worker would on
    its next take. Fails if a current blob was taken instead: the caller
    expects nothing but retired audio there."""
    was_running = streamer.running
    streamer.running = True
    try:
        n, leftover, _ = streamer._collect_until(
            bytearray(streamer.chunk_size),
            0,
            b"",
            0.0,
            generation=streamer._worker_generation,
            epoch=streamer._flush_epoch,
        )
    finally:
        streamer.running = was_running
    if n or leftover:
        raise AssertionError(f"took {n + len(leftover)} current samples")
    if not streamer.q.empty():
        raise AssertionError("the queue still holds blobs")


def lose_writes_to(api: FakeAPI, addr: int, times: int | None = None) -> None:
    """Model the link losing writes to C64 address ``addr``: each of the first
    ``times`` of them (every one, if None) lands nowhere and moves
    ``delivery_epoch``, the way a failed `_emit` or a lossy redial does. A lost
    write goes to ``api.ops`` as ``("lost", ADDR)`` and every ``flush()`` as
    ``("flush",)``, beside the writes FakeAPI already logs there."""
    key = f"{addr:04X}"
    remaining = [times]
    real_memory, real_file, real_regs = api.write_memory, api.write_memory_file, api.write_regs

    def lost(address: str) -> bool:
        if str(address).upper() != key or remaining[0] == 0:
            return False
        if remaining[0] is not None:
            remaining[0] -= 1
        api.delivery_epoch += 1
        api.ops.append(("lost", key))
        return True

    def write_memory(address, data_hex):
        if not lost(address):
            real_memory(address, data_hex)

    def write_memory_file(address, data):
        if not lost(address):
            real_file(address, data)

    def write_regs(base, *vals):
        if not lost(base):
            real_regs(base, *vals)

    def flush(timeout=5.0):
        api.ops.append(("flush",))

    api.write_memory = write_memory  # type: ignore[method-assign]
    api.write_memory_file = write_memory_file  # type: ignore[method-assign]
    api.write_regs = write_regs  # type: ignore[method-assign]
    api.flush = flush  # type: ignore[method-assign]


def lose_reu_writes_to(api: FakeAPI, reu_offset: int, times: int | None = None) -> None:
    """`lose_writes_to` for REUWRITEs: each of the first ``times`` REU writes
    starting at ``reu_offset`` (every one, if None) lands nowhere and moves
    ``delivery_epoch``. A lost one goes to ``api.ops`` as ``("lost_reu",
    offset)``, a delivered one as ``("reu_write", offset)``, and every
    ``flush()`` as ``("flush",)``."""
    remaining = [times]
    real = api.reu_write

    def reu_write(offset, data):
        if offset == reu_offset and remaining[0] != 0:
            if remaining[0] is not None:
                remaining[0] -= 1
            api.delivery_epoch += 1
            api.ops.append(("lost_reu", offset))
            return
        api.ops.append(("reu_write", offset))
        real(offset, data)

    def flush(timeout=5.0):
        api.ops.append(("flush",))

    api.reu_write = reu_write  # type: ignore[method-assign]
    api.flush = flush  # type: ignore[method-assign]


#: A, X and Y as a handler under run_irq_handler finds them: distinct and
#: non-zero, as the interrupted code leaves them on a real C64.
IRQ_ENTRY_A, IRQ_ENTRY_X, IRQ_ENTRY_Y = 0xA5, 0x5A, 0xC3
#: Where an interrupt frame pushed by run_irq_handler(..., rti=True) returns.
RTI_RETURN_ADDR = 0x0334
_RTI_PUSHED_P = 0x20  # the unused bit only; RTI must hand it back unchanged


def nmi_routine_at(r: int) -> bytes:
    """NMI_ROUTINE with its state bytes as they are once it has played up to
    ring address ``r``."""
    from c64cast.audio import audio_handlers as h

    page = r >> 8
    following = h.RING_BUFFER_HI if page + 1 == h.RING_BUFFER_END_HI else page + 1
    upper = r & 0xFF >= 0x80
    state = {
        h.READ_PTR_LO_ADDR: r & 0xFF,
        h.READ_PTR_HI_ADDR: page,
        h.NMI_HALF_BRANCH_ADDR: h.OP_BMI if upper else h.OP_BPL,
        h.NMI_NEXT_PAGE_ADDR: following if upper else page,
        **dict.fromkeys(h.COPY_SRC_HI_ADDRS, following),
        **dict.fromkeys(h.COPY_DST_HI_ADDRS, page),
    }
    assert state.keys() == h.NMI_ROUTINE_STATE_ADDRS
    routine = bytearray(h.NMI_ROUTINE)
    for addr, value in state.items():
        routine[addr - h.NMI_ROUTINE_ADDR] = value
    return bytes(routine)


def run_irq_handler(
    handler: bytes,
    *,
    addr: int = 0xC100,
    seed: dict[int, int] | None = None,
    images: dict[int, bytes] | None = None,
    rti: bool = False,
):
    """Execute hand-assembled IRQ-handler bytes on a bare py65 6502 until
    they chain into the kernal (JMP $EA31 full tail / JMP $EA81 lean tail),
    or, with ``rti=True``, until they return from the interrupt frame this
    pushes first (an NMI handler that ends in its own RTI).

    `seed` is an {address: byte} map applied before the run (trackers,
    counters, fake REU registers); `images` is an {address: bytes} map of
    other code the handler calls into (a JSR target). Returns an object with
    `memory` (the sid_host_emu.TrappedRam, so `.ram`, the `.access`
    read/write bitmap and the `.footprint` write bitmap are inspectable),
    `exit_pc` (which kernal tail was taken, or RTI_RETURN_ADDR) and `mpu`.
    The step budget turns a mis-assembled branch displacement — which JAMs
    a real C64 — into a loud failure instead of a hang, and a handler that
    leaves its own PHA unbalanced shows up as `mpu.sp != 0xFF`.

    A, X and Y start at the distinct non-zero IRQ_ENTRY_* values, so a
    store from the wrong register writes a wrong byte instead of the zero a
    reset CPU would hold. Every caller's handler promises to leave X and Y
    alone (a dispatcher JSRs the pump body inline), so that is checked here."""
    from types import SimpleNamespace

    from py65.devices.mpu6502 import MPU

    from c64cast.sid.sid_host_emu import TrappedRam

    memory = TrappedRam(track_access=True, track_footprint=True)
    memory.ram[addr : addr + len(handler)] = handler
    for image_addr, image in (images or {}).items():
        memory.ram[image_addr : image_addr + len(image)] = image
    for seed_addr, value in (seed or {}).items():
        memory.ram[seed_addr] = value
    mpu = MPU(memory=memory)
    mpu.pc = addr
    mpu.sp = 0xFF
    if rti:
        # What the 6510 pushes on taking the interrupt: PC high, PC low, P.
        for byte in (RTI_RETURN_ADDR >> 8, RTI_RETURN_ADDR & 0xFF, _RTI_PUSHED_P):
            memory.ram[0x100 + mpu.sp] = byte
            mpu.sp -= 1
        exits: tuple[int, ...] = (RTI_RETURN_ADDR,)
    else:
        exits = (0xEA31, 0xEA81)
    mpu.a, mpu.x, mpu.y = IRQ_ENTRY_A, IRQ_ENTRY_X, IRQ_ENTRY_Y
    for _ in range(5000):
        mpu.step()
        if mpu.pc in exits:
            if (mpu.x, mpu.y) != (IRQ_ENTRY_X, IRQ_ENTRY_Y):
                raise AssertionError(
                    f"handler clobbered X/Y: ${mpu.x:02X}/${mpu.y:02X}, entered with "
                    f"${IRQ_ENTRY_X:02X}/${IRQ_ENTRY_Y:02X}"
                )
            return SimpleNamespace(memory=memory, exit_pc=mpu.pc, mpu=mpu)
    raise AssertionError(f"handler never reached {[f'${e:04X}' for e in exits]} (PC=${mpu.pc:04X})")


def written_addresses(run) -> set[int]:
    """Every address a run_irq_handler run stored to, stack page included.
    The seed, the images and the pushed interrupt frame go straight into RAM
    and are not counted."""
    return {a for a, hit in enumerate(run.memory.footprint) if hit}


class FakeVdc:
    """A minimal VDC behind the ``$D600``/``$D601`` porthole. Construct with
    ``ram_kib`` (16 or 64) and ``version`` (0/1/2); pass ``.write`` / ``.read``
    to ``VdcPorthole``, or hand the whole object to :class:`VdcMachine`.

    ``busy_accesses`` keeps an R31 write pending for that many further porthole
    accesses, with the ready bit clear. An access that lands meanwhile does what
    a real 8563 R9 was measured to do: a second R31 write replaces the first, an
    R18 write moves it to the new page, and an R19 write or R31 read cancels it."""

    def __init__(self, ram_kib: int = 64, version: int = 2, busy_accesses: int = 0) -> None:
        self.regs = [0] * 38
        self.ram = bytearray(65536)
        self._mask = 0x3FFF if ram_kib == 16 else 0xFFFF
        self._version = version
        self._selected = 0
        self._busy_accesses = busy_accesses
        self._pending: int | None = None
        self._accesses_left = 0

    # -- address aliasing on 16 KiB parts --
    def _addr(self) -> int:
        return ((self.regs[vdc.R.UPDATE_HI] << 8) | self.regs[vdc.R.UPDATE_LO]) & self._mask

    def _bump_addr(self) -> None:
        a = ((self.regs[vdc.R.UPDATE_HI] << 8) | self.regs[vdc.R.UPDATE_LO]) + 1
        self.regs[vdc.R.UPDATE_HI], self.regs[vdc.R.UPDATE_LO] = (
            (a >> 8) & 0xFF,
            a & 0xFF,
        )

    def _run_block(self, count: int) -> None:
        copy = bool(self.regs[vdc.R.V_SCROLL_CTRL] & vdc.V_SCROLL_COPY_BIT)
        for _ in range(count):
            dst = self._addr()
            if copy:
                src = (
                    (self.regs[vdc.R.BLOCK_COPY_SRC_HI] << 8) | self.regs[vdc.R.BLOCK_COPY_SRC_LO]
                ) & self._mask
                self.ram[dst] = self.ram[src]
                s = src + 1
                self.regs[vdc.R.BLOCK_COPY_SRC_HI], self.regs[vdc.R.BLOCK_COPY_SRC_LO] = (
                    (s >> 8) & 0xFF,
                    s & 0xFF,
                )
            else:
                self.ram[dst] = self.regs[vdc.R.DATA]
            self._bump_addr()

    # -- a write the chip has not carried out yet --
    def _start_write(self, value: int) -> None:
        self._pending = value
        self._accesses_left = self._busy_accesses
        if not self._busy_accesses:
            self._finish_write()

    def _finish_write(self) -> None:
        if self._pending is not None:
            self.ram[self._addr()] = self._pending
            self._bump_addr()
            self._pending = None

    def _pass_time(self) -> None:
        self._accesses_left -= 1
        if self._accesses_left < 0:
            self._finish_write()

    # -- the porthole --
    def write(self, addr: int, data: bytes) -> None:
        for b in data:
            self._pass_time()
            if addr == vdc.D600_ADDR_STATUS:
                self._selected = b & 0x3F
            elif addr == vdc.D601_DATA:
                self.regs[self._selected] = b
                if self._selected == vdc.R.DATA:
                    self._start_write(b)
                elif self._selected == vdc.R.UPDATE_LO:
                    self._pending = None
                elif self._selected == vdc.R.WORD_COUNT:
                    self._run_block(b)

    def read(self, addr: int, n: int) -> bytes:
        out = bytearray()
        for _ in range(n):
            self._pass_time()
            if addr == vdc.D600_ADDR_STATUS:
                ready = vdc.STATUS_READY if self._pending is None else 0
                out.append(ready | (self._version & 0x07))
            elif addr == vdc.D601_DATA and self._selected == vdc.R.DATA:
                self._pending = None
                out.append(self.ram[self._addr()])
                self._bump_addr()
            else:
                out.append(self.regs[self._selected])
        return bytes(out)


class _PortholeRam:
    """Flat 64 KiB for py65, with ``$D600``/``$D601`` diverted to a FakeVdc.

    Banking is deliberately not modeled: the C128 MMU write that the resident
    loop makes lands in RAM here, and the cartridge stays visible at ``$8000``
    after it. That costs nothing, because the loop jumps to RAM and never looks
    back — and modeling the MMU would only test the model."""

    def __init__(self, fake: FakeVdc) -> None:
        self.ram = bytearray(65536)
        self.fake = fake

    def __getitem__(self, index):
        if isinstance(index, slice):
            return self.ram[index]
        if index in (vdc.D600_ADDR_STATUS, vdc.D601_DATA):
            return self.fake.read(index, 1)[0]
        return self.ram[index]

    def __setitem__(self, index, value) -> None:
        if isinstance(index, slice):
            self.ram[index] = value
        elif index in (vdc.D600_ADDR_STATUS, vdc.D601_DATA):
            self.fake.write(index, bytes([value & 0xFF]))
        else:
            self.ram[index] = value & 0xFF

    def __len__(self) -> int:
        return len(self.ram)


class VdcMachine:
    """A bare 6502 running a C128-mode cartridge image against a FakeVdc.

    Enough of a C128 to execute ``hw/vdc_rom.py``'s ROM end to end — the parts
    it needs are RAM, a CPU, and the porthole. The step budgets turn a
    mis-assembled branch, which would hang a real machine, into a failed
    assertion."""

    def __init__(self, rom: bytes, load: int = 0x8000) -> None:
        from py65.devices.mpu6502 import MPU

        self.vdc = FakeVdc()
        self.memory = _PortholeRam(self.vdc)
        self.memory.ram[load : load + len(rom)] = rom
        self.mpu = MPU(memory=self.memory)
        self.mpu.pc = load
        self.mpu.sp = 0xFF

    def run_to(self, target_pc: int, budget: int = 400_000) -> None:
        """Step until PC reaches ``target_pc``."""
        for _ in range(budget):
            if self.mpu.pc == target_pc:
                return
            self.mpu.step()
        raise AssertionError(
            f"never reached ${target_pc:04X} in {budget} steps (PC=${self.mpu.pc:04X})"
        )

    def run_until_byte(self, addr: int, value: int, budget: int = 400_000) -> None:
        """Step until RAM at ``addr`` holds ``value`` — how the host waits for
        the resident loop to acknowledge a command."""
        for _ in range(budget):
            if self.memory.ram[addr] == value:
                return
            self.mpu.step()
        raise AssertionError(
            f"${addr:04X} never became ${value:02X} in {budget} steps "
            f"(is ${self.memory.ram[addr]:02X}, PC=${self.mpu.pc:04X})"
        )

    def steps(self, n: int) -> None:
        for _ in range(n):
            self.mpu.step()


def unspendable_budget(seconds: float = 6.0):
    """A `HostEmuBudget` on a clock that never advances, so it cannot expire.

    A test that hands a scan loop a default `HostEmuBudget()` is asserting
    against the real `time.monotonic`, which makes the assertion depend on how
    loaded the machine is: the loop breaks out early, returns its
    all-rejected fallback, and the test fails for a reason that has nothing to
    do with what it is about. Tests *about* the budget inject a spent one
    instead — see the `HostEmuBudget(0.0, clock=...)` uses in
    tests/test_sid_host_emu.py.
    """
    from c64cast.sid.sid_host_emu import HostEmuBudget

    return HostEmuBudget(seconds, clock=lambda: 0.0)


def fake_host_emu(**attrs):
    """A `SidHostEmu` stand-in already answering "healthy" for every flag a
    scene consults, plus whatever `attrs` override.

    Every default here is a trap a bare `MagicMock` walks straight into,
    because an unset attribute is a truthy object rather than a falsy one:
    `last_routine_capped` then reads as "this pass never terminated", which
    the PLAY pre-flight turns into a false rejection, and `init_truncation`
    reads as "INIT stopped short", which makes the scene warn about a
    truncation that never happened. `regs()` and `play_rate_hz()` have to
    return real values because the scene does float math on them.

    One builder rather than five hand-configured `setUp`s: the flags were
    copied between them by hand, so each new one had to be remembered in
    every copy — and three of the five leaked a WARNING into the test output
    the first time one was added.
    """
    emu = mock.MagicMock()
    emu.regs.return_value = bytes(25)
    emu.retriggers.return_value = (False, False, False)
    emu.last_routine_capped = False
    emu.any_routine_capped = False
    emu.saw_undecodable_opcode = False
    emu.init_truncation = None
    emu.silent_without_play = True
    emu.sid_bases = (0xD400,)
    emu.play_rate_hz.return_value = 60.0
    for name, value in attrs.items():
        setattr(emu, name, value)
    return emu


def bare_waveform_scene(**attrs):
    """A WaveformScene that skips the SID-loading __init__ (which needs a
    real PSID file + emulator bring-up); each caller sets exactly the
    attributes its method under test reads. One builder instead of a
    re-implemented ``_scene()`` per TestCase."""
    from c64cast.sid.waveform import WaveformScene

    scene = WaveformScene.__new__(WaveformScene)
    for name, value in attrs.items():
        setattr(scene, name, value)
    return scene


def logged_exception_type(record: logging.LogRecord) -> type[BaseException] | None:
    """The class of the exception `record` carries a traceback for, or None
    when it carries none.

    `assertIsNotNone(record.exc_info)` does not answer this question.
    `Logger._log` gates on `if exc_info:` and otherwise stores the argument
    verbatim, so an emitter that passes `exc_info=False` puts `False` on the
    record — not `None` — and the record goes out with no traceback while the
    `assertIsNotNone` stays green. Asserting the type the fixture raised is
    what distinguishes the two.
    """
    return record.exc_info[0] if record.exc_info else None


def frozen_throttle(logger: logging.Logger, **kwargs) -> LogThrottle:
    """A `LogThrottle` whose clock never advances, so its report window never
    closes and it emits exactly one record for the life of the test.

    A throttle test loops hundreds of times and asserts *exactly one* record,
    which quietly makes THROTTLE_INTERVAL_S part of the assertion: outlast the
    window and a second record goes out, on a gate that is working. The margin
    is wide today — 960 `pack_slot` calls measure 3 ms against a 1 s window —
    but it is a margin, and the tests read as though they were about the gate.

    Signature-compatible with `LogThrottle` itself so it can stand in for the
    class — see [frozen_throttles] — which means it has to tolerate a site that
    passes its own `monotonic`. Overriding rather than colliding: the whole
    point of standing in for the class is that every construction in the module
    gets frozen, and a site that spells its clock explicitly is the one most
    likely to be the one under test.

    Called directly by a test that owns the throttle it asserts on, which is
    every wire-triggered site now that they take one as an argument. This name
    used to belong to a context manager that patched a module-level throttle by
    attribute; there are no module-level throttles left to patch, and a
    `LogThrottle` used in a `with` fails loudly, so the rename cannot pass
    silently for a stale caller.
    """
    kwargs["monotonic"] = lambda: 0.0
    return LogThrottle(logger, **kwargs)


@contextlib.contextmanager
def frozen_throttles(module) -> Iterator[None]:
    """Freeze every `LogThrottle` a module builds while the block runs.

    The companion to [frozen_throttle], for a module that builds its throttles
    itself — per-instance attributes, or a factory a caller goes through — where
    there is no one instance to hand the test. What gets patched is the class
    the module constructs them with, so every throttle built inside the block
    is frozen.
    """
    with mock.patch.object(module, "LogThrottle", frozen_throttle):
        yield


class FakeTime:
    """A stand-in for the stdlib ``time`` module with some functions replaced.

    Bind it over a **module's own** ``time`` name::

        with mock.patch.object(api, "time", FakeTime(sleep=lambda _s: None)):
            ...                       # api.time.sleep() returns at once

    and never over an attribute of the stdlib module itself
    (``mock.patch("c64cast.hw.api.time.sleep")``, which resolves through the
    alias to the one shared module object). The latter rebinds the function for
    the entire process, so every thread in the suite gets it too — and the suite
    leaves worker threads running. A worker measuring an interval against a
    clock that never advances, or skipping a sleep it needed, is a flake with no
    connection to the test that caused it. The same aliasing already broke the
    preview pump tests under ``make coverage``, where every module shares one
    process. It also hides which module actually reads the clock: four waveform
    tests pinned ``waveform.time.monotonic`` to steer code in ``sid_host_emu``,
    and ``waveform`` never calls ``monotonic`` at all.

    Each keyword pins one name. A callable is installed as it is — pass a
    ``MagicMock`` when the test wants to assert on the calls — and anything else
    is returned as a constant, whatever arguments the caller passes, so
    ``FakeTime(sleep=None)`` is a working no-op sleep and not a ``TypeError``
    from inside the code under test. Every other name delegates to the real
    module, so code that also calls ``time.monotonic()`` or ``time.sleep()``
    while the fake is installed keeps working.
    """

    def __init__(self, **pinned) -> None:
        def constant(value):
            return lambda *_args, **_kwargs: value

        self._pinned = {
            name: value if callable(value) else constant(value) for name, value in pinned.items()
        }

    def __getattr__(self, name: str):
        pinned = self.__dict__.get("_pinned", {})
        if name in pinned:
            return pinned[name]
        return getattr(time, name)


class FrozenClock(FakeTime):
    """A [FakeTime] whose one pinned clock the test drives itself.

        with mock.patch.object(scenes, "time", FrozenClock(10.0)):
            ...                       # scenes.time.time() == 10.0

    ``step`` makes the clock advance by itself, one increment per reading, which
    is what a test pricing an interval needs::

        with mock.patch.object(sid_host_emu, "time", FrozenClock(0.0, "monotonic", 0.1)):
            ...               # each monotonic() reading is 100 ms after the last

    That is what ``side_effect=itertools.count(0.0, 0.1)`` did, minus the
    process-wide aliasing [FakeTime] is about. Further keywords pin more names
    the same way [FakeTime] does.
    """

    def __init__(self, now: float = 0.0, attr: str = "time", step: float = 0.0, **pinned) -> None:
        if attr in pinned:
            raise TypeError(
                f"{attr!r} is both this clock's pinned name and a keyword pin — pass "
                f"one or the other. Without this, the same name reaches super() twice "
                f"and Python raises 'got multiple values for keyword argument', which "
                f"does not say which name or which of the two spellings to drop."
            )
        self._now = float(now)
        self._step = float(step)
        super().__init__(**{attr: self._read}, **pinned)

    def advance(self, dt: float) -> None:
        """Move the pinned clock forward — lets a test drive a poller's tick
        state machine on virtual time (each tick exactly poll_interval_s
        apart) instead of racing a real thread against wall time."""
        self._now += dt

    def _read(self) -> float:
        now = self._now
        self._now += self._step
        return now


class SleepDrivenClock:
    """A time-module stand-in that only the code under test advances.

    The counterpart to [FrozenClock], which the *test* drives. Bind it over a
    **module's own** ``time`` name, as [FakeTime] describes::

        with mock.patch.object(audio_mod, "time", SleepDrivenClock()):
            ...           # the worker's deadlines are priced in virtual time

    A loop that paces itself then advances exactly one interval per iteration
    however loaded the host is, which is what its call sites need: a poll fake
    answering "not yet" twice raced a real deadline whenever a parallel worker
    stalled between two of its reads, and ``audio.py``'s drip marks a slot late
    by comparing its deadline against the clock, so one OS scheduling overshoot
    cascaded through every remaining slot in the chunk.

    Only the module bound over reads this clock; the test keeps the host's, so a
    harness timeout still bounds a hang.

    ``time``, ``monotonic`` and ``perf_counter`` read one timeline. The start is
    nonzero so a reading cannot be mistaken for a ``0.0`` "never happened"
    sentinel, and a negative ``sleep`` raises ``ValueError`` as the real module
    does. Unlike [FakeTime] nothing here delegates: an unpinned name raises
    ``AttributeError`` instead of handing the code under test a host reading on
    a different timeline.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)

    def monotonic(self) -> float:
        return self._now

    perf_counter = monotonic
    time = monotonic

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self._now += seconds


#: A JSON document nested too deeply to decode: `json.loads` raises
#: RecursionError on it rather than ValueError. Since CPython 3.14 the C
#: decoder is bounded by the thread's real stack, not `sys.getrecursionlimit()`,
#: so the depth it takes follows the stack rlimit: 100,000 levels overflow an
#: 8 MiB stack but not the 64 MiB one `make test` gets on macOS. Ten million
#: overflow both. tests/test_json_body.py asserts the premise, so a stack that
#: holds this fails there instead of passing the readers' tests vacuously.
TOO_DEEP_JSON = b"[" * 10_000_000


class FakeMidiPort:
    """A mido port fed from the test. A poll after `close()` is recorded
    rather than raised, because the readers under test swallow exceptions."""

    def __init__(self, *messages: Any) -> None:
        self._queue = deque(messages)
        self.sent: list[Any] = []
        self.closed = False
        self.polled_after_close = False

    def feed(self, message: Any) -> None:
        self._queue.append(message)

    def poll(self) -> Any:
        if self.closed:
            self.polled_after_close = True
            return None
        return self._queue.popleft() if self._queue else None

    def send(self, message: Any) -> None:
        self.sent.append(message)

    def close(self) -> None:
        self.closed = True


class FakeMidiDevices:
    """Stands in for `c64cast._midi.mido` while `patch()` is active: lists
    `name` until `unplug`, and each open hands out the next of `opens`,
    raising it instead when it is an exception."""

    def __init__(self, name: str, opens: list[Any]) -> None:
        self.name = name
        self.names = [name]
        self.opens = list(opens)
        self.opened: list[str] = []

    def patch(self) -> Any:
        fake = mock.MagicMock()
        fake.get_input_names.side_effect = lambda: list(self.names)
        fake.open_input.side_effect = self._open
        fake.open_output.side_effect = self._open
        return mock.patch.object(_midi, "mido", fake)

    def _open(self, name: str) -> Any:
        self.opened.append(name)
        port = self.opens.pop(0)
        if isinstance(port, BaseException):
            raise port
        return port

    def unplug(self, watch: Any) -> None:
        self.names.clear()
        watch.check()

    def replug(self, watch: Any) -> None:
        self.names[:] = [self.name]
        watch.check()


def wait_for(condition: Callable[[], object], timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


class FakeMidiSystem:
    """Stands in for `mido` as the host's MIDI system: which ports it lists, and
    every port it opened."""

    def __init__(self, *inputs: str, outputs: tuple[str, ...] = ()) -> None:
        self.inputs = list(inputs)
        self.outputs = list(outputs)
        self.opened: list[FakeMidiPort] = []
        self.failure: Exception | None = None

    def get_input_names(self) -> list[str]:
        if self.failure is not None:
            raise self.failure
        return self.inputs

    def get_output_names(self) -> list[str]:
        return self.outputs

    def open_input(self, _name: str) -> FakeMidiPort:
        port = FakeMidiPort()
        self.opened.append(port)
        return port


def draw_only_the_text(
    _mode: object, _api: object, img: Any, _overlays: object, t: float, *_: object, **kwargs: Any
) -> None:
    """Stands in for `scenes._render_with_overlays` where a test wants the text
    a scene puts on its frames and none of the rendering."""
    kwargs["add_text"](img, t)
