"""Hardware abstraction layer for the C64 targets c64cast can drive.

  * **`C64Backend`** — the ABC every backend implements. The *write path*
    (`write_memory*`, `write_regs`, `write_region`, `flush`, plus the
    host-side cache/listener/stats bookkeeping) is **mandatory**; everything
    that needs a *response* from the machine (`read_memory`), a firmware
    *runner* (`reset`, `run_*`), the REU, or the config API is
    **capability-gated**, defaulting to a raising implementation the caller
    is expected to have gated on the matching `profile.supports_*` flag.
  * **`HardwareProfile`** — what a given device can do (capability flags) and
    the limits it operates under (frame-rate cap, write-rate ceiling, the link
    cost model, the C64 memory map it assumes). Carried as `backend.profile`.
  * **`BufferedWriteBackend`** — the shared host-side write path (register
    coalescing, the per-region delta cache, listeners, stats) over a single
    per-backend transport primitive, `_emit`.
  * **`make_backend(cfg)`** — the factory the CLI/doctor call instead of
    constructing a concrete backend directly.

See docs/architecture/hardware-io.md#backendpy--the-c64backend-duck-type-hardware-profiles-and-the-shared-write-path.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import numpy as np

from .c64 import DEFAULT_DAC_SAMPLE_RATE, KERNAL, SCREEN, SID, VECTORS, VIC

if TYPE_CHECKING:
    from c64cast.app.config import Config

    from .hardware_palette import HardwarePalette
    from .kawari import Kawari
    from .menu_screen import MenuScreen
    from .spans import Span

log = logging.getLogger(__name__)


def printable_device_text(text: str) -> str:
    """Strip non-printable characters from device-supplied text before it
    reaches a log record or an exception message. A status line, NAK reason,
    IDENTIFY reply or HTTP error body is free text from a LAN/USB peer;
    keeping only printable characters stops a hostile or malfunctioning
    device from forging ANSI escapes or embedded newlines into
    ``--log-file`` output or a rendered error message."""
    return "".join(c for c in text if c.isprintable())


PRG_LOAD_LIMIT = 0x10000
# The largest cartridge ROM region in the Ultimate firmware is the U64's 4 MiB
# (__cart_rom_limit - __cart_rom_start in its linker.x); the margin covers the
# CRT header and one CHIP header per 8 KiB bank.
CRT_MAX_BYTES = (4 << 20) + (64 << 10)


def read_program_file(path: str) -> tuple[str, bytes]:
    """Read a `.prg` or `.crt` for `launch_program`, returning its lowercased
    extension and its bytes. Raises ValueError for any other extension, a CRT
    larger than `CRT_MAX_BYTES`, or a PRG without a load address or whose body
    runs past $FFFF, without reading more of the file than that limit."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".prg", ".crt"):
        raise ValueError(
            f"launch_program: unsupported extension {ext!r} for {path!r} (expected .prg or .crt)"
        )
    limit = PRG_LOAD_LIMIT + 2 if ext == ".prg" else CRT_MAX_BYTES
    with open(path, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"launch_program: {path!r} is larger than {limit} bytes")
    if ext == ".prg":
        if len(data) < 2:
            raise ValueError(f"launch_program: {path!r} has no load address")
        end = int.from_bytes(data[:2], "little") + len(data) - 2
        if end > PRG_LOAD_LIMIT:
            raise ValueError(f"launch_program: {path!r} loads past $FFFF (ends at ${end:X})")
    return ext, data


# Callback signature for write listeners (preview / recording / framebuffer
# shadowing).
WriteListener = Callable[[int, bytes], None]

# Slab size for write_region's chunked branch: the dirty range is diffed in
# slabs this big and only the dirty ones are pushed. Whether that is worth
# doing is a per-link cost question — see HardwareProfile.write_cost_s.
DELTA_CHUNK_BYTES = 256


@dataclass(frozen=True)
class NmiSampleStore:
    """Where an NMI sample player stores each sample, once every
    `period_cycles`-cycle NMI period (`period_s` seconds), and `free_cycles`:
    how many cycles of a period the C64 can spend halted on average, once the
    handler, the badlines and the main program have had theirs."""

    addr: int
    period_cycles: int
    period_s: float
    free_cycles: int


@dataclass(frozen=True)
class DacPacing:
    """How a ``$D418``-DAC scene plays over this link: `sample_rate`, the DAC
    rate for an unset [audio].sample_rate, and `bitmap_tempo`, the clock/wall
    speed a bitmap video drains at, for an unset [audio].dac_bitmap_tempo_*
    (1.0 outside a bitmap mode). `lowers_pitch` is whether the ticks the NMI
    player misses there are single ones, which slow the sound and lower it
    alike, rather than long gaps between runs at full speed, which leave the
    pitch alone. One answer, so all of them describe the same write path."""

    sample_rate: int
    bitmap_tempo: float
    lowers_pitch: bool = False


class BackendCapabilityError(RuntimeError):
    """Raised when code invokes a backend method the active hardware doesn't
    support (e.g. ``read_memory`` on a write-only TeensyROM+ test build).

    Callers that can degrade gracefully should check the matching
    ``backend.profile.supports_*`` flag *before* calling, and treat this
    exception as a hard programming error (a capability gate was missed)
    rather than something to catch at runtime."""

    def __init__(self, capability: str):
        self.capability = capability
        super().__init__(f"this hardware backend does not support {capability!r}")


class LinkError(Exception):
    """The link to the machine failed, so a command may never have reached it.

    A backend's raising write paths (``reu_write`` on the Ultimate) raise a
    subclass of this rather than a bare ``OSError``, so a caller can tell a
    link that is down from a defect. The render loop treats it as transient:
    it skips the frame and keeps the scene, and the next frame tries the link
    again. ``_emit`` never raises it; its failures go through the escalating
    log ladder instead."""


class BackendSetupError(ValueError):
    """`make_backend` cannot build a backend from this configuration: an unknown
    backend or transport, a required host or serial port missing, or a URL
    with no host. Callers report it as a connect failure; any other ValueError
    out of backend construction is a defect and propagates."""


@dataclass(frozen=True)
class LinkCost:
    """One link's measured write cost, the three terms of
    `HardwareProfile.write_cost_s`."""

    floor_s: float
    intercept_s: float
    per_byte_s: float


# HW-measured with scripts/diags/link_cost_model.py: flat at 5.22 ms from
# 8 B to ~2.1 KB, then 1.85 us/byte — write-count-bound. Floor and slope
# from 2026-08-12, re-confirmed on firmware 3.15a / FPGA 125; the intercept
# is the 3.15a median of five runs (2026-10-03). See hardware-io.md.
ULTIMATE_64_LINK_COST = LinkCost(floor_s=5.222e-3, intercept_s=1.328e-3, per_byte_s=1.8454e-6)

# Measured on an Ultimate II+ (firmware 3.15a), 2026-12-09: the mean of ten
# socket-DMA REUWRITEs per size, each burst ended by a flush. 1 B and 1 KB cost
# 6.8 and 6.2 ms, and 8, 16 and 32 KB cost 42.9, 85.9 and 170.9 ms, which a
# line through the origin fits. See hardware-io.md.
ULTIMATE_II_PLUS_LINK_COST = LinkCost(floor_s=6.5e-3, intercept_s=0.0, per_byte_s=5.37e-6)


@dataclass(frozen=True)
class LinkLimits:
    """What one link can be asked to carry; see the `HardwareProfile` fields
    of the same names."""

    max_write_rate_hz: float
    max_unanswered_segments: int | None
    supports_dac_in_bitmap_modes: bool


ULTIMATE_64_LINK_LIMITS = LinkLimits(
    max_write_rate_hz=200.0,
    max_unanswered_segments=None,
    supports_dac_in_bitmap_modes=True,
)

# Measured on an Ultimate II+ (firmware 3.15a), 2026-12-22, beside a playing
# video: a DMAWRITE takes about 8.3 ms, and the rate makes the audio drip send
# 256-byte writes. The firmware queues 16 TCP segments per connection and
# drops what arrives past that. See hardware-io.md.
ULTIMATE_II_PLUS_LINK_LIMITS = LinkLimits(
    max_write_rate_hz=110.0,
    max_unanswered_segments=12,
    supports_dac_in_bitmap_modes=False,
)


# sampler2.vhd's prescaler fraction: 1/2 at the Ultimate 64-II's 100 MHz, 3/4 at
# the first-generation Ultimate 64's 66.67 MHz and 4/5 at the Ultimate II+'s
# 62.5 MHz. Recordings of all three machines agree (audio.md).
ULTIMATE_64_SAMPLER_FETCH_TICKS = 0.5
ULTIMATE_64_MK1_SAMPLER_FETCH_TICKS = 0.75
ULTIMATE_II_PLUS_SAMPLER_FETCH_TICKS = 0.8


@dataclass(frozen=True)
class HardwareProfile:
    """What a hardware backend can do and the limits it operates under.

    Capability flags gate the optional methods on `C64Backend`; the numeric
    limits let the playlist/pacing layer self-tune per device. A scene or
    config validator reads these instead of hard-coding device assumptions.

    `default_fps` is the system video rate (60 NTSC / 50 PAL) resolved at
    construction; `max_fps` is an optional *per-variant* cap applied on top
    (None = no cap). This is where differing frame-rate ceilings between
    hardware variants live — the playlist clamps the system rate to it.
    """

    name: str  # human-facing, e.g. "Ultimate 64"
    family: str  # "ultimate" | "tr"

    supports_write: bool = True  # the mandatory write path
    supports_read: bool = True  # read_memory (device round-trip read)
    supports_reset: bool = True  # hard machine reset
    supports_probe: bool = True  # a cheap liveness probe
    supports_run_prg: bool = True  # launch a PRG (clear-loop, SID player)
    supports_run_crt: bool = True  # launch a CRT (cartridge)
    supports_reu: bool = True  # REU writes (use_reu_pump / use_reu_staged)
    supports_config: bool = False  # writable/readable device config API (Ultimate REST)
    supports_sid_config: bool = False  # the U64 multi-SID config surface (SID routing,
    #   socket detection, UltiSID model curves — see SID_CONFIG_CATEGORIES).
    #   Narrower than supports_config: the Ultimate II+ has the config API but
    #   none of these categories.
    supports_emusid_mixer: bool = False  # the U2+ emulated stereo SID surface
    #   (snoop routing + Vol/Pan EmuSid mixer — see EMUSID_MIXER_CATEGORY).
    #   Granted by refine_capabilities, so False on an unprobed run.
    supports_system_mode: bool = False  # the Ultimate 64's "System Mode" enum
    #   (PAL / NTSC / PAL-60 / NTSC-50 machine timing — see
    #   SYSTEM_MODE_CATEGORY). Granted by refine_capabilities, so False on an
    #   unprobed run.
    supports_sampler: bool = False  # "Ultimate Audio" FPGA PCM sampler ($DF20)
    supports_video_stream: bool = False  # the machine's own VIC-out UDP stream
    #   (socket-DMA 0xFF20/0xFF30 — see hw/vic_stream.py). Ultimate 64 only;
    #   revoked by refine_capabilities alongside supports_system_mode.
    supports_menu_screen: bool = False  # GET /v1/machine:menu_screen (firmware
    #   3.15+): reads the Ultimate menu's own screen while it is open. Granted
    #   by refine_capabilities' route probe, so False on an unprobed run.
    supports_rest_input: bool = False  # POST /v1/machine:input (firmware 3.15+,
    #   Ultimate 64 only): keyboard and joystick injection. Granted by the same
    #   probe, so False on an unprobed run.
    supports_rest_mouse: bool = False  # the `mouse` event kind of that route
    #   (3.16+, C64 Ultimate 1.2.1+): the reply to GET /v1/machine:input carries a
    #   `mouse` object. Granted by the same probe, so False on an unprobed run.
    supports_debug_register: bool = False  # the Ultimate 64's $D7FF, which the
    #   6510 can write and socket-DMA 0xFF76 reads back. Granted by
    #   refine_capabilities, so False on an unprobed run: an Ultimate II+
    #   never answers 0xFF76.
    reu_bus_clean: bool = False  # REU writes don't perturb the C64 bus/SID
    reu_host_rec: bool = True  # host DMA reaches the REU's registers ($DF00-$DF0A).
    #   False on the TeensyROM, whose REU emulation answers only the 6510's own
    #   bus cycles, so only C64-driven REU transfers work there.
    reu_size_bytes: int | None = None  # the REU's size as the device reports it:
    #   the TeensyROM's bring-up, or hw_provision.settle_reu on an Ultimate.
    #   None until one of them has run, and under --skip-probe on an Ultimate.
    reu_folds_host_writes: bool = False  # a host write wraps at the REU's size,
    #   as every C64-side transfer does. False on an Ultimate, whose firmware
    #   stores a REUWRITE at the full 24-bit address whatever "REU Size" says.
    reu_short_chunks: bool = False  # C64-driven REU copies lose NMI ticks at
    #   the usual chunk size on this link, so the bank-swap dispatchers copy in
    #   shorter ones (modes_irq.bank_swap_chunk_size).
    reu_register_writes_unreliable: bool = False  # a 6510 write to $DF0x can
    #   fail to hold on this link, so C64-side code that programs the REU reads
    #   each $DF02-$DF08 write back before the trigger.
    writes_are_acked: bool = False  # each write returns an ack (=> flush ~free)
    kernal_irq_intact: bool = True  # the kernal IRQ chain runs at bring-up

    write_transport: str = "socket_dma"  # "socket_dma" | "tr_serial" | "tr_tcp"

    system: str = "NTSC"  # resolved machine timing standard ("NTSC"/"PAL").
    #   Set by make_backend from [ultimate64].system and re-folded by
    #   hw_provision.resolve_system once the machine's timing has been read.
    #   Carried
    #   here so anything holding a backend (the SID player's CIA math) can
    #   reach the machine's clock without also holding the Config.
    default_fps: float = 60.0  # resolved system rate (NTSC/PAL)
    max_fps: float | None = None  # per-variant cap on top of default_fps
    max_write_rate_hz: float | None = None  # sustained write ceiling (pacing)
    # TCP segments the socket DMA client may send before it waits for the
    # server to answer for them. None = no limit but the socket buffer's.
    max_unanswered_segments: int | None = None
    # False where the $D418 DAC's ring writes break a bitmap or Kawari picture:
    # each halt can cost an interrupt the high byte of its return address
    # (hardware-io.md), and those pictures are copied in by interrupts.
    # Granted until refine_capabilities reads the device as an Ultimate II+,
    # so True on an unprobed run.
    supports_dac_in_bitmap_modes: bool = True

    # The reference-clock ticks the Ultimate Audio sampler spends fetching one
    # byte of a sample, on top of the rate divider (sampler.py). Taken for an
    # Ultimate 64-II's on an unprobed run: too low plays another machine slow,
    # where too high would run the voice past its stop position.
    sampler_fetch_ticks: float = ULTIMATE_64_SAMPLER_FETCH_TICKS

    # Link cost model — see `write_cost_s`. Measured per family with
    # scripts/diags/link_cost_model.py; the defaults are the Ultimate's, so an
    # unmeasured backend inherits the conservative (count-bound) shape.
    write_cost_floor_s: float = 5.2e-3  # per-write overhead payload can't touch
    write_cost_intercept_s: float = 1.3e-3
    write_cost_per_byte_s: float = 1.85e-6
    # 6510 cycles a host write halts the CPU for, per byte written, measured
    # with scripts/diags/halt_shape_probe.py. What the DAC loses of its NMIs
    # under a scene's writes, so an audio file can start at the drain they
    # predict. 0 = unmeasured: no prediction.
    halt_cycles_per_byte: float = 0.0

    def write_cost_s(self, nbytes: float) -> float:
        """Wall-clock seconds one write of ``nbytes`` costs the frame budget.

        Two regimes, because that is what the links measure as: a fixed
        per-write overhead that the payload cannot touch, and above the knee
        where that runs out, a marginal per-byte transfer cost.

        On the Ultimate the fixed term is ~5.2 ms and payload is *free* up to
        ~2.1 KB, so what a frame spends is writes; on the TeensyROM the fixed
        term is ~0.29 ms and cost is essentially all payload, so what a frame
        spends is bytes. That 18x difference in the fixed term is what makes
        the same delta strategy right on one backend and wrong on the other.
        """
        return max(
            self.write_cost_floor_s,
            self.write_cost_intercept_s + self.write_cost_per_byte_s * nbytes,
        )

    def free_payload_bytes(self) -> int:
        """The largest payload one write carries for the per-write floor alone:
        the knee of `write_cost_s`, ~2.1 KB on the Ultimate. A streaming writer
        coalesces up to this, since below it a second write costs a whole
        floor and the bytes cost nothing. A link with no marginal per-byte
        cost has no knee, so every payload is free: `sys.maxsize`."""
        if self.write_cost_per_byte_s <= 0:
            return sys.maxsize
        knee = (self.write_cost_floor_s - self.write_cost_intercept_s) / self.write_cost_per_byte_s
        # A per-byte cost small enough to divide into infinity is the same
        # flat link, and `int(inf)` would raise rather than say so. That holds
        # on both sides: a floor below the intercept divides into -inf. Both
        # clamps come before `int()`, and `knee` leads each comparison so a NaN
        # survives them and raises there instead of reading as a size.
        return int(min(max(knee, 0.0), sys.maxsize))

    def link_share(self, bytes_per_s: float, writes_per_s: float) -> float:
        """The fraction of each second of link time a stream costs that moves
        ``bytes_per_s`` in ``writes_per_s`` equal writes, priced by
        `write_cost_s`. Above 1.0 the link cannot carry it."""
        return writes_per_s * self.write_cost_s(bytes_per_s / writes_per_s)

    def with_link_cost(self, cost: LinkCost) -> HardwareProfile:
        return replace(
            self,
            write_cost_floor_s=cost.floor_s,
            write_cost_intercept_s=cost.intercept_s,
            write_cost_per_byte_s=cost.per_byte_s,
        )

    def with_link_limits(self, limits: LinkLimits) -> HardwareProfile:
        return replace(
            self,
            max_write_rate_hz=limits.max_write_rate_hz,
            max_unanswered_segments=limits.max_unanswered_segments,
            supports_dac_in_bitmap_modes=limits.supports_dac_in_bitmap_modes,
        )

    def reu_bytes_needed(self, start: int, end: int) -> int:
        """The smallest REU from which the C64 reads back what the host writes
        to REU offsets `start` up to `end`."""
        return end - start if self.reu_folds_host_writes else end

    def reu_holds(self, start: int, end: int) -> bool:
        """Whether there is an REU, and one of at least `reu_bytes_needed`
        where its size is known."""
        if not self.supports_reu:
            return False
        size = self.reu_size_bytes
        return size is None or size >= self.reu_bytes_needed(start, end)

    def staged_bitmap_drain(self, mode: str) -> float | None:
        """The fraction of real time the `$D418` DAC's clock advances at while
        an audio file plays over the REU-staged bitmap `mode` ("hires" or
        "mhires") on this machine, or None where that is unmeasured. The staged
        frames never cross the link, so `halt_cycles_per_byte` cannot predict it.

        A bitmap video starts from the same figure (`C64Backend.dac_pacing`)."""
        if not self.supports_system_mode:
            return None
        return ULTIMATE_64_STAGED_BITMAP_DRAIN.get((self.system, mode))

    # The SID model in the C64 being driven, from [hardware].host_sid_model.
    # None = unknown / opted out. `assumed` marks the NTSC=6581 / PAL=8580
    # convention rather than a user declaration, so consumers can say so.
    host_sid_model: str | None = None
    host_sid_model_assumed: bool = False
    # The machine's internal SID chips as ((address, model), ...), from
    # [hardware].host_sid_chips — a dual-SID mod (ARM2SID, SIDFX, DualSID)
    # carries a second chip host_sid_model alone can't describe. Pairs rather
    # than a dict so the profile stays hashable. Empty = undeclared, which
    # leaves host_sid_model in charge.
    host_sid_chips: tuple[tuple[int, str], ...] = ()
    host_sid_tune_match: str = "off"  # [hardware].host_sid_tune_match


# The three REST config categories that make up the U64 multi-SID surface —
# address routing, socket enables/detection, UltiSID model curves. A device
# qualifies for `supports_sid_config` only when GET /v1/configs exposes ALL of
# them; the Ultimate II+ exposes none. tests/test_backend.py pins these to the
# canonical constants in c64cast/sid/asid_sidmap.py, which can't be imported
# from here (hw must not depend on sid).
SID_CONFIG_CATEGORIES = (
    "SID Addressing",
    "SID Sockets Configuration",
    "UltiSID Configuration",
)

# The one category carrying the U2+ emulated-stereo-SID surface (snoop
# topology + Vol/Pan EmuSid mixer). Registered only by the U2/U2+/U2+L
# firmware (audio_select.cc) — the U64 registers "Audio Mixer" instead.
# tests/test_backend.py pins this to the canonical constant in
# c64cast/sid/emusid_mixer.py (hw must not import sid).
EMUSID_MIXER_CATEGORY = "Audio Output Settings"

# The category carrying the Ultimate 64's "System Mode" (PAL / NTSC / PAL-60 /
# NTSC-50 machine timing). Registered by the U64 firmware only — the Ultimate
# II+ drives a real C64 whose timing is the C64's own. What the enum's labels
# actually select is documented in c64cast/hw/hw_provision.py
# (SYSTEM_MODE_TIMING); it is not what the names suggest.
SYSTEM_MODE_CATEGORY = "U64 Specific Settings"

# `/v1/info`'s ``product`` for the first-generation boards, which share one FPGA
# image (the firmware's product.cc).
ULTIMATE_64_MK1_PRODUCTS = frozenset({"Ultimate 64", "Ultimate 64 Elite"})

# The Ultimate family (Ultimate 64, Ultimate II+), protocol-equivalent for
# c64cast's purposes and sharing one profile. `default_fps` is a placeholder —
# make_backend() overrides it from the configured NTSC/PAL video system.
ULTIMATE_PROFILE = HardwareProfile(
    name="Ultimate",
    family="ultimate",
    supports_write=True,
    supports_read=True,
    supports_reset=True,
    supports_probe=True,
    supports_run_prg=True,
    supports_run_crt=True,
    supports_reu=True,
    supports_config=True,  # REST config API (/v1/configs) — live SID address map, REU, sampler
    supports_sid_config=True,  # optimistic: refine_capabilities revokes it at
    #   connect on a device without the categories (U2+), so an unprobed run
    #   (--skip-probe, probe failure) keeps the pre-flag behavior.
    supports_sampler=True,  # "Ultimate Audio" FPGA PCM sampler (gated by probe)
    supports_video_stream=True,  # optimistic like supports_sid_config above
    reu_bus_clean=True,  # U64 REUWRITE is an ARM-side memcpy; no bus halt
    writes_are_acked=False,  # socket DMAWRITE is fire-and-forget
    kernal_irq_intact=True,
    write_transport="socket_dma",
    max_fps=None,  # no extra cap beyond the system rate
    max_write_rate_hz=ULTIMATE_64_LINK_LIMITS.max_write_rate_hz,  # see caveats
    # Optimistic like supports_sid_config: refine_capabilities sets
    # ULTIMATE_II_PLUS_LINK_COST on a device it reads as an Ultimate II+.
    write_cost_floor_s=ULTIMATE_64_LINK_COST.floor_s,
    write_cost_intercept_s=ULTIMATE_64_LINK_COST.intercept_s,
    write_cost_per_byte_s=ULTIMATE_64_LINK_COST.per_byte_s,
    # Not optimistic like supports_sid_config: refine_capabilities grants
    # ULTIMATE_64_HALT_CYCLES_PER_BYTE only on a device it reads as an
    # Ultimate 64. An unmeasured II+ given that figure on an unprobed run
    # would start its tracks at a drain nobody measured.
    halt_cycles_per_byte=0.0,
)

# Measured on an Ultimate 64 with scripts/diags/halt_shape_probe.py
# (2026-08-05, see audio.md).
ULTIMATE_64_HALT_CYCLES_PER_BYTE = 1.270

# Keyed by the resolved video standard and the display mode. Measured on an
# Ultimate 64 off the drain follower's window (see audio.md); a pair not
# listed has not been measured.
ULTIMATE_64_STAGED_BITMAP_DRAIN: dict[tuple[str, str], float] = {
    ("NTSC", "hires"): 0.962,
    ("NTSC", "mhires"): 0.952,
    ("PAL", "hires"): 0.947,
    ("PAL", "mhires"): 0.944,
}

# TeensyROM+ over the token protocol (USB serial or raw TCP). `supports_read`
# is declared True at the protocol level here; TeensyROMBackend.__init__ probes
# for ReadC64Mem at connect and downgrades it on firmware that lacks it.
# `default_fps` and `write_transport` are set by make_backend.
TEENSYROM_PROFILE = HardwareProfile(
    name="TeensyROM+",
    family="tr",
    supports_write=True,
    supports_read=True,  # ReadC64Mem 0x64FD (fw v0.7.2.5+); probed at connect
    supports_reset=True,  # ResetC64Token 0x64EE
    supports_probe=True,  # Ping 0x6455 / FWCheck 0x64E0
    reu_short_chunks=True,
    # Measured on 0.9.0.1, which has the TeensyROM's USB interrupt-masking fix:
    # ~33 failed read-backs per five minutes of mhires video, some keeping an
    # older value. The firmware-side cause is not known.
    reu_register_writes_unreliable=True,
    supports_run_prg=True,  # PostFile + LaunchFile
    supports_run_crt=True,  # RemoteLaunch handles CRT launch
    supports_reu=False,  # granted once WriteREU answers with REU emulation running
    supports_config=False,  # no device config API (Ultimate-only REST surface)
    supports_sid_config=False,  # no config API at all, so no SID config surface
    supports_sampler=False,  # no FPGA PCM sampler (Ultimate-only feature)
    reu_bus_clean=False,
    reu_host_rec=False,
    reu_folds_host_writes=True,
    writes_are_acked=True,  # every write returns Ack/Fail -> flush ~free
    kernal_irq_intact=True,
    write_transport="tr_serial",
    max_fps=None,
    # A measured floor, not a wall (HW-measured 2026-08-05,
    # scripts/diags/audio_fm_probe.py: 188 writes/s of 64 B with zero missed
    # slots, and 557/s with zero underruns on a later run). Not raised —
    # spending that headroom measures worse; see docs/architecture/audio.md.
    max_write_rate_hz=200.0,
    # HW-measured 2026-08-12, scripts/diags/link_cost_model.py: linear in
    # payload from 64 B up, fixed term only ~0.29 ms — byte-bound, the opposite
    # regime to the Ultimate.
    write_cost_floor_s=0.287e-3,
    write_cost_intercept_s=0.210e-3,
    write_cost_per_byte_s=1.4429e-6,
    halt_cycles_per_byte=1.055,  # HW-measured 2026-08-05, see audio.md
)

# The `[hardware].backend` tokens the CLI/config layer offers (`--describe`,
# schema `choices`). NOT a dispatch table — the actual dispatch is the
# `if`/`elif` chain in `make_backend` below. `test_backend_choices_match_registry`
# pins this tuple against the CLI's own choices, so a token added here without a
# matching `make_backend` branch fails a test rather than surfacing at runtime.
BACKENDS: tuple[str, ...] = ("ultimate", "teensyrom")

# Each backend token's capability profile before make_backend folds in the
# per-run fields, so a config check can ask what a backend supports without
# connecting to it.
BASE_PROFILES: dict[str, HardwareProfile] = {
    "ultimate": ULTIMATE_PROFILE,
    "teensyrom": TEENSYROM_PROFILE,
}


class C64Backend(ABC):
    """Abstract base every hardware backend implements.

    The mandatory write surface is abstract — a backend can't exist without
    it. The capability-gated methods are concrete here and raise
    `BackendCapabilityError` by default, so a backend that lacks a capability
    simply doesn't override them (and sets the matching `profile.supports_*`
    flag False).
    """

    #: Set by every concrete backend in __init__.
    profile: HardwareProfile
    #: Set by `hardware_palette.provision_hardware_palette` for a run that
    #: pushes palettes; the scenes that push read it from here.
    hardware_palette: HardwarePalette | None = None
    #: Set by `hw_provision.detect_kawari` when the C64's VIC is a Kawari.
    kawari: Kawari | None = None

    @abstractmethod
    def write_memory(self, address: str, data_hex: str) -> None: ...

    @abstractmethod
    def write_memory_file(self, address: str, data_bytes: bytes) -> None: ...

    @abstractmethod
    def write_regs(self, base_addr: str, *values: int) -> None: ...

    @abstractmethod
    def write_region(self, address: int, data: bytes, region_id: int | None = None) -> int: ...

    def write_spans(self, spans: Sequence[Span]) -> None:
        """Write scattered (address, bytes) spans in order, in as few
        commands as the link allows. Losses count as any write's do."""
        for address, data in spans:
            self.write_memory_file(f"{address:04X}", data)

    @property
    def span_window_bytes(self) -> int:
        """The window `spans.changed_spans` should cover changes with, for
        what `write_spans` costs on this link now. Default: one command a
        span, where a short write costs about as much as one of this size."""
        return 1024

    def prioritize_writes_from_this_thread(self) -> None:
        """Send the calling thread's writes ahead of other threads' where the
        link is too slow to carry both as they come. A no-op elsewhere."""
        return None

    @abstractmethod
    def flush(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def invalidate_cache(self) -> None: ...

    @abstractmethod
    def invalidate_region(self, region_id: int) -> None: ...

    @abstractmethod
    def add_write_listener(self, callback: WriteListener) -> None: ...

    @abstractmethod
    def remove_write_listener(self, callback: WriteListener) -> None: ...

    @abstractmethod
    def add_reu_write_listener(self, callback: WriteListener) -> None: ...

    @abstractmethod
    def remove_reu_write_listener(self, callback: WriteListener) -> None: ...

    @property
    @abstractmethod
    def stats(self) -> dict[str, int]: ...

    @abstractmethod
    def format_write_latency(self) -> str | None:
        """One-line summary of recent write-transport latency for the log
        (DMA socket on the Ultimate, serial/TCP on the TR), or None when no
        samples have been recorded yet."""
        ...

    @property
    def delivery_epoch(self) -> int:
        """A number that changes whenever a write this backend accepted may
        not have reached the machine. A caller that skips sending what it
        believes is already there (a paused frame, a row painted only when
        its text changes) compares it and sends again when it moves.
        Default 0: a backend that cannot tell never asks for a resend."""
        return 0

    def write_loss_mark(self) -> int:
        """A number, private to the calling thread, that moves whenever a
        write *this thread* issued may not have reached the machine.
        `delivery_epoch` moves for every thread's losses, so a caller that
        must answer for its own writes (a setup that decides whether to run
        again, a flush before an irreversible runner) takes a mark before
        them and asks `writes_lost_since` after. Default 0: a backend that
        cannot tell reports no loss."""
        return 0

    def writes_lost_since(self, mark: int) -> bool:
        """Whether the calling thread's writes since it took `mark` from
        `write_loss_mark` may not have reached the machine. The mark must
        have been taken on the thread asking."""
        return self.write_loss_mark() != mark

    @property
    def link_generation(self) -> int:
        """A number that changes whenever the write link was opened again
        (a redial), including one that lost nothing. A machine that
        restarted while its link sat idle is reached again only through a
        new connection, and `delivery_epoch` does not move for that. Default
        0: a backend that never redials."""
        return 0

    def link_answers(self) -> bool:
        """Whether the machine answers a round trip over the write link now.
        The playlist asks before setting a scene up again after an outage
        cost its setup some writes, rather than re-running a whole setup
        (a video's decode and audio encode) to find out. Default True: a
        backend with no cheap round trip lets the setup itself try."""
        return True

    def dac_pacing(self, *, bitmap: bool, multicolor: bool, staged: bool = False) -> DacPacing:
        """The DAC pacing for a scene in a bitmap mode (MultiHires when
        `multicolor`, its frames staged through the REU when `staged`) or not."""
        if not bitmap:
            return DacPacing(DEFAULT_DAC_SAMPLE_RATE, 1.0)
        if staged:
            drain = self.profile.staged_bitmap_drain("mhires" if multicolor else "hires")
            if drain is not None:
                return DacPacing(DEFAULT_DAC_SAMPLE_RATE, drain, lowers_pitch=True)
        # Measured on an Ultimate 64-II NTSC; a TeensyROM writing with
        # WriteC64Mem lands within 1% of the same figures.
        return DacPacing(DEFAULT_DAC_SAMPLE_RATE, 0.88 if multicolor else 0.89)

    def note_nmi_consumer(self, active: bool, store: NmiSampleStore | None = None) -> None:
        """A sample player driven by the CIA2 NMI has started (or stopped)
        consuming on the C64. Every DMA halt longer than one NMI period costs
        it ticks, so a backend that can shape its writes to spare it does so
        only while it runs; the rest ignore this. `store` says where and when
        the player stores each sample, for a backend that can place its halts
        right after it."""
        return None

    def note_nmi_period(self, store: NmiSampleStore) -> None:
        """The noted NMI sample player's timer was retuned, so it now stores as
        `store` says."""
        return None

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        raise BackendCapabilityError("read_memory")

    def reset(self) -> None:
        raise BackendCapabilityError("reset")

    def probe(self, timeout: float = 2.0) -> str | None:
        # A backend with no liveness probe reports "unknown" rather than
        # erroring; its write transport's connect already proved reachability.
        return None

    def run_basic_clear_loop(self, timeout: float = 5.0) -> None:
        raise BackendCapabilityError("run_prg")

    def pause_idle(self) -> None:
        """Put the machine into its *paused* idle state and return.

        The Playlist calls this when it pauses a scene that cannot be held in
        place, after tearing it down: the machine is left showing a static
        "paused" screen while the keyboard poller waits for the press that
        resumes. The contract that matters is that the **kernal keyboard scan stays alive** so $028D keeps updating — otherwise
        the C= press that resumes can never be detected and the stream is
        stranded paused.

        Default: a hard `reset()`, which on the Ultimate lands in BASIC (READY
        banner, kernal editor IRQ scanning the keyboard — $028D live). A backend
        whose `reset()` lands somewhere that does NOT scan the keyboard (e.g.
        the TeensyROM menu) must override this to reach a $028D-live idle."""
        self.reset()

    def launch_program(self, path: str, timeout: float = 10.0) -> None:
        raise BackendCapabilityError("run_prg/run_crt")

    def run_sid_player(
        self,
        sid_bytes: bytes,
        song: int = 0,
        timeout: float = 5.0,
        *,
        avoid: bytes | bytearray | None = None,
        play_bank: int | None = None,
        defer_audio: bool = False,
        play_rate: str | float | None = None,
    ) -> None:
        """Load + start a SID tune on the real 6510. `defer_audio=True` loads the
        player but leaves it silent until `begin_sid_audio()` — used by
        WaveformScene so the oscilloscope is on screen before the first note (on
        backends that can defer; others start immediately and ignore the flag).
        `play_rate` is `[ultimate64].sid_play_rate` — what a vsync-timed tune's
        PLAY should be called at; None/"off" leaves the kernal jiffy rate."""
        raise BackendCapabilityError("run_sid_player")

    def set_sid_play_enabled(self, enabled: bool) -> None:
        """Have the running SID player call the tune's PLAY, or skip the call
        while the rest of its IRQ (the KERNAL's keyboard scan) runs on. The
        chips keep sounding what PLAY last wrote."""
        raise BackendCapabilityError("set_sid_play_enabled")

    def restore_kernal_play_rate(self) -> None:
        """Give CIA #1 Timer A back to the KERNAL at teardown, after
        `run_sid_player(play_rate=...)` or the tune itself reprogrammed it.
        No-op on backends without a SID player."""
        return

    def sid_vsync_play_rate_hz(self) -> float:
        """The rate a vsync-timed tune's PLAY is actually being called at, which
        is the KERNAL's jiffy rate (~60 Hz on BOTH standards) unless
        `run_sid_player(play_rate=...)` retuned it."""
        from .c64 import actual_rate_for_latch, kernal_cia1_latch

        return actual_rate_for_latch(kernal_cia1_latch(self.profile.system), self.profile.system)

    def begin_sid_audio(self) -> None:
        """Release a SID start deferred by `run_sid_player(defer_audio=True)`.
        No-op on backends that always start audio synchronously (the Ultimate's
        `run_prg` resets VIC, so the scope must be re-asserted *after* the player
        — there's no silent-and-loaded window to release)."""
        return

    def sid_audio_start_time(self) -> float | None:
        """Wall-clock (`time.time()`) instant the current tune began, counted at
        the rate its PLAY settled at, or None if no SID is playing. For a tune
        retuned after its launch that is slightly before the first note, by the
        extra PLAY calls made at the KERNAL's rate. WaveformScene
        anchors its host-emu scope clock to this so the trace stays locked to the
        audio across the bitmap-setup gap (which differs per backend)."""
        return None

    def cue_song_reinit(self, song: int, *, play_bank: int | None = None) -> None:
        raise BackendCapabilityError("cue_song_reinit")

    def dump_char_rom(self, timeout: float = 10.0) -> bytes:
        """Read the C64's character ROM off the machine and return the raw 4 KB.

        Needs both `supports_read` and `supports_run_prg`: the ROM is invisible
        to a host read (`$D000` is I/O until the *C64* clears CHAREN), so this
        runs a copy stub on the 6510 and reads its landing zone back. See
        :mod:`c64cast.hw.char_rom` for what the bytes are for and
        `api.build_char_rom_dump_stub` for the stub."""
        raise BackendCapabilityError("dump_char_rom")

    def reu_write(self, reu_offset: int, data: bytes) -> None:
        """Bus-clean write into REU SRAM. Gated by `supports_reu`. Unlike the
        `write_memory*` family it raises when the link fails, as a `LinkError`,
        because its callers retry, confirm or skip on that failure."""
        raise BackendCapabilityError("reu_write")

    def read_debug_register(self) -> int:
        """One read of the machine's debug register, behind every write sent
        before it. Gated by `supports_debug_register`. Raises a `LinkError`
        when the link fails."""
        raise BackendCapabilityError("read_debug_register")

    def open_video_stream(self) -> Any:
        """A stopped :class:`~c64cast.hw.vic_stream.VicStreamReceiver` for this
        machine's own VIC output — the caller starts and stops it.

        Gated by `supports_video_stream` (Ultimate 64 only). Returned rather
        than started so the caller owns the lifetime: the stream is megabytes a
        second and must not outlive whoever is watching it."""
        raise BackendCapabilityError("open_video_stream")

    def stop_video_stream(self) -> None:  # noqa: B027 — not abstract; the no-op is the default
        """Tell the machine to stop sending its VIC output, whether or not this
        process believes a receiver is up.

        A no-op by default rather than a `BackendCapabilityError`, unlike every
        other capability method here: the one caller is a teardown step, and a
        raise there would log an error on every run of a backend that has no
        VIC of its own to stop.

        Idempotent and unconditional on purpose. Whether a receiver is still
        registered is this process's bookkeeping, and #419 was exactly the case
        where that bookkeeping said "nobody is watching" while the machine went
        on sending ~2.6 MB/s at a socket that had closed, until the firmware's
        own 20-second watchdog expired. One control frame on teardown costs a
        round trip and answers the question outright."""

    def put_config_item(
        self, category: str, item: str, value: str, *, timeout: float = 3.0
    ) -> None:
        """Set one device config item over the firmware config API (Ultimate
        REST: ``PUT /v1/configs/<category>/<item>?value=<value>``). Default
        raises — only the Ultimate exposes a writable config surface. The only
        consumer is the REU auto-provisioner, which gates on
        ``profile.supports_reu`` (Ultimate-only) before invoking, so a backend
        without an REU never reaches this."""
        raise BackendCapabilityError("put_config_item")

    def get_config_category(self, category: str, *, timeout: float = 3.0) -> dict[str, str]:
        """Read one device config category as ``{item_name: current_value}``
        (Ultimate REST: ``GET /v1/configs/<category>``). Default raises — only
        the Ultimate exposes a readable config surface. Callers gate on
        ``profile.supports_config`` first — or on ``profile.supports_sid_config``
        when the category is part of the U64 multi-SID surface (AsidScene reads
        the SID socket detection + snapshots the SID address map to restore on
        teardown)."""
        raise BackendCapabilityError("get_config_category")

    def get_device_info(self, *, timeout: float = 3.0) -> dict[str, str]:
        """Read device identity (Ultimate REST: ``GET /v1/info`` —
        ``product``/``hostname``/``unique_id``/firmware+fpga versions).
        Default raises — only the Ultimate exposes this endpoint. Used by
        :mod:`c64cast.audio.dac_calibration_store` to key a per-unit calibration file by
        the device's stable ``unique_id`` instead of its (DHCP-mutable) host
        address."""
        raise BackendCapabilityError("get_device_info")

    def describe_device(self, *, detailed: bool = False) -> str:
        """A human-readable identity for the connected unit — model, per-unit
        serial, firmware — for the connect-time log, or ``""`` when the backend
        can't tell. Best-effort: never raises. ``detailed`` asks for the extra
        detail a bug report wants and a normal connect line does not (the
        Ultimate's firmware build hash); a backend with none ignores it.

        Logged instead of relying on the connection target alone, because an IP
        or serial-port path names an *endpoint*, not a unit: two devices can
        trade addresses between runs, and a bug report carrying only the address
        can't say which machine produced it (nor even, for the Ultimate family,
        whether it was a U64 or a U2+)."""
        return ""

    def read_menu_screen(self) -> MenuScreen | None:
        """What the Ultimate menu is drawing, or None while it is closed.
        Default raises; callers gate on ``profile.supports_menu_screen``."""
        raise BackendCapabilityError("read_menu_screen")

    def send_input(self, events: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
        """Inject keyboard and joystick events (see `machine_input`) and return
        what the machine reports held afterwards, or None when that failed.
        Default raises; callers gate on ``profile.supports_rest_input``."""
        raise BackendCapabilityError("send_input")

    def refine_capabilities(self) -> None:
        """Downgrade optimistic profile capability flags against the connected
        device — the same probe-and-downgrade `TeensyROMBackend` applies to
        `supports_read` at connect, hooked here for backends whose probe can't
        run in ``__init__`` (the Ultimate's REST side isn't proven reachable
        until the CLI's startup probe succeeds). Callers invoke it only on
        that already-proven path, never under ``--skip-probe``. Best-effort:
        an override that can't read the device keeps the optimistic flags and
        never raises. Default no-op."""
        return

    # Pure writes presuming the standard C64 memory map + kernal IRQ chain.
    # BufferedWriteBackend (which every real backend extends) implements them,
    # so any write-capable backend gets them for free.
    def silence_sid(self) -> None:
        raise BackendCapabilityError("silence_sid")

    def blank_display(self) -> None:
        raise BackendCapabilityError("blank_display")

    def restore_kernal_irq_vector(self) -> None:
        raise BackendCapabilityError("restore_kernal_irq_vector")

    def disable_case_switch(self) -> None:
        raise BackendCapabilityError("disable_case_switch")


class BufferedWriteBackend(C64Backend):
    """Concrete base implementing the host-side write path shared by every
    backend: register coalescing (`write_regs`), the per-region delta cache
    (`write_region`), write listeners, and stats. Subclasses implement the
    single transport primitive `_emit(addr, payload)` — the actual bytes-on-
    the-wire — plus the capability surface and `flush`/`close`.

    This is lifted verbatim from the original Ultimate64API so both the
    Ultimate (fire-and-forget socket DMA) and TeensyROM (acked serial/TCP)
    backends share one correct implementation of the cache/diff semantics.
    """

    def __init__(self) -> None:
        # Per region: (raw_bytes, uint8_view). The view is cached alongside the
        # bytes so write_region's diff doesn't re-wrap a fresh np.frombuffer on
        # every call; bytes are immutable, so it stays valid.
        self._cache: dict[int, tuple[bytes, np.ndarray]] = {}
        # The delivery epoch `_cache` was filled under; see delivery_epoch.
        self._cache_epoch = 0
        self._stats: dict[str, int] = {
            "writes": 0,
            "skipped": 0,
            "errors": 0,
            "bytes": 0,
        }
        self._listeners: list[WriteListener] = []
        self._reu_listeners: list[WriteListener] = []
        self._consecutive_errors = 0
        self._failure_lock = threading.Lock()
        # Failed `_emit`s per issuing thread; weak, so a finished thread's
        # entry goes with it.
        self._thread_errors: weakref.WeakKeyDictionary[threading.Thread, int] = (
            weakref.WeakKeyDictionary()
        )
        self._consecutive_listener_errors = 0

    # Labels for the shared _emit failure-log ladder. Subclasses override so
    # their log lines name the right transport (e.g. "U64 dma write" / "U64").
    _EMIT_WRITE_LABEL = "write"
    _EMIT_DEVICE_LABEL = "device"

    @abstractmethod
    def _emit(self, addr: int, payload: bytes) -> None:
        """Push `payload` to C64 address `addr` over the backend's transport.
        Implementations own success stat counting (`_stats['writes']`) and
        must not raise on transient transport failures — wrap the transport
        call in try/except and route the two outcomes through
        `_note_emit_success()` / `_note_emit_failure(addr, e)` so every
        backend shares one escalating failure ladder."""
        ...

    def _possible_loss_count(self) -> int:
        """How many times the transport has given up on a connection that
        held writes `_emit` had already returned from, so they may never
        have run. Monotonic. Default 0: a transport that acks every write
        fails the write itself, which `_note_emit_failure` counts."""
        return 0

    def _thread_possible_loss_count(self) -> int:
        """`_possible_loss_count` restricted to the transport's losses of
        writes the calling thread issued. Monotonic per thread. Default 0,
        like `_possible_loss_count`."""
        return 0

    @property
    def delivery_epoch(self) -> int:
        """A number that changes whenever a write this backend accepted may
        not have reached the machine: a failed `_emit` or a transport loss
        (`_possible_loss_count`). Anything that remembers what it sent in
        order to skip resending it compares this, and stops trusting that
        memory when it moves; `write_region`'s cache does."""
        return self._stats["errors"] + self._possible_loss_count()

    def write_loss_mark(self) -> int:
        with self._failure_lock:
            failed = self._thread_errors.get(threading.current_thread(), 0)
        return failed + self._thread_possible_loss_count()

    def _note_emit_success(self) -> None:
        """Clear the consecutive-failure counter after a successful write."""
        self._consecutive_errors = 0

    def _note_emit_failure(self, addr: int, e: Exception) -> None:
        """Record a transport write failure on the escalating log ladder
        shared by every backend's `_emit`. Counts the error, then logs at
        debug (first failure), warning (10th & 50th), and error (200th) so
        the user eventually sees a sustained outage even without -v. Never
        raises — a transient blip shouldn't crash the playlist; the next
        write retries the reconnect."""
        # The audio and render threads both emit. An unlocked += can write a
        # stale count back, and delivery_epoch returning to a value the cache
        # recorded would hide a failed write.
        with self._failure_lock:
            self._stats["errors"] += 1
            me = threading.current_thread()
            self._thread_errors[me] = self._thread_errors.get(me, 0) + 1
            self._consecutive_errors += 1
            streak = self._consecutive_errors
        if streak == 1:
            log.debug("%s $%04X failed: %s", self._EMIT_WRITE_LABEL, addr, e)
        elif streak in (10, 50):
            log.warning(
                "%s failures: %d consecutive (last: %s)",
                self._EMIT_WRITE_LABEL,
                streak,
                e,
            )
        elif streak == 200:
            log.error(
                "%s unreachable? %d consecutive write failures",
                self._EMIT_DEVICE_LABEL,
                streak,
            )

    def add_write_listener(self, callback: WriteListener) -> None:
        """Register a callback `(address: int, data: bytes) -> None` that
        fires for every memory write reaching the wire. Used by the local
        framebuffer (preview + recording). Callbacks run synchronously on
        the caller's thread, so keep them fast and non-blocking."""
        self._listeners.append(callback)

    def remove_write_listener(self, callback: WriteListener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(callback)

    def add_reu_write_listener(self, callback: WriteListener) -> None:
        """`add_write_listener` for `reu_write`: the callback gets the REU
        offset its caller named, and only once the link has taken the write."""
        self._reu_listeners.append(callback)

    def remove_reu_write_listener(self, callback: WriteListener) -> None:
        with contextlib.suppress(ValueError):
            self._reu_listeners.remove(callback)

    def _notify_reu(self, reu_offset: int, data: bytes) -> None:
        self._call_listeners(self._reu_listeners, reu_offset, data)

    def _notify(self, address: int, data: bytes) -> None:
        self._call_listeners(self._listeners, address, data)

    def _call_listeners(self, listeners: list[WriteListener], address: int, data: bytes) -> None:
        for cb in listeners:
            try:
                cb(address, data)
            except Exception:
                self._consecutive_listener_errors += 1
                # _note_emit_failure's ladder, for listeners: one that fails on
                # every write would otherwise traceback up to ~200 times a
                # second.
                if self._consecutive_listener_errors in (1, 10, 50, 200):
                    log.exception("write listener raised; continuing")
                continue
            self._consecutive_listener_errors = 0

    def write_memory(self, address: str, data_hex: str) -> None:
        """Short hex write."""
        addr = int(address, 16)
        payload = bytes.fromhex(data_hex)
        self._emit(addr, payload)
        self._stats["bytes"] += len(payload)
        if self._listeners:
            self._notify(addr, payload)

    def write_memory_file(self, address: str, data_bytes: bytes) -> None:
        """Binary blob upload."""
        addr = int(address, 16)
        payload = bytes(data_bytes)
        self._emit(addr, payload)
        self._stats["bytes"] += len(payload)
        if self._listeners:
            self._notify(addr, payload)

    def write_regs(self, base_addr: str, *values: int) -> None:
        """Coalesce N contiguous register writes into one transport command.

        Example: write_regs("d020", border, bg0, bg1, bg2) replaces four
        individual write_memory calls with one push.
        """
        self.write_memory(base_addr, "".join(f"{v & 0xFF:02X}" for v in values))

    def write_region(self, address: int, data: bytes, region_id: int | None = None) -> int:
        """Push data, but only the changed sub-range if we have a cached copy.

        Returns bytes actually uploaded (0 = unchanged, skipped).

        Caller's responsibility: `address + len(data)` must stay within the
        16-bit C64 address space (0x0000-0xFFFF). This isn't checked here —
        a violation reaches `dmawrite`'s `struct.pack("<H", addr)` as a bare
        `struct.error`, not an `OSError`, so it escapes both the transport's
        reconnect handling and `_emit`'s failure ladder.

        Strategy:
          * A `delivery_epoch` that moved since the cache was filled drops
            every region first: the bytes it remembers may never have landed.
            That includes a move during a previous call's own writes.
          * No prior cache OR length mismatch → full upload.
          * Otherwise the choice is between one write covering the whole dirty
            span and several writes covering only the dirty DELTA_CHUNK_BYTES
            slabs within it, decided by `profile.write_cost_s` — whichever the
            link actually charges less for.

        The span write is never worse than a full push (it is a subset of the
        same bytes and cost is monotonic in payload), so a full push is just
        the case where everything is dirty and needs no branch of its own.

        Chunking trades one big write for k small ones, which is only a win
        where bytes are what the link charges for — so it is a cost comparison
        and not a byte-count one. See
        docs/architecture/hardware-io.md#the-chunking-decision-is-per-link-because-the-two-links-are-opposites.
        """
        key = region_id if region_id is not None else address
        epoch = self.delivery_epoch
        if epoch != self._cache_epoch:
            self._cache.clear()
            self._cache_epoch = epoch
        # bytes(b"...") returns the same object in CPython but bytes(bytearray)
        # copies, so the isinstance guard skips a copy that would be wasted.
        new = data if isinstance(data, bytes) else bytes(data)
        cached = self._cache.get(key)

        if cached is None or len(cached[0]) != len(new):
            self.write_memory_file(f"{address:04X}", new)
            arr_new = np.frombuffer(new, dtype=np.uint8)
            self._cache[key] = (new, arr_new)
            return len(new)

        prev_arr = cached[1]
        arr_new = np.frombuffer(new, dtype=np.uint8)
        diff = arr_new != prev_arr
        if not diff.any():
            self._stats["skipped"] += 1
            return 0

        # argmax on a bool array is the index of the first True; on the
        # reversed view it is the distance from the end.
        first = int(np.argmax(diff))
        last = len(diff) - int(np.argmax(diff[::-1]))
        span = last - first

        n = len(new)
        cost = self.profile.write_cost_s
        span_cost = cost(span)

        # Chunking can only pay with more than one slab to skip between the
        # dirty ends; below that the span write already is the chunked write.
        if span > DELTA_CHUNK_BYTES * 2:
            n_chunks = (n + DELTA_CHUNK_BYTES - 1) // DELTA_CHUNK_BYTES
            chunk_dirty = np.zeros(n_chunks, dtype=bool)
            idx = np.flatnonzero(diff)
            chunk_dirty[idx // DELTA_CHUNK_BYTES] = True
            dirty_ids = np.flatnonzero(chunk_dirty)
            bounds = [
                (int(ci) * DELTA_CHUNK_BYTES, min((int(ci) + 1) * DELTA_CHUNK_BYTES, n))
                for ci in dirty_ids
            ]
            if sum(cost(end - start) for start, end in bounds) < span_cost:
                uploaded = 0
                for start, end in bounds:
                    self.write_memory_file(f"{address + start:04X}", new[start:end])
                    uploaded += end - start
                self._cache[key] = (new, arr_new)
                return uploaded

        self.write_memory_file(f"{address + first:04X}", new[first:last])
        self._cache[key] = (new, arr_new)
        return span

    def invalidate_cache(self) -> None:
        """Drop the dirty-region cache. Call after anything that changes VIC
        memory layout (mode switches, bank changes, machine reset)."""
        self._cache.clear()

    def invalidate_region(self, region_id: int) -> None:
        """Drop one region's cache entry so its next `write_region` re-pushes
        in full. A post-render overlay (e.g. the on-C64 menu) that paints over
        a scene which rewrites the same addresses every frame needs this: the
        scene clobbers the overlay's cells, but the overlay's own per-region
        cache would otherwise see its content unchanged and skip the repaint —
        leaving the panel painted once and then overwritten."""
        self._cache.pop(region_id, None)

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def silence_sid(self) -> None:
        """Mute SID output without resetting the machine. Writes 0 to $D418
        (master volume) and 0 to each voice's gate so envelopes release."""
        self.write_memory(f"{SID.MODE_VOL:04X}", "00")
        for v in range(SID.N_VOICES):
            self.write_memory(f"{SID.voice_base(v) + SID.OFF_CONTROL:04X}", "00")

    def blank_display(self) -> None:
        """Turn the VIC display off (clear $D011 DEN, bit 4) so the screen
        shows a solid border color instead of whatever's in screen / bitmap
        RAM. Used right before a machine reset: during the reset-latency
        window the VIC keeps the outgoing scene's mode + VIC bank, so a hires
        / bitmap scene flashes its leftover RAM as a glitchy image until the
        kernal reinitializes VIC. Blanking first replaces that flash with a
        clean solid color. Written value is text mode with DEN cleared — the
        non-DEN bits are irrelevant while the screen is blanked."""
        blanked = 0x1B & ~VIC.D011_DISPLAY_ENABLE  # $0B: standard CR1, DEN off
        self.write_memory(f"{VIC.D011_CONTROL_1:04X}", f"{blanked:02X}")

    def _blacken_border_and_background(self) -> None:
        self.write_regs(f"{VIC.D020_BORDER:04X}", 0, 0)

    def disable_case_switch(self) -> None:
        """Suppress the kernal's C= + SHIFT character-set toggle.

        $0291 bit 7 = 1 tells the kernal's keyboard scan to ignore the
        C= + SHIFT chord that would otherwise flip between the uppercase/
        graphics and lowercase/uppercase charsets. C= changes the display
        mode and SHIFT the style, so the two often overlap — without this,
        the displayed scene's text suddenly switches case mid-stream."""
        self.write_memory(f"{SCREEN.CASE_SWITCH:04X}", "80")

    def restore_kernal_irq_vector(self) -> None:
        """Point $0314/$0315 back at the kernal default ($EA31). Call this
        after teardown of anything that hooks the IRQ (SID players)."""
        self.write_regs(
            f"{VECTORS.IRQ:04X}", KERNAL.IRQ_HANDLER & 0xFF, (KERNAL.IRQ_HANDLER >> 8) & 0xFF
        )


def resolve_host_sid_model(configured: str, system: str) -> tuple[str | None, bool]:
    """The SID model to assume in the host C64: ``[hardware].host_sid_model``,
    or the NTSC→6581 / PAL→8580 convention under ``"auto"``. Returns
    ``(model, assumed)`` — model None when opted out (``"unknown"``); assumed
    True when the convention picked it (a weak heuristic, so consumers must
    report it as an assumption, not a fact)."""
    if configured == "unknown":
        return None, False
    if configured != "auto":
        return configured, False
    return ("6581" if system.upper() == "NTSC" else "8580"), True


def resolve_host_sid_chips(configured: Mapping[str, str]) -> tuple[tuple[int, str], ...]:
    """``[hardware].host_sid_chips`` as ``((address, model), ...)``, sorted by
    address. Keys are hex (``"d420"``, ``"$D420"``); a chip declared
    ``"unknown"`` keeps its address — the machine has a chip there, we just
    can't judge its model — so the verdict reports it rather than calling the
    address unmapped. Config validation has already range-checked these
    (:func:`c64cast.app.config._validate_host_sid_chips`)."""
    return tuple(
        sorted((int(str(address).lstrip("$"), 16), model) for address, model in configured.items())
    )


def make_backend(cfg: Config) -> C64Backend:
    """Construct the hardware backend selected by ``[hardware].backend``.

    Defaults to the Ultimate backend, so a config with no ``[hardware]``
    section behaves exactly as before. Connection failures (e.g. the DMA
    service being disabled) propagate from the concrete backend's
    constructor — the caller surfaces a user-actionable message.

    Raises `BackendSetupError` for a configuration it cannot build a backend
    from, and the Ultimate backend raises `InvalidPasswordError` for a network
    password it cannot send.
    """
    backend = cfg.hardware.backend
    # `system = "auto"` can't be settled yet (it needs a live read of the
    # machine, and there is no API until this function returns) — assume NTSC
    # and let hw_provision.resolve_system re-fold these fields once the answer
    # is in.
    # Normalize once: load canonicalizes the spelling, but a Config built in
    # code skips load, and there a bare `== "NTSC"` would fold "ntsc" onto
    # the PAL fps with no diagnostic.
    configured_system = cfg.ultimate64.system.upper()
    system = "NTSC" if configured_system == "AUTO" else configured_system
    fps = 60.0 if system == "NTSC" else 50.0
    host_model, host_model_assumed = resolve_host_sid_model(cfg.hardware.host_sid_model, system)
    host_chips = resolve_host_sid_chips(cfg.hardware.host_sid_chips)
    if host_chips:
        # An explicit chip list describes the machine outright, so the NTSC/PAL
        # convention has nothing left to guess at.
        host_model_assumed = False

    if backend == "ultimate":
        from .api import Ultimate64API

        profile = replace(
            BASE_PROFILES[backend],
            system=system,
            default_fps=fps,
            host_sid_model=host_model,
            host_sid_model_assumed=host_model_assumed,
            host_sid_chips=host_chips,
            host_sid_tune_match=cfg.hardware.host_sid_tune_match,
        )
        return Ultimate64API(
            cfg.ultimate64.url,
            dma_port=cfg.ultimate64.dma_port,
            dma_password=cfg.ultimate64.dma_password,
            profile=profile,
        )

    if backend == "teensyrom":
        from .teensyrom_api import TeensyROMBackend
        from .teensyrom_dma import (
            DEFAULT_BAUD,
            DEFAULT_TCP_PORT,
            SerialTransport,
            TcpTransport,
            TRTransport,
            autodetect_serial_port,
        )

        tr = cfg.teensyrom
        transport: TRTransport
        if tr.transport == "serial":
            port = tr.serial_port
            if not port:
                port = autodetect_serial_port()
                if port:
                    log.info("[teensyrom] auto-detected serial device %s", port)
                    # dac_calibration_store.resolve_calibration_key only looks
                    # up the board's USB serial number when serial_port is set;
                    # left empty, two TR+ boards on one host would collide on
                    # the generic "tr-serial-auto" calibration file.
                    tr.serial_port = port
            if not port:
                raise BackendSetupError(
                    "[teensyrom].serial_port is required when transport = "
                    '"serial" — auto-detection found no attached TeensyROM. '
                    "Set it explicitly (e.g. /dev/cu.usbmodem* or COM3) over a "
                    "plain USB data cable — not an FTDI null-modem cable."
                )
            transport = SerialTransport(port, tr.baud or DEFAULT_BAUD)
            transport_kind = "tr_serial"
        elif tr.transport == "tcp":
            if not tr.host:
                raise BackendSetupError(
                    '[teensyrom].host is required when transport = "tcp" '
                    '(the TR\'s IP; find it via CCGMS "ATC" or RTC sync)'
                )
            transport = TcpTransport(tr.host, tr.tcp_port or DEFAULT_TCP_PORT)
            transport_kind = "tr_tcp"
        else:
            raise BackendSetupError(
                f"unknown [teensyrom].transport {tr.transport!r} (want: serial, tcp)"
            )
        profile = replace(
            BASE_PROFILES[backend],
            system=system,
            default_fps=fps,
            write_transport=transport_kind,
            host_sid_model=host_model,
            host_sid_model_assumed=host_model_assumed,
            host_sid_chips=host_chips,
            host_sid_tune_match=cfg.hardware.host_sid_tune_match,
        )
        return TeensyROMBackend(
            transport,
            profile=profile,
            storage=tr.storage,
            dma_slicing=tr.dma_slicing,
            dma_slice_bytes=tr.dma_slice_bytes,
            dma_slice_gap_us=tr.dma_slice_gap_us,
        )

    raise BackendSetupError(
        f"unknown [hardware].backend {backend!r} — known backends: {', '.join(BACKENDS)}"
    )
