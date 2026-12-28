"""Host-side SID register tracker driven by a pure-Python 6502 emulator.

SID I/O is write-only and reads of $D400-$D418 return open-bus zeros, so live
register state cannot be recovered from the U64. This module runs the same SID
file in parallel on a host-side 6502 ([py65](https://github.com/mnaberez/py65),
pure Python) and traps writes to $D400-$D418 into a 25-byte shadow that `regs()`
returns; audio still plays on the real SID and the emulator's own output is
discarded.

The emulator has to be ticked at the rate the tune's PLAY is *really* called at
— the kernal jiffy IRQ rate ([C64Backend.sid_vsync_play_rate_hz](../hw/backend.py)),
times a CIA-timed multispeed tune's own multiple ([play_rate_hz]) — not the video
frame rate. Validation (RSID/load_addr/play_addr) is delegated to
[parse_psid_for_player](../hw/api.py), so SidHostEmu refuses the same SIDs
[Ultimate64API.run_sid_player](../hw/api.py) refuses.

See docs/architecture/sid.md#waveformpy--sidemupy--sid_host_emupy--sid-oscilloscope-scene.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from py65.devices.mpu6502 import MPU

from c64cast.hw.api import parse_psid_for_player
from c64cast.hw.c64 import (
    CIA1,
    CIA2,
    CPU,
    RESERVED_IO_WINDOWS,
    ROM,
    SID,
    VECTORS,
    VIC,
    RamRegion,
)

from .sidemu import SID_REG_COUNT

log = logging.getLogger(__name__)

# Pushed onto the 6502 stack before each JSR-equivalent into INIT/PLAY. RTS
# pulls a word and adds 1, so $FEFF yields PC=$FF00 after the final RTS — the
# step loop treats that PC as "the called routine returned". $FF00 itself reads
# as $60 (RTS) from the ROM-stub fill below.
_SENTINEL_PUSH = 0xFEFF
_SENTINEL_PC = 0xFF00

# $A000-$FFFF (BASIC, kernal) is filled with $60 (RTS), so a JSR into the
# ROM-mapped region returns immediately instead of looping the emulator.
_ROM_FILL_LO = 0xA000
_ROM_FILL_BYTE = 0x60

# Hardware-vector slots inside the ROM fill, pointed at $A000 (an RTS) so a
# stray BRK cannot loop through an unset $FFFE vector.
_VEC_NMI = 0xFFFA
_VEC_RESET = 0xFFFC
_VEC_IRQ = 0xFFFE
_RTS_TARGET = _ROM_FILL_LO  # any RTS-filled address works

# Per-call cycle caps, split by routine. PLAY runs every frame, so 50 k cycles
# (~4 ms of host CPU at ~11 M cyc/s) bounds a "wait for raster" spin without
# starving the render thread; a typical PLAY is ~2k-20k cycles. INIT runs once
# per tune and does heavy one-time work — Galway's Times of Lore copies a ~4 KB
# block per subtune, ~65 k cycles — so 2 M (~170 ms at ~11 M cyc/s) covers fat
# decompressors while still bounding a degenerate raster-waiting INIT.
_PLAY_CYCLE_CAP = 50_000
_INIT_CYCLE_CAP = 2_000_000

# py65 binds all 105 undocumented opcodes to `inst_not_implemented` with a
# cycletime of 0, so a loop built out of them spends real host time and never
# advances `processorCycles` — a crafted .sid measured 7-21 s per tick_play()
# against the ~4 ms cap above. `_run_routine` therefore bounds interpreter steps
# too and ends the pass at an unimplemented opcode rather than executing it. The
# per-step test costs ~3% of tick_play (0.126 → 0.130 ms measured for a
# 64-iteration table-copy PLAY).
_ILLEGAL_OPCODE_CYCLETIME = 0

# 4096 steps is ~4 ms of py65 at the ~1 M steps/s this interpreter manages, so
# the overshoot past a deadline is bounded at roughly one video frame.
_WALL_CLOCK_CHECK_STEPS = 4096

# Wall-clock ceiling on a single INIT: _INIT_CYCLE_CAP bounds emulated cycles,
# which is not time — 2 M cycles of the most expensive legal 2-cycle opcode
# measured 0.68 s. An analysis run gets the smaller of this and what is left of
# its HostEmuBudget.
_INIT_DEADLINE_S = 1.0

# Wall-clock ceiling on a single PLAY pass, applied only where one is *sampled*
# — footprint runs and the pre-flight, which already distrust a truncated pass;
# a pass there gets the smaller of this and what is left of the caller's
# HostEmuBudget. The rate probe *prices* a pass rather than sampling one, so it
# runs to completion undeadlined (see [detect_play_rate_hz]), and the live
# render path gets no cap either — a truncated PLAY leaves the $D4xx shadow
# holding half a frame's writes. What bounds the render path is the poll period,
# sized against a measured pass cost; see [sustainable_poll_period_s].
#
# 50 ms is ~3x the most expensive *legal* PLAY measured (a pass that stays just
# inside _PLAY_CYCLE_CAP costs ~16 ms), so it binds on degenerate passes only.
_PLAY_DEADLINE_S = 0.05

# What the C64-side player writes to $D418 once INIT returns; must match
# SID_PLAYER_MC_TEMPLATE and REINIT_STUB_TEMPLATE in hw/api.py.
_PLAYER_VOLUME = 0x0F

# ~2000 ticks is ~33 s of tune time at 60 Hz; footprints were observed to
# stabilize well before 1000.
FOOTPRINT_TICKS = 2000

# Wall-clock budget for ONE footprint run. A cheap PLAY finishes all 2000 passes
# in ~0.5 s, but the per-pass cap does not bound the run: a PLAY legally burning
# just under _PLAY_CYCLE_CAP measured ~12 s for a 172-byte crafted PSID.
FOOTPRINT_DEADLINE_S = 2.0

# Wall-clock budget for the WHOLE of one tune's analysis — every footprint run
# and every INIT it constructs. The per-run deadline bounds one call, not the
# call count, and the file sets the count: a 306-byte PSID declaring 16 subtunes
# measured 43 s of blocked main thread when each of its 18 runs drew a fresh 2 s.
# 6 s leaves an ordinary 16-subtune tune (~0.25 s per run) and Galway's Times of
# Lore (11 subtunes) finishing well inside it.
ANALYSIS_BUDGET_S = 6.0

# A multispeed tune's CIA #1 Timer A latch is often written by the first PLAY
# rather than by INIT (Galway's Times of Lore does exactly that), so the rate is
# unknowable until PLAY has run once. 64 passes is ~1 s of song at 60 Hz; the
# count bounds no duration, so the caller's HostEmuBudget bounds the seconds.
RATE_PROBE_TICKS = 64

# What one PLAY pass is charged when the probe never got to time one. A pass
# that stays just inside _PLAY_CYCLE_CAP measured ~16 ms, so this is the worst a
# *legal* pass can cost — a fail-safe default rather than an inference, chosen
# because the two errors are not symmetric: assuming free saturates a core
# silently, assuming expensive slows the wakeups visibly and says so. The charge
# always bites — against the catch-up threads' 0.5 fraction it asks for a 32 ms
# period, above both the 16.7 ms NTSC and 20 ms PAL vsync periods — but it is
# not a state either caller can currently reach.
UNMEASURED_PASS_COST_S = 0.016


class RunDeadline(NamedTuple):
    """The instant one host-emulation run may not pass, carried together with
    which of the two bounds `HostEmuBudget.run_deadline` took the min of
    produced it.

    The two travel as one value so they cannot disagree: an instant derived from
    one per-run cap but reported against another quotes a bound that never
    applied, and recovering the provenance afterwards by comparing the instant
    against the emulator's own budget answers for *that* budget — the footprint
    and pre-flight helpers take a budget as a parameter, so it need not be the
    one this deadline came from.

    Every production caller goes through :meth:`HostEmuBudget.run_deadline` or
    :meth:`RunDeadline.own_cap`, neither of which can produce a mismatched
    triple. This is a plain `NamedTuple`, though, so its three fields can still
    be passed independently. Derive, do not construct.
    """

    #: The absolute instant, in the clock domain that produced it.
    at: float
    #: True when the shared budget's remaining instant won the min — the only
    #: case in which something other than this run can have spent it.
    from_budget: bool
    #: The per-run cap the other operand was built from, for the message.
    cap_s: float

    @classmethod
    def own_cap(cls, now: float, cap_s: float) -> RunDeadline:
        """A deadline for a run with no shared budget: its own cap, and nothing
        else can have spent it."""
        return cls(now + cap_s, False, cap_s)


class HostEmuBudget:
    """One wall-clock budget shared by every host-emulation run a single tune's
    analysis performs — footprint passes and the INITs between them alike.

    A budget is an absolute instant, not a duration, so passing the same object
    down a scan loop is what makes the loop's cost bounded once instead of once
    per call. Construct it *before* the first `SidHostEmu`, since construction
    runs INIT and no per-pass cap bounds that.

    `clock` is injected so the arithmetic is testable without sleeping.
    """

    __slots__ = ("deadline", "_clock")

    def __init__(
        self,
        seconds: float = ANALYSIS_BUDGET_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self.deadline = clock() + seconds

    def remaining(self) -> float:
        """Seconds left, negative once the budget is blown."""
        return self.deadline - self._clock()

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def deadline_for(self, seconds: float) -> float:
        """The instant one run may not pass: its own per-run cap or what is
        left of the shared budget, whichever comes first.

        For a loop bound, where only the instant is wanted. A routine run takes
        :meth:`run_deadline` instead, so the instant and its provenance stay
        one value; this delegates rather than repeating the `min` so the two can
        never answer differently."""
        return self.run_deadline(seconds).at

    def run_deadline(self, seconds: float) -> RunDeadline:
        """The instant one run may not pass, and which of the two bounds it is.

        `min` returns one of its operands rather than a computation over them,
        so for finite values `from_budget` is exact, and `<=` rather than `<`
        matches the tie-break `min` itself makes: on a tie the budget has exactly
        this run's cap left. NaN would break the correspondence — `min` returns
        `self.deadline` while the comparison reports False — and is unreachable
        here, since `seconds` is always a module constant and a clock is
        monotonic."""
        own = self._clock() + seconds
        return RunDeadline(min(self.deadline, own), self.deadline <= own, seconds)

    def now(self) -> float:
        return self._clock()


# SID file structural helpers live here rather than in waveform.py so
# audio_source can use them without importing the oscilloscope renderer (numpy /
# voice_scope). waveform.py re-exports them for back-compat.


@dataclass
class SidHeader:
    magic: str
    version: int
    num_songs: int
    start_song: int
    name: str
    author: str
    released: str
    # Decoded PSID v2+ flags. None on v1 headers (no flags field).
    clock: str | None  # "PAL", "NTSC", "PAL+NTSC", "?" or None
    sid_model: (
        str | None
    )  # "6581", "8580", "6581+8580", "?" or None — chip 0 only, == sid_models[0]
    # $Dxxx base of every SID chip the tune drives, chip 0 first (always
    # $D400), from the PSID v3/v4 second/third SID-address bytes ($7A/$7B) or
    # the websid extra-SID list that replaces them.
    sid_addresses: tuple[int, ...] = (SID.BASE,)
    # Same length/order as sid_addresses (sid_models[0] == sid_model). An entry
    # is None when that chip's model bits aren't trustworthy: the header
    # version/address-byte gating that makes the chip's address entry exist is
    # what makes its model bits meaningful. See parse_sid_header.
    sid_models: tuple[str | None, ...] = (None,)


def _overlaps(lo: int, hi: int, region_lo: int, region_size: int) -> bool:
    """True when [lo, hi) overlaps the region [region_lo, region_lo+size)."""
    region_hi = region_lo + region_size
    return lo < region_hi and hi > region_lo


# PSID v2+ flags field (2 bytes, big-endian, at offset 0x76-0x77) layout:
# clock is bits 2-3 and sidModel1 is bits 4-5, both in the LOW byte (0x77).
# sidModel2 (bits 6-7) is *also* in the low byte, alongside model1 — only
# sidModel3 (bits 8-9, i.e. bits 0-1 of the HIGH byte 0x76) lives in the
# high byte.
_CLOCK_TABLE = {0: "?", 1: "PAL", 2: "NTSC", 3: "PAL+NTSC"}
_MODEL_TABLE = {0: "?", 1: "6581", 2: "8580", 3: "6581+8580"}

# PSID extra-SID address bytes: secondSIDAddress at $7A (v3+), thirdSIDAddress
# at $7B (v4+). The byte encodes the middle nibble of a $Dxx0 base: address =
# $D000 | (byte << 4), so 0x42 → $D420, 0x50 → $D500, 0xE0 → $DE00. Zero means
# "no chip". The spec permits only even bytes resolving to the $D420-$D7E0 and
# $DE00-$DFE0 windows; a byte outside them is malformed and degrades to
# single-SID. The bases become DMA write targets and reach TrappedRam._addr_map,
# so the range check is load-bearing rather than cosmetic.
_SECOND_SID_ADDR = 0x7A
_THIRD_SID_ADDR = 0x7B
_EXTRA_SID_WINDOWS = ((0xD420, 0xD7E0), (0xDE00, 0xDFE0))

# The spec's $DE00-$DFE0 "cartridge" window permits a chip on I/O c64cast drives
# itself: the REU's command registers ($DF00-$DF0A) and the Ultimate Audio
# sampler's page ($DF20-$DFFF). A header must not aim register writes there —
# WaveformScene.teardown writes 25 zero bytes at every declared base. The rule
# is a window overlap against those devices' own address constants
# (c64cast.hw.c64.RESERVED_IO_WINDOWS, shared with the multi-SID planner), not a
# list of excluded literals.


def _decode_extra_sid_addr(byte: int) -> int | None:
    """Decode a PSID extra-SID address byte to a $Dxx0 base, or None when the
    byte is 0 (absent) or is not one the PSID spec permits: odd bytes and
    anything resolving outside the $D420-$D7E0 / $DE00-$DFE0 windows are
    refused, which also excludes chip 0's own $D400. A base whose 25-byte
    register window would reach hardware c64cast drives itself is refused too
    — see RESERVED_IO_WINDOWS."""
    if byte == 0 or byte & 1:
        return None
    addr = 0xD000 | (byte << 4)
    if addr == SID.BASE:
        return None
    if not any(lo <= addr <= hi for lo, hi in _EXTRA_SID_WINDOWS):
        return None
    if any(
        _overlaps(addr, addr + SID_REG_COUNT, lo, hi - lo + 1) for lo, hi in RESERVED_IO_WINDOWS
    ):
        return None
    return addr


def _append_distinct_sid_base(addresses: list[int], addr: int) -> bool:
    """Append `addr` to `addresses` unless its 25-byte register window touches
    one already accepted. Returns True when appended.

    TrappedRam builds its absolute-address → (bank, offset) map as a dict
    comprehension over the bases, so a later bank wins every colliding key: a
    duplicate base leaves the earlier chip's shadow permanently all-zero and a
    partial overlap steals just the shared registers. Refusing the collision here
    keeps every chip's window distinct for every consumer, not just the trap."""
    if any(abs(addr - existing) < SID_REG_COUNT for existing in addresses):
        return False
    addresses.append(addr)
    return True


# C0, DEL and C1 — the ISO-8859-1 control code points.
_CONTROL_TO_SPACE = dict.fromkeys((*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0)), " ")


def _decode_header_text(field: bytes) -> str:
    """Decode a PSID/RSID 32-byte text field for display: ISO-8859-1, since
    composer names carry accented letters, with control characters replaced by
    spaces — `waveform._SYSTEM_MISMATCH_ARROW` is a C0 sentinel keyed on the
    metadata row's contents."""
    text = field.rstrip(b"\x00").decode("latin-1")
    return text.translate(_CONTROL_TO_SPACE).rstrip()


_MAX_SIDS = 8

# The unofficial "websid" header, laid out as VICE's src/c64/psid.c reads it.
# The v3/v4 address bytes are replaced by a zero-terminated list of big-endian
# words, one per extra SID: address byte high, flags low (model in bits 4-5,
# where 0 means "same as SID 1", and stereo channel in bit 6). The flags word at
# $76 describes SID 1 alone, so its v3/v4 model2/model3 bits mean nothing here.
_WEBSID_VERSION = 0x4E
_WEBSID_LIST = 0x7A
_WEBSID_ENTRY_BYTES = 2
# The end of the longest header parse_sid_header reads, whatever its version.
MAX_SID_HEADER_BYTES = _WEBSID_LIST + (_MAX_SIDS - 1) * _WEBSID_ENTRY_BYTES


def _declare_extra_sid(
    addresses: list[int], models: list[str | None], addr_byte: int, model: str | None
) -> None:
    """Add the chip a header's address byte names to both lists, or to neither
    when the address is refused."""
    base = _decode_extra_sid_addr(addr_byte)
    if base is not None and _append_distinct_sid_base(addresses, base):
        models.append(model)


def _websid_extra_sids(data: bytes, model1: str | None) -> Iterator[tuple[int, str | None]]:
    """The (address byte, model) of each entry in a websid header's extra-SID
    list. The payload starts at the header's data offset, so a list missing its
    terminator ends there."""
    data_offset = int.from_bytes(data[6:8], "big")
    end = min(data_offset, len(data), MAX_SID_HEADER_BYTES)
    for at in range(_WEBSID_LIST, end - _WEBSID_ENTRY_BYTES + 1, _WEBSID_ENTRY_BYTES):
        addr_byte, flags = data[at], data[at + 1]
        if addr_byte == 0 and flags == 0:
            return
        model_bits = (flags >> 4) & 0x03
        yield addr_byte, _MODEL_TABLE[model_bits] if model_bits else model1


def parse_sid_header(data: bytes) -> SidHeader:
    """Parse the PSID/RSID v1+ header. Validates magic, returns metadata.

    Reads the v2+ flags field at offset 0x76-0x77 (2 bytes, big-endian) to
    surface SID chip model(s) + PAL/NTSC clock. v1 headers (length 118)
    leave clock/sid_model/sid_models as None. On PSID v3/v4 headers, reads
    the second/third SID-address bytes ($7A/$7B) into `sid_addresses` (chip
    0 = $D400 first), and gates model2/model3 on those same address bytes
    being present — a chip's model is only trusted if the header actually
    declares that chip exists (mirrors the firmware's ConfigSIDs).

    Version $4E is the unofficial websid header, whose extra SIDs come from
    `_websid_extra_sids` instead. Any other version above 4 is unassigned and
    reads as v4."""
    if len(data) < 22:
        raise ValueError("SID file too short to contain a header")
    magic = data[:4]
    if magic not in (b"PSID", b"RSID"):
        raise ValueError(f"not a SID file (expected PSID/RSID magic, got {magic!r})")
    version = int.from_bytes(data[4:6], "big")
    clock: str | None = None
    model1: str | None = None
    model2: str | None = None
    model3: str | None = None
    if version >= 2 and len(data) >= 0x78:
        flags = (data[0x76] << 8) | data[0x77]
        clock = _CLOCK_TABLE[(flags >> 2) & 0x03]
        model1 = _MODEL_TABLE[(flags >> 4) & 0x03]
        if version >= 3:
            model2 = _MODEL_TABLE[(flags >> 6) & 0x03]
        if version >= 4:
            model3 = _MODEL_TABLE[(flags >> 8) & 0x03]
    # Extra SID chips (v3 adds a 2nd, v4 a 3rd, websid a list). Chip 0 is
    # always $D400.
    addresses = [SID.BASE]
    models = [model1]
    if version == _WEBSID_VERSION:
        for addr_byte, model in _websid_extra_sids(data, model1):
            _declare_extra_sid(addresses, models, addr_byte, model)
    else:
        if version >= 3 and len(data) > _SECOND_SID_ADDR:
            _declare_extra_sid(addresses, models, data[_SECOND_SID_ADDR], model2)
        if version >= 4 and len(data) > _THIRD_SID_ADDR and len(addresses) == 2:
            _declare_extra_sid(addresses, models, data[_THIRD_SID_ADDR], model3)
    return SidHeader(
        magic=magic.decode("ascii"),
        version=version,
        num_songs=int.from_bytes(data[14:16], "big"),
        start_song=int.from_bytes(data[16:18], "big"),
        name=_decode_header_text(data[22:54]),
        author=_decode_header_text(data[54:86]),
        released=_decode_header_text(data[86:118]) if len(data) >= 118 else "",
        clock=clock,
        sid_model=model1,
        sid_addresses=tuple(addresses),
        sid_models=tuple(models),
    )


# Filename fallback for tunes whose header understates the SID count (or
# predates v3/v4): HVSC names multi-SID files "..._<N>SID.sid". Only ever used
# to *raise* the header count, never lower it. Clamped to 2-8.
_FILENAME_SID_COUNT_RE = re.compile(r"(?i)(\d)sid\.sid$")
# Stride between synthesized canonical chip bases when the count comes from the
# filename but the header gives no addresses ($D400, $D420, $D440, ...). Matches
# plan_sid_map's default UltiSID split stride and the most common HVSC layout.
_CANONICAL_SID_STRIDE = 0x20
# How many canonical slots the filename fallback may walk looking for one the
# header has not claimed — enough that _MAX_SIDS chips fit even when every
# header address collides.
_CANONICAL_SLOT_LIMIT = 2 * _MAX_SIDS


def detect_sid_addresses(path: str | None, data: bytes) -> tuple[int, ...]:
    """The $Dxxx base of every SID chip a tune drives, chip 0 ($D400) first.

    Authoritative source is the PSID header (`SidHeader.sid_addresses`). A
    filename ``_<N>SID.sid`` hint can *raise* the count above what the header
    declares (the ambiguous case of a v1/v2 header that can't declare extra
    chips) — the extra chips get canonical stride-$20 bases appended, since the
    filename carries no address info. Never lowers the header's count. The
    result has 1..8 entries; a plain single-SID tune yields ``($D400,)``."""
    try:
        addresses = list(parse_sid_header(data).sid_addresses)
    except ValueError:
        addresses = [SID.BASE]
    if path is not None:
        m = _FILENAME_SID_COUNT_RE.search(path)
        if m:
            want = min(int(m.group(1)), _MAX_SIDS)
            # Walk canonical slots rather than counting them: a header address
            # can already sit on one, and a base repeated in the tuple silently
            # kills the earlier chip's shadow.
            for slot in range(_CANONICAL_SLOT_LIMIT):
                if len(addresses) >= want:
                    break
                _append_distinct_sid_base(addresses, SID.BASE + slot * _CANONICAL_SID_STRIDE)
    return tuple(addresses[:_MAX_SIDS])


def _sid_payload_extent(sid_bytes: bytes) -> tuple[int, int]:
    """Return (load_addr, end_addr_exclusive) for the SID's payload bytes
    once loaded on the C64. Mirrors the load-address handling in
    `api.parse_psid_for_player` without re-running its full validation —
    used to refuse tunes whose payload would clobber a scene's display
    regions. Assumes the SID header has already been validated (magic +
    minimum length) by `parse_sid_header`."""
    data_offset = int.from_bytes(sid_bytes[6:8], "big")
    load_addr = int.from_bytes(sid_bytes[8:10], "big")
    payload = sid_bytes[data_offset:]
    if load_addr == 0 and len(payload) >= 2:
        load_addr = payload[0] | (payload[1] << 8)
        payload = payload[2:]
    return load_addr, load_addr + len(payload)


def _play_bank_for_footprints(
    write_fp: bytes | bytearray, access_fp: bytes | bytearray
) -> int | None:
    """Return the $01 CPU-port override the player should use around JSR play,
    or None to let api.run_sid_player's address-keyed heuristic decide.

    The heuristic banks on the play *address* page, but a tune can read its
    live song data from RAM under BASIC ROM ($A000-$BFFF) while its code sits
    below it — Galway's Times of Lore subtunes 2-11 copy per-song data to
    $B400 at INIT and read it back every PLAY. With the default $37 (BASIC
    mapped) PLAY reads ROM there instead of the data → silence. We return
    $36 (BASIC out) when PLAY reads an address under BASIC ROM that the tune
    also *wrote* — proof it's RAM data, not the ROM itself. A tune that reads
    BASIC ROM *as data* (e.g. Galway's Comic Bakery table) writes nothing
    there, so the intersection is empty and we keep $37."""
    # Pure Python rather than numpy, which this otherwise-light module does not
    # import; the window is only 8 KB and a hit usually lands early.
    for addr in range(ROM.BASIC_LO, ROM.BASIC_HI):
        if write_fp[addr] and access_fp[addr]:
            return CPU.PORT_BASIC_OUT
    return None


def payload_overlaps_display_ram(
    sid_bytes: bytes, regions: Iterable[RamRegion]
) -> RamRegion | None:
    """The first of `regions`, a display mode's `bank0_ram`, that the SID
    payload would load over, else None.

    A `SourceScene`'s display mode is hardwired to VIC bank 0 and, unlike
    WaveformScene, cannot relocate, so the caller refuses such a SID. Most HVSC
    tunes load at $1000 with multi-KB payloads, so bitmap displays frequently
    conflict and petscii is the robust pairing."""
    payload_lo, payload_hi = _sid_payload_extent(sid_bytes)
    for region in regions:
        if _overlaps(payload_lo, payload_hi, region.base, region.size):
            return region
    return None


_CIA_TIMER_BYTES = 4  # Timer A lo/hi, Timer B lo/hi

# Registers whose value only the real machine has. Tunes roll dice with them:
# Galway's Times of Lore picks its solo's phrases from the raster line.
_CHIP_VALUES = frozenset(
    (
        VIC.D011_CONTROL_1,
        VIC.D012_RASTER,
        SID.OSC3,
        SID.ENV3,
        *range(CIA1.TIMER_A_LO, CIA1.TIMER_A_LO + _CIA_TIMER_BYTES),
        *range(CIA2.TIMER_A_LO, CIA2.TIMER_A_LO + _CIA_TIMER_BYTES),
    )
)
_CHIP_VALUES_LO = min(_CHIP_VALUES)

# How long a roll's outcome has to stay put before it is read back, and again
# before it is used. Longer than the scope and the machine are ever apart in a
# scene that keeps up.
_ROLL_SETTLE_S = 0.5
# A machine this many settles behind the emulator is not going to be matched.
_ROLL_READ_TRIES = 10
_ROLL_READ_TIMEOUT_S = 0.25
# One request costs about the same at 1 byte and at 175.
_ROLL_SPAN_GAP = 128
_ROLL_MAX_SPANS = 4
_ROLL_MAX_BYTES = 1024


def _machine_ram_readable(addr: int) -> bool:
    """Whether a DMA read of `addr` answers with the tune's own RAM. Under the
    BASIC and KERNAL ROMs and the I/O page it does not, and the stack page is
    whatever the interrupted code left there."""
    return 0x02 <= addr < 0x100 or 0x200 <= addr < 0xA000 or 0xC000 <= addr < 0xD000


def _spans(addrs: Iterable[int]) -> list[tuple[int, int]]:
    """`addrs` as ``(start, length)`` runs, bridging gaps up to _ROLL_SPAN_GAP."""
    runs: list[list[int]] = []
    for a in sorted(addrs):
        if runs and a - runs[-1][1] <= _ROLL_SPAN_GAP:
            runs[-1][1] = a
        else:
            runs.append([a, a])
    return [(lo, hi - lo + 1) for lo, hi in runs]


class TrappedRam:
    """64 KB RAM array that py65's MPU(memory=...) speaks to via plain
    `self.memory[addr]` / `self.memory[addr] = val` (verified in the
    py65 source: every read goes through MPU.ByteAt → self.memory[addr],
    every write is a direct subscript-store).

    Writes to any configured SID chip's registers ($D400-$D418, plus each
    extra chip's $Dxx0 bank on a multi-SID tune) land in both the RAM array AND
    that chip's 25-byte `sid_shadows[bank]` buffer, which the scene reads via
    SidHostEmu.regs(bank). Single-SID (the default `sid_bases=($D400,)`) shadows
    only $D400 — byte-identical to the prior $D400-only trap.

    `gate_low_banks[bank][v]` is set whenever a write clears chip `bank` voice
    v's gate bit. SID players retrigger a note with a "hard restart" — gate off
    then on, often within one PLAY call — and the 25-byte shadow keeps only the
    final write, so the edge would be invisible and a plucked (sustain=0) voice
    would never re-attack. SidHostEmu.retriggers() reads this to recover those
    intra-tick retriggers; reset per tick by SidHostEmu.tick_play.

    When `track_footprint` is set, every write also marks `footprint[addr]`
    so a throwaway run can report which RAM the tune touches (used by
    [ram_write_footprint] to place the C64-side player in RAM the tune
    demonstrably never writes). `footprint` is None on the normal scope
    path so the hot write path costs only one `is not None` test.

    When `track_access` is set, every read AND write marks `access[addr]` —
    a stricter footprint that also catches RAM the tune merely *reads*. The
    display-bank choice needs this: a tune that copies per-song data into a
    VIC bank at INIT and reads it back during PLAY (e.g. Galway's Times of
    Lore at $B400) would be invisible to the write-only footprint, so the
    bitmap would clobber live song data. See [ram_play_access_footprint].
    `access` is None on the normal scope path (one `is not None` test).
    """

    __slots__ = (
        "ram",
        "sid_bases",
        "sid_shadows",
        "_addr_map",
        "footprint",
        "access",
        "gate_low_banks",
        "cia1_timer_a_written",
        "rolled",
        "rolling",
        "routine_start",
    )

    # The gate bit lives in the voice control register.
    _CONTROL_OFFSETS = frozenset(
        v * SID.BYTES_PER_VOICE + SID.OFF_CONTROL for v in range(SID.N_VOICES)
    )
    # CIA #1 Timer A latch bytes — a CIA-timed (multispeed) tune writes
    # these from INIT to set its PLAY call rate; see SidHostEmu.play_rate_hz.
    _CIA1_TIMER_A = frozenset((CIA1.TIMER_A_LO, CIA1.TIMER_A_HI))

    def __init__(
        self,
        track_footprint: bool = False,
        track_access: bool = False,
        sid_bases: tuple[int, ...] = (SID.BASE,),
    ) -> None:
        self.ram = bytearray(65536)
        for i in range(_ROM_FILL_LO, 0x10000):
            self.ram[i] = _ROM_FILL_BYTE
        for vec in (_VEC_NMI, _VEC_RESET, _VEC_IRQ):
            self.ram[vec] = _RTS_TARGET & 0xFF
            self.ram[vec + 1] = (_RTS_TARGET >> 8) & 0xFF
        # The absolute-address → (bank, offset) lookup lets the write trap route
        # each $Dxxx write to the right chip in one dict.get.
        self.sid_bases = sid_bases
        self.sid_shadows = [bytearray(SID_REG_COUNT) for _ in sid_bases]
        self._addr_map: dict[int, tuple[int, int]] = {
            base + off: (bank, off)
            for bank, base in enumerate(sid_bases)
            for off in range(SID_REG_COUNT)
        }
        # Per-(chip, voice) "gate cleared during this tick"; reset by tick_play.
        self.gate_low_banks = [bytearray(SID.N_VOICES) for _ in sid_bases]
        self.footprint: bytearray | None = bytearray(65536) if track_footprint else None
        # 1 = read or written at least once. See [ram_play_access_footprint].
        self.access: bytearray | None = bytearray(65536) if track_access else None
        # A tune writing CIA #1 Timer A is CIA-timed (multispeed), not vsync.
        self.cia1_timer_a_written = False
        # What a routine wrote after reading a chip value, against what was
        # there when the routine began, less whatever has been written again
        # since. None until a routine reads one.
        self.rolled: dict[int, int] | None = None
        # True while the routine that opened `rolled` is still running.
        self.rolling = False
        # RAM as the running routine found it. Not the value a roll's write
        # replaces: Times of Lore stirs its random table before it reads the
        # raster line, and again after.
        self.routine_start = bytearray(65536)

    def begin_routine(self) -> None:
        if self.rolled is None:
            self.routine_start[:] = self.ram

    def __getitem__(self, addr: int) -> int:
        # Wrap at 64 KB the way the real 6510's address bus does. py65's
        # MPU.WordAt(addr) reads addr+1 without masking, so a 3-byte
        # absolute-addressing opcode executed at $FFFE would ask a bytearray for
        # index $10000 and raise IndexError out of the interpreter.
        addr &= 0xFFFF
        if self.access is not None:
            self.access[addr] = 1
        if addr >= _CHIP_VALUES_LO and self.rolled is None and addr in _CHIP_VALUES:
            self.rolled = {}
            self.rolling = True
        return self.ram[addr]

    def __setitem__(self, addr: int, val: int) -> None:
        addr &= 0xFFFF
        if self.rolled is not None:
            if self.rolling:
                self.rolled[addr] = self.routine_start[addr]
            else:
                self.rolled.pop(addr, None)
        self.ram[addr] = val
        if self.footprint is not None:
            self.footprint[addr] = 1
        if self.access is not None:
            self.access[addr] = 1
        if addr in self._CIA1_TIMER_A:
            self.cia1_timer_a_written = True
        hit = self._addr_map.get(addr)
        if hit is not None:
            bank, off = hit
            self.sid_shadows[bank][off] = val
            # retriggers() recovers this as a hard restart even when the
            # shadow's final value is gate-high.
            if off in self._CONTROL_OFFSETS and not (val & SID.GATE):
                voice = (off - SID.OFF_CONTROL) // SID.BYTES_PER_VOICE
                self.gate_low_banks[bank][voice] = 1


class SidHostEmu:
    """Runs a SID file's INIT once and PLAY per `tick_play()` on a
    pure-Python 6502 (py65), trapping writes to $D400-$D418 into a
    25-byte shadow. The shadow is what WaveformScene's render thread
    consumes as a replacement for the broken-on-U64 SID read path.

    Audio still comes from the real SID on the U64 — this emulator's
    output (if any — most SID PLAYs write directly to $D4xx and produce
    no other side effects we'd hear) is discarded.

    Construction loads the payload into RAM and runs INIT. Each
    subsequent `tick_play()` runs one PLAY pass. `regs()` returns a
    snapshot of $D400-$D418 after the most recent INIT or PLAY.
    """

    def __init__(
        self,
        sid_bytes: bytes,
        song: int = 0,
        track_footprint: bool = False,
        track_access: bool = False,
        sid_bases: tuple[int, ...] | None = None,
        budget: HostEmuBudget | None = None,
    ) -> None:
        self._parsed = parse_psid_for_player(sid_bytes, song=song)
        # Every wall-clock instant this emulator compares is read from THIS
        # clock, the budget's own when one was given: a deadline is only
        # meaningful in the clock domain that produced it.
        self._now: Callable[[], float] = time.monotonic if budget is None else budget.now
        # Default to the tune's own header addresses; a caller (WaveformScene)
        # may override to honor a filename ``_NSID`` hint the header understates.
        if sid_bases is None:
            sid_bases = parse_sid_header(sid_bytes).sid_addresses
        self.sid_bases: tuple[int, ...] = sid_bases
        self._memory = TrappedRam(
            track_footprint=track_footprint, track_access=track_access, sid_bases=sid_bases
        )
        self._mpu = MPU(memory=self._memory)
        # I=1 matches the real 6510 immediately after the kernal's SEI on reset.
        # IRQs are not modeled at all; this just avoids an opcode looking for one.
        self._mpu.p = MPU.INTERRUPT | MPU.UNUSED
        self._mpu.sp = 0xFF
        # The most recent _run_routine bailed at a cap instead of reaching the
        # sentinel RTS, so its $D4xx writes are partial. A tune whose PLAY caps
        # on every tick spins on a raster/IRQ this emulator never provides, and
        # would hang the C64-side player too — WaveformScene rejects it.
        self.last_routine_capped: bool = False
        # Sticky, and the constructor's INIT counts — the one no per-pass flag
        # can report, since it runs before the caller holds the object.
        # `last_routine_capped` answers "did the pass just run terminate" (the
        # PLAY pre-flight's question); this answers "is anything sampled from
        # this emulator a prefix" (FootprintSample.complete's).
        self.any_routine_capped: bool = False
        # Some routine ended on an opcode py65 does not implement. Distinct from
        # `last_routine_capped`: the tune runs fine on the real 6510 (LAX/SAX/SLO
        # are a normal hand-rolled player idiom), so this must NOT feed the PLAY
        # pre-flight's "would hang the machine" verdict. What it does mean is
        # that every pass stopped at the same instruction, so the RAM footprint
        # is a prefix — see FootprintSample.complete.
        self.saw_undecodable_opcode: bool = False
        # Why the last routine ended early, in words, or None if it returned.
        # The four causes are not interchangeable to a reader: a cycle/step cap
        # says the tune is expensive and always will be, a spent wall clock can
        # be an earlier pool-walk candidate's doing, an undocumented opcode says
        # py65 could not follow the tune, and an exception says py65 broke on it.
        # See init_truncation_notice.
        self._routine_end_cause: str | None = None
        # One undocumented-opcode warning per emulator (see _run_routine).
        self._illegal_opcode_reported: bool = False
        load = self._parsed.load_addr
        self._memory.ram[load : load + len(self._parsed.payload)] = self._parsed.payload
        # INIT is the one routine whose cap is measured in millions of cycles,
        # so it gets an explicit deadline, tightened to whatever is left of the
        # caller's shared analysis budget.
        load_deadline = (
            budget.run_deadline(_INIT_DEADLINE_S)
            if budget is not None
            else RunDeadline.own_cap(self._now(), _INIT_DEADLINE_S)
        )
        self._memory.begin_routine()
        self._run_routine(
            self._parsed.init_addr,
            a=(self._parsed.song_to_play - 1) & 0xFF,
            cap=_INIT_CYCLE_CAP,
            tag="init",
            deadline=load_deadline,
        )
        # Captured here rather than derived later from `any_routine_capped`,
        # which is sticky across PLAY passes and stops meaning "the INIT" the
        # moment the caller ticks — and which the undocumented-opcode ending,
        # the commonest way an INIT stops short, does not set at all.
        self.init_truncation: str | None = self._routine_end_cause
        self._memory.rolling = False
        self._passes = 0
        self._roll_waits_from: int | None = None
        self._roll_tries = 0
        self._machine_roll: dict[int, int] | None = None
        self._memory.sid_shadows[0][SID.MODE_VOL - SID.BASE] = _PLAYER_VOLUME

    @property
    def n_sids(self) -> int:
        """Number of SID chips this emulator shadows (>= 1)."""
        return len(self.sid_bases)

    def regs(self, bank: int = 0) -> bytes:
        """Return a 25-byte snapshot of chip `bank`'s $D4xx registers. Always
        exactly SID_REG_COUNT bytes: what INIT set, under the volume the
        C64-side player writes over it, and after `tick_play` the last frame's
        writes. `bank` 0 is the primary $D400 chip (the only chip on a
        single-SID tune)."""
        return bytes(self._memory.sid_shadows[bank])

    @property
    def silent_without_play(self) -> bool:
        """Whether skipping the PLAY call stops the tune. Not one that sounds
        from an NMI of its own, and not known of one whose INIT this emulator
        could not follow to its end."""
        nmi_vector = self._memory.ram[VECTORS.NMI : VECTORS.NMI + 2]
        return self.init_truncation is None and not any(nmi_vector)

    def tick_play(self, deadline: RunDeadline | None = None) -> None:
        """Run one PLAY pass. Re-entrant call into `play_addr`, same
        sentinel-RTS + budget discipline as INIT. The cycle/step caps bound a
        degenerate PLAY (one that spins waiting for a raster or an IRQ that
        will never fire in this emulator) so the render thread isn't starved.

        `deadline` is an optional `RunDeadline`, built by the caller from the
        budget it is charging the pass to. It carries its own per-run cap, so
        this method has no cap of its own to supply and no way to name one the
        deadline did not come from.

        Its instant must be on *this* emulator's clock (`_now`), which means
        the charged budget has to be the one this emulator's clock came from,
        or one sharing that clock. Nothing enforces it: a budget with its own
        injected clock against an emulator built on another would compare
        instants across domains, and the pass would then truncate on the first
        check or never — silently, since production has both as
        `time.monotonic`. The architecture note names this class.

        The paths that *sample* a pass — footprint runs and the pre-flight —
        pass one, so no single pass outlasts the HostEmuBudget it is charged
        to; a truncated sample is one they already distrust. The paths that
        *price* or *render* a pass pass none: the live render path, because
        truncating there leaves a visibly wrong scope (see _PLAY_DEADLINE_S),
        and [detect_play_rate_hz], because a truncated pass priced as a whole
        one is a censored measurement."""
        for gl in self._memory.gate_low_banks:
            gl[:] = bytes(SID.N_VOICES)
        self._memory.begin_routine()
        self._run_routine(
            self._parsed.play_addr,
            cap=_PLAY_CYCLE_CAP,
            tag="play",
            deadline=deadline,
        )
        self._memory.rolling = False
        self._passes += 1

    def follow_machine_rolls(
        self, read: Callable[[int, int, float], bytes | None], play_hz: float
    ) -> None:
        """Take the outcome of a dice roll from the machine playing the tune.

        A routine that reads a register in `_CHIP_VALUES` gets a value here that
        the real machine did not get, so what it computes from it differs, and
        the two play different notes from then on. The bytes it wrote are read
        back with `read` (address, length, timeout) and used in place of this
        emulator's.

        Call it after each batch of passes, from the thread that ticks. A byte
        written again since the roll is left alone: it moves with the song, and
        the machine is never at exactly the same pass. While half or more of the
        bytes the roll changed here are still unchanged there, the machine has
        yet to reach it, and the read is tried again. One changed byte would not
        do: some of them move with the song."""
        mem = self._memory
        if mem.rolled is None:
            return
        if self._roll_waits_from is None:
            self._roll_waits_from = self._passes
        if self._passes - self._roll_waits_from < _ROLL_SETTLE_S * play_hz:
            return
        self._roll_waits_from = self._passes
        if self._machine_roll is None:
            self._roll_tries += 1
            last_try = self._roll_tries >= _ROLL_READ_TRIES
            before = {a: v for a, v in mem.rolled.items() if _machine_ram_readable(a)}
            spans = _spans(before)
            if (
                not spans
                or len(spans) > _ROLL_MAX_SPANS
                or sum(length for _, length in spans) > _ROLL_MAX_BYTES
            ):
                self._forget_roll()
                return
            found = self._read_machine(read, spans)
            changed = [a for a, v in before.items() if mem.ram[a] != v]
            if found is not None and (
                last_try or 2 * sum(found[a] == before[a] for a in changed) < len(changed)
            ):
                self._machine_roll = {a: found[a] for a in before}
            elif last_try:
                self._forget_roll()
            return
        taken = {a: v for a, v in self._machine_roll.items() if a in mem.rolled}
        differing = sum(mem.ram[a] != v for a, v in taken.items())
        for addr, val in taken.items():
            mem.ram[addr] = val
        if differing:
            log.debug("sid_host_emu: took %d bytes of a dice roll from the machine", differing)
        self._forget_roll()

    @staticmethod
    def _read_machine(
        read: Callable[[int, int, float], bytes | None], spans: list[tuple[int, int]]
    ) -> dict[int, int] | None:
        found: dict[int, int] = {}
        for start, length in spans:
            data = read(start, length, _ROLL_READ_TIMEOUT_S)
            if data is None or len(data) != length:
                return None
            found.update(enumerate(data, start))
        return found

    def _forget_roll(self) -> None:
        self._memory.rolled = None
        self._roll_waits_from = None
        self._roll_tries = 0
        self._machine_roll = None

    def retriggers(self, bank: int = 0) -> tuple[bool, bool, bool]:
        """Per-voice hard-restart detection for chip `bank` on the most recent
        tick_play().

        A voice whose control register was written gate-low at some point
        during the tick but whose final shadow gate is high underwent a
        hard restart — the gate pulsed off→on within one PLAY call, a
        retrigger the 25-byte shadow alone collapses to gate-still-high.
        WaveformScene feeds this to SIDEmulator.update_registers so plucked
        (sustain=0) leads re-attack on every note instead of flatlining
        after their first decay. Voices that ended gate-low are ordinary
        note-offs handled by the shadow's gate edge, so they're excluded."""
        gl = self._memory.gate_low_banks[bank]
        shadow = self._memory.sid_shadows[bank]
        result = []
        for v in range(SID.N_VOICES):
            final_gate = bool(shadow[v * SID.BYTES_PER_VOICE + SID.OFF_CONTROL] & SID.GATE)
            result.append(bool(gl[v]) and final_gate)
        return (result[0], result[1], result[2])

    def play_rate_hz(self, video_hz: float, clock_hz: float) -> float:
        """Effective PLAY call rate for this tune, in Hz.

        Most PSIDs are vsync-timed: PLAY is called once per video frame
        (`video_hz` = 50 PAL / 60 NTSC). But a CIA-timed (multispeed) tune
        programs CIA #1 Timer A from its INIT; the real C64's kernal-IRQ
        chain then fires PLAY at `clock_hz / (latch + 1)` Hz — often well
        above the frame rate — so the song advances faster than once per
        frame. WaveformScene ticks the host emulator at this rate so the
        scope advances the song at the same wall-clock pace as the audience's
        audio; otherwise a 1.5x-multispeed tune's voices come in on screen
        ~1.5x later than you hear them (worst for late-entering voices).

        Call after INIT (the latch is set there). Falls back to `video_hz`
        for vsync tunes (no Timer A write) and for out-of-range latches
        (a transient/garbage value, or a rate that isn't a plausible
        multispeed multiple of the frame rate). `clock_hz` is the system
        clock of the machine actually playing the tune (the U64's), not the
        tune's PSID PAL/NTSC flag — the same latch yields a different rate
        on a PAL vs NTSC machine."""
        if not self._memory.cia1_timer_a_written:
            return video_hz
        latch = self._memory.ram[CIA1.TIMER_A_LO] | (self._memory.ram[CIA1.TIMER_A_HI] << 8)
        if latch <= 0:
            return video_hz
        rate = clock_hz / (latch + 1)
        # Accept only a plausible multispeed band around the frame rate;
        # a wild latch (e.g. a tune using Timer A for something else) keeps
        # the safe vsync default rather than racing the scope off the rails.
        if video_hz * 0.5 <= rate <= video_hz * 8.0:
            return rate
        return video_hz

    def _run_routine(
        self,
        target: int,
        *,
        cap: int,
        tag: str,
        a: int = 0,
        deadline: RunDeadline | None = None,
    ) -> None:
        """JSR-equivalent: push a sentinel return address, set PC = target,
        step until PC == sentinel or the routine exhausts its budget.

        The push order matches the 6502's JSR: high byte first (higher
        stack slot), low byte second. py65's stPushWord handles this
        for us. RTS pulls back the same word and adds 1 — so pushing
        $FEFF leaves PC = $FF00 after the final RTS.

        `cap` is the emulated-cycle budget, passed explicitly by each caller
        (_INIT_CYCLE_CAP is 40x _PLAY_CYCLE_CAP, and it used to be selected by
        comparing `tag` — the log label — against "init", so a third caller
        with a descriptive tag would have silently drawn the tight PLAY
        budget). `deadline` is an optional `RunDeadline`, whose `at` is an
        absolute instant in THIS emulator's clock domain (`self._now`) — the
        budget's own clock when one was supplied, `time.monotonic` otherwise.
        Reading a different clock here than the one that produced the instant
        is not a rounding error: it makes the deadline meaningless.

        Four conditions end the routine early, and they do NOT all mean the
        same thing:

          * the cycle budget, the step budget (which is what actually bounds
            steps rather than trusting the cycle accounting — see
            _ILLEGAL_OPCODE_CYCLETIME), the wall-clock `deadline`, and an
            exception out of py65 itself all set `last_routine_capped` AND
            the sticky `any_routine_capped`. The first means "the pass just
            run does not terminate here", which is what the PLAY pre-flight
            refuses a tune on; the second means "something sampled from this
            emulator is a prefix", which is what FootprintSample.complete
            reports — including for the constructor's INIT, which no per-pass
            flag could ever report because it ran before the caller held the
            object.
          * an opcode py65 does not implement sets `saw_undecodable_opcode`
            and NOT `last_routine_capped`. Executing it would derail the
            instruction stream — py65 advances the PC by 2 regardless of the
            real instruction's length — so the pass still ends here, but the
            tune itself is fine: the undocumented opcodes are a normal 6510
            idiom and the real chip runs them. Refusing such a tune outright
            took a large share of HVSC off the air; distrusting the footprint
            it produces (FootprintSample.complete) is the proportionate answer.

        The cycle, step and wall-clock tests are re-guarded by the sentinel so
        a routine that completes on the very step that crosses a budget is
        reported as having returned normally, not as capped.
        """
        mpu = self._mpu
        mpu.sp = 0xFF
        mpu.stPushWord(_SENTINEL_PUSH)
        mpu.a = a
        mpu.x = 0
        mpu.y = 0
        mpu.pc = target & 0xFFFF
        mpu.processorCycles = 0
        step = mpu.step
        cycletime = mpu.cycletime
        ram = self._memory.ram
        sentinel = _SENTINEL_PC
        steps = 0
        self.last_routine_capped = False
        self._routine_end_cause = None
        while mpu.pc != sentinel:
            if cycletime[ram[mpu.pc]] == _ILLEGAL_OPCODE_CYCLETIME:
                self._report_undecodable_opcode(tag, ram[mpu.pc], mpu.pc)
                return
            try:
                step()
            except Exception:
                # py65 is not written against hostile input and a .sid file is
                # not trustworthy. Whatever it was, this routine did not return —
                # reported the way a blown budget is, so the pre-flight refuses
                # the tune instead of the exception unwinding past the scene's
                # ValueError-only handler.
                log.warning(
                    "sid_host_emu: %s raised out of the 6502 interpreter at PC=$%04X "
                    "— treating the pass as non-terminating",
                    tag,
                    mpu.pc,
                    exc_info=True,
                )
                self._report_capped_routine(f"the 6502 interpreter raised at PC=${mpu.pc:04X}")
                return
            steps += 1
            if mpu.pc == sentinel:
                return
            over_cap = mpu.processorCycles >= cap or steps >= cap
            # The deadline itself rather than a bool, so the arm that reports it
            # holds the value it fired on: provenance and cap travel with it.
            fired = (
                deadline
                if (
                    not over_cap
                    and deadline is not None
                    and steps % _WALL_CLOCK_CHECK_STEPS == 0
                    and self._now() >= deadline.at
                )
                else None
            )
            if over_cap or fired is not None:
                log.debug(
                    "sid_host_emu: %s budget reached at PC=$%04X (%d cycles, %d steps, "
                    "cap %d) — giving up this pass",
                    tag,
                    mpu.pc,
                    mpu.processorCycles,
                    steps,
                    cap,
                )
                # Which bound fired is known here, and the two mean different
                # things: the cap says the routine is expensive, the deadline
                # says the clock ran out — which on a shared analysis budget can
                # be an earlier candidate's doing rather than this tune's.
                if fired is None:
                    self._report_capped_routine(
                        f"it reached its cycle/step cap at PC=${mpu.pc:04X} "
                        f"({mpu.processorCycles} cycles, {steps} steps, cap {cap})"
                    )
                else:
                    self._report_capped_routine(
                        f"it ran past its wall-clock deadline at PC=${mpu.pc:04X} "
                        f"({mpu.processorCycles} cycles, {steps} steps) — "
                        f"{self._deadline_provenance(fired)}"
                    )
                return

    def _deadline_provenance(self, deadline: RunDeadline) -> str:
        """Which of the two instants `HostEmuBudget.run_deadline` takes the min
        of is the one that just fired.

        The answer is read off the deadline rather than worked out here, and
        that is the point: it was settled by the same `min` that chose the
        instant, in the budget that chose it. Reconstructing it afterwards
        needed two things this method cannot be sure of — that `cap_s` is the
        cap the instant was derived from, and that the budget it is compared
        against is the budget the instant came from. Neither holds by
        construction: `_run_routine` runs with two caps, `_INIT_DEADLINE_S`
        (1 s) and `_PLAY_DEADLINE_S` (0.05 s), and the footprint and pre-flight
        helpers take a budget as a parameter, so an emulator's own budget need
        not be the one a pass was charged to. Both misreadings are the same
        20x-wrong, wrong-direction overclaim the message exists to remove.

        Neither arm claims a budget is *absent*, only which instant won: a
        budget is threaded, never flagged, so "the budget's instant won" is all
        the code knows. `analyze_placement` threads one budget across two
        footprint runs and a walk threads one across candidates, and nothing
        distinguishes them — so the shared-budget arm says what follows *if* it
        is being shared rather than asserting that it is.

        Only the budget's own instant can have been spent by something other
        than this run, so only then is "an earlier candidate did this" even a
        possible reading. Asking whether a budget was *passed* is not the same
        question and gets it wrong in the common direction: a fresh
        `HostEmuBudget()` has ANALYSIS_BUDGET_S left, so the per-run cap is what
        wins the min, and `SidFeatureStream` builds exactly that — a private
        per-tune budget with no pool walk anywhere on its path — then surfaces
        this notice at WARNING."""
        if deadline.from_budget:
            return (
                "the deadline is what was left of the analysis budget, which was less "
                "than this run's own cap — so if that budget is being shared down a "
                "candidate walk, an earlier candidate can be what spent it"
            )
        return (
            f"the deadline is this run's own {deadline.cap_s:g}s cap rather than what was "
            "left of an analysis budget — nothing but this tune spent it"
        )

    def _report_capped_routine(self, cause: str) -> None:
        """Record that the pass just run did not terminate, and why.

        All three move together and always through here: the per-pass verdict
        the pre-flight reads, the sticky one a footprint's `complete` reads,
        and the cause `init_truncation_notice` puts in front of a user.
        Setting only the first is how a truncated INIT came back as a full
        footprint."""
        self.last_routine_capped = True
        self.any_routine_capped = True
        self._routine_end_cause = cause

    def _report_undecodable_opcode(self, tag: str, opcode: int, pc: int) -> None:
        """End the pass at an opcode py65 can't execute, and remember it.

        Warned once per emulator: every later pass stops at the same
        instruction, and the pre-flight alone runs 50 of them."""
        self.saw_undecodable_opcode = True
        self._routine_end_cause = (
            f"it stopped at undocumented opcode ${opcode:02X} at PC=${pc:04X}, "
            "which py65 cannot execute (the real 6510 can)"
        )
        if self._illegal_opcode_reported:
            return
        self._illegal_opcode_reported = True
        log.warning(
            "sid_host_emu: %s hit undocumented opcode $%02X at PC=$%04X — py65 can't "
            "execute it and would desync the instruction stream, so this pass ends "
            "here; the tune still plays on the real 6510, but its RAM footprint is "
            "only a prefix and placements derived from it are not trusted",
            tag,
            opcode,
            pc,
        )


class FootprintSample(NamedTuple):
    """A tune's 64 KB RAM footprint bitmap plus whether it can be trusted.

    `ram` is the bitmap (1 = the address was touched). `complete` is False
    when the run was cut short in ANY of the ways a run can be cut short — the
    shared budget ran out between passes, a routine hit its cycle or step cap
    or its own deadline, py65 raised, or a pass ended at an opcode py65 cannot
    execute — in which case the bitmap is a *prefix* of the tune's real
    behavior: every address it marks is genuine, but addresses the tune
    touches later are missing.

    The constructor's INIT counts, and is the worst of them: it runs before
    the caller holds the emulator, once, and everything past its cap is lost
    for every pass that follows. That is why the flag is computed from the
    emulator's sticky `any_routine_capped` rather than from what the tick loop
    happened to see.

    That distinction has to ride in the return value rather than only in a log
    line, because consumers place hardware on it: api._find_free_layout puts
    the relocated C64-side player in the largest hole the bitmap leaves —
    once it is reached, which is only when the fixed $C300/$C400 default
    fails an exact-overlap check — and _choose_display_layout picks the VIC
    bank from it. A missing late write reads as free RAM, the player MC goes
    there, and PLAY overwrites it — silence plus a crash to BASIC, which is
    the exact regression the footprint was added to prevent. The two
    consumers that place a whole tune's hardware reach these bitmaps only
    through [analyze_placement], which applies the trust decision for them;
    the per-subtune scans in waveform.py handle it themselves because their
    answer is "skip this subtune", not "widen".
    """

    ram: bytearray
    complete: bool


def _tick_until_budget(emu: SidHostEmu, ticks: int, budget: HostEmuBudget, what: str) -> bool:
    """Run up to `ticks` PLAY passes; stop early at FOOTPRINT_DEADLINE_S or at
    whatever is left of the shared `budget`, whichever comes first. Returns
    True only when the resulting bitmap is a complete sample.

    "Complete" is the AND of every way this emulator could have stopped short,
    not only the ways this loop can see: all `ticks` passes ran, no pass ended
    on an opcode py65 can't execute, and no routine on the emulator was ever
    cut off by a cycle/step cap, a deadline, or an exception — INIT included.
    INIT is the one that matters most, because it ran in the constructor and
    everything past its cap is lost for every pass that follows."""
    give_up_at = budget.deadline_for(FOOTPRINT_DEADLINE_S)
    for done in range(ticks):
        emu.tick_play(budget.run_deadline(_PLAY_DEADLINE_S))
        if done + 1 < ticks and budget.now() >= give_up_at:
            log.warning(
                "sid_host_emu: %s stopped after %d of %d PLAY passes (%.1fs left of the "
                "%.1fs analysis budget) — this tune's PLAY is far more expensive than "
                "usual; the footprint is a partial sample and won't be trusted for "
                "player placement",
                what,
                done + 1,
                ticks,
                max(budget.remaining(), 0.0),
                ANALYSIS_BUDGET_S,
            )
            return False
    return not (emu.saw_undecodable_opcode or emu.any_routine_capped)


class CatchupResult(NamedTuple):
    """What one catch-up batch managed. `passes` is how many PLAY passes ran;
    `overran` is True when the batch spent longer than the caller allowed it —
    which, since a batch always runs at least one pass, means one PLAY pass on
    its own costs more than the caller's whole time bound.

    `overran` rides in the return value because that case is invisible in
    `passes` alone: a batch asked for exactly one pass comes back "complete"
    while having blown the bound by any margin at all. A caller that sees it is
    running its poll thread at a duty cycle it did not choose."""

    passes: int
    overran: bool


# How long a poll thread may take to work off a backlog before it is lag worth
# reporting. Every tune starts one: the chip plays before the thread is up.
CATCHUP_GRACE_S = 1.0


def backlog_outlasts_grace(
    batch: CatchupResult, backlog: int, *, tick_dt_s: float, wakeup_s: float
) -> bool:
    """Whether `backlog` ticks still owed after `batch` would take more than
    CATCHUP_GRACE_S to clear, at one such batch every `wakeup_s`: the batch's
    own run time plus the period the thread sleeps after it."""
    gained_s = batch.passes * tick_dt_s - wakeup_s
    if gained_s <= 0:
        return True
    return backlog * tick_dt_s / gained_s * wakeup_s > CATCHUP_GRACE_S


def run_catchup_passes(
    emu: SidHostEmu, on_tick: Callable[[], None], *, ticks: int, seconds: float
) -> CatchupResult:
    """Run up to `ticks` PLAY passes, calling `on_tick` after each, and stop
    once `seconds` of host wall clock have gone by.

    Shared by the two threads that advance a host emulator to wall-clock —
    WaveformScene._poll_regs and SidFeatureStream._poll_loop — because both
    used to bound the burst by tick count alone, and the tune sets what a tick
    costs: a PLAY that stays legally inside _PLAY_CYCLE_CAP measured 15.8 ms,
    turning a 120-tick batch into 1.9 s on a thread whose period is 1/60 s.
    The tune sets the rate the batch is sized against as well (play_rate_hz
    honors a CIA #1 Timer A latch up to 8x the video rate, written from PLAY),
    so without a time bound the thread could never catch up and simply pegged a
    core for the scene's whole duration. A caller that gets back fewer passes
    than it asked for is running behind the audio, and should say so once if
    [backlog_outlasts_grace].

    One PLAY pass is indivisible here — the pass is not given a deadline of its
    own, because truncating it would leave the $D4xx shadow holding half a
    frame's writes and the scope would show that (see _PLAY_DEADLINE_S). So
    `seconds` cannot bound a batch below the cost of a single pass, and a tune
    that writes CIA #1 Timer A for 400 Hz sets both sides of that comparison:
    2.5 ms of poll period against a 10 ms pass ran the thread back to back for
    the scene's whole duration. What keeps the bound binding is the caller
    sizing its period against a measured pass cost — [sustainable_poll_period_s]
    — and `overran` is how this function says the sizing was wrong anyway."""
    stop_at = time.monotonic() + seconds
    for done in range(ticks):
        emu.tick_play()
        on_tick()
        if time.monotonic() < stop_at:
            continue
        # Running out on the FIRST pass is the case no smaller batch could have
        # avoided: the bound is smaller than one indivisible unit of work.
        return CatchupResult(done + 1, overran=done == 0)
    return CatchupResult(ticks, overran=False)


def detect_play_rate_hz(
    probe: SidHostEmu,
    *,
    video_hz: float,
    clock_hz: float,
    budget: HostEmuBudget,
    ticks: int = RATE_PROBE_TICKS,
) -> tuple[float, float | None]:
    """Return ``(rate_hz, pass_cost_s)`` for the tune loaded into `probe`.

    `probe` must be a THROWAWAY emulator, because this runs PLAY passes on it:
    a caller that handed over its live one would lose the song position its
    wall-clock catch-up owns. Shared by `WaveformScene` and
    `SidFeatureStream`, which each carried a line-for-line copy of the loop.

    `pass_cost_s` is what one PLAY pass of this tune measured on this host —
    the number [sustainable_poll_period_s] floors the poll period against — or
    ``None`` when no pass was timed at all.

    A pass is timed *before* the rate is consulted, and that order is the whole
    point. Consulting the rate first meant a tune that programs Timer A from
    INIT — where the rate is known the moment INIT returns — left the loop
    having timed nothing and reported a cost of 0.0, which the sizing function
    read as "no measurement, don't clamp". The floor was therefore skipped on
    exactly the tunes it exists for: a 399.3 Hz CIA-timed tune measured here
    kept its 2.50 ms poll period against a pass it had never priced.
    `run_catchup_passes` runs its pass before consulting its clock for the same
    reason.

    The budget is consulted before each pass but does not bound the pass
    itself, and that is deliberate: the pass here has to cost what the pass on
    the render path will cost, and the render path's ``tick_play()`` gets no
    deadline. A deadlined probe pass is a *censored* measurement, and censored
    in the one direction that matters: whatever a pass really costs above
    ``_PLAY_DEADLINE_S``, it is priced at ``_PLAY_DEADLINE_S`` and no more.
    [sustainable_poll_period_s] then sizes the poll period off the truncation
    rather than off the pass, so the period it settles on can be shorter than
    the pass the render path really runs — the back-to-back GIL starvation the
    floor exists to prevent, reached through the floor. [describe_pass_cost]
    meanwhile names the truncation as a measurement, which is the whole thing
    the ``None`` reading was added to stop. No number is put on the overshoot
    on purpose: it is exactly the part a deadlined probe cannot see.

    What bounds one pass is the *step* cap in `_run_routine`, not the cycle cap
    and not a clock: a PLAY that spins on a raster forever measures 7.1 ms
    undeadlined, because 50 k steps is what binds. What bounds the loop is the
    ``budget.expired()`` check above — an expensive pass ends the probe after
    it, rather than being cut off inside it.

    ``None`` means only what it says: no pass was timed. That happens when the
    budget is already spent, or when `ticks` is non-positive; it is a distinct
    value rather than another 0.0 because the two readings must not be
    confused. A pass nobody timed is charged the worst a legal one can cost,
    while a pass measured at 0.0 really was that quick.
    """
    rate = probe.play_rate_hz(video_hz, clock_hz)
    passes = 0
    spent = 0.0
    for _ in range(ticks):
        if budget.expired():
            break  # too expensive to emulate; the vsync default stands
        started = time.monotonic()
        probe.tick_play()
        spent += time.monotonic() - started
        passes += 1
        rate = probe.play_rate_hz(video_hz, clock_hz)
        if abs(rate - video_hz) > 0.5:
            break  # multispeed Timer A latch seen — rate is known
    return float(rate), (spent / passes if passes else None)


def describe_pass_cost(pass_cost_s: float | None) -> str:
    """How a poll-period warning should name what the period was sized against.

    Both catch-up threads warn in the same shape and must not describe an
    assumed cost as a measured one — the whole point of the ``None`` reading is
    that nobody timed anything."""
    if pass_cost_s is None:
        return (
            "no PLAY pass was ever timed for this tune, so it is charged the "
            f"{UNMEASURED_PASS_COST_S * 1000.0:.1f} ms a legal pass can cost at worst"
        )
    return f"one PLAY pass costs {pass_cost_s * 1000.0:.1f} ms"


def sustainable_poll_period_s(
    tick_dt_s: float, pass_cost_s: float | None, fraction: float
) -> float:
    """The shortest poll period a catch-up thread may use: the tune's own PLAY
    period, floored so one measured PLAY pass fits inside `fraction` of it.

    The poll thread sleeps a fixed period *after* each wakeup, so its duty
    cycle is work / (work + period). Ticking at the tune's real rate is only
    affordable while a pass costs less than that rate allows; past there the
    thread runs continuously and — under the GIL — takes the render thread's
    time with it. Slowing the wakeups is the degradation that stays visible
    (the scope falls behind the audio, and the caller says so once) instead of
    the one that does not (a saturated core).

    `tick_dt_s` stays the per-PLAY-tick song time the caller advances envelopes
    by; only the wakeup period is stretched. Keeping those two the same number
    is what conflated "how fast the song advances" with "how often we wake".

    A `pass_cost_s` of ``None`` means the probe never timed a pass — because
    the tune's analysis budget was already gone, or because it was asked for no
    passes at all — so it is charged UNMEASURED_PASS_COST_S, the worst a legal
    pass can cost, rather than nothing. A measured 0.0 is different and stays
    free: a pass too quick for the host clock to resolve needs no floor. The
    two used to be one value, and the expensive reading was the one that got
    lost."""
    if fraction <= 0.0:
        return tick_dt_s
    if pass_cost_s is None:
        pass_cost_s = UNMEASURED_PASS_COST_S
    if pass_cost_s <= 0.0:
        return tick_dt_s
    return max(tick_dt_s, pass_cost_s / fraction)


def ram_write_footprint(
    sid_bytes: bytes,
    song: int = 0,
    ticks: int = FOOTPRINT_TICKS,
    budget: HostEmuBudget | None = None,
) -> FootprintSample:
    """Run a tune's INIT + `ticks` PLAY passes on a throwaway host emulator
    and return a 64 KB bitmap (1 = the tune wrote this RAM address at least
    once) plus whether the sample completed.

    Used to place the relocated C64-side SID player in RAM the tune
    demonstrably never touches: tunes like Beat_Dis use the page just past
    their payload as scratch, so the old "player goes right after the
    payload" heuristic put the player MC where PLAY would overwrite it
    (silent + crash to BASIC). See api._find_free_layout for the consumer.
    The player MC must survive INIT too, so this is the full INIT+PLAY
    *write* footprint; the *display*-bank choice uses a stricter
    read+write view — see [ram_play_access_footprint].

    Even a complete footprint is a sample over `ticks` passes, not a proof of
    total RAM usage. api._find_free_layout pairs it with a largest-hole
    preference for margin against patterns a short sample doesn't reach — but
    only when it is reached: api._choose_player_layout tries the fixed
    $C300/$C400 layout first and takes it on a bare non-overlap check. See
    [analyze_placement] for what that means for a sample that came back a
    prefix.
    Pass `budget` to charge this run against the tune's whole analysis rather
    than let it draw a fresh FOOTPRINT_DEADLINE_S; a caller that runs exactly
    one footprint can leave it None and get its own.
    """
    if budget is None:
        budget = HostEmuBudget()
    emu = SidHostEmu(sid_bytes, song=song, track_footprint=True, budget=budget)
    footprint = emu._memory.footprint
    assert footprint is not None  # track_footprint=True guarantees it
    complete = _tick_until_budget(emu, ticks, budget, "write footprint")
    return FootprintSample(footprint, complete)


def ram_play_access_footprint(
    sid_bytes: bytes,
    song: int = 0,
    ticks: int = FOOTPRINT_TICKS,
    budget: HostEmuBudget | None = None,
) -> FootprintSample:
    """Run a tune's INIT + `ticks` PLAY passes and return a 64 KB bitmap of
    every address the tune *read or wrote during PLAY* (1 = accessed), plus
    whether the sample completed.

    This is the right footprint for the *display*-bank choice. The waveform
    bitmap is painted once after INIT and refreshed every frame, so a region
    the tune only scratches at INIT is harmless — we paint over it and PLAY
    never touches it again. But a region PLAY *reads* every frame is live
    data we must not clobber: Galway's Times of Lore copies per-song data
    into VIC bank 2's $B400 at INIT and reads it back from there on every
    PLAY. A write-only footprint misses that read (the earlier `play_only`
    write footprint did, and the display then clobbered the song data → no
    audio, garbled screen). Tracking PLAY-phase reads as well as writes —
    and excluding the one-time INIT pass — catches exactly the regions that
    would fight a live bitmap. See WaveformScene.setup + _choose_display_layout.

    Like [ram_write_footprint] this is a sample over `ticks` passes, not a
    proof; _choose_display_layout pairs it with the payload extent. `budget`
    behaves the same way it does there.
    """
    if budget is None:
        budget = HostEmuBudget()
    emu = SidHostEmu(sid_bytes, song=song, track_access=True, budget=budget)
    access = emu._memory.access
    assert access is not None  # track_access=True guarantees it
    # INIT already ran in __init__; drop its accesses so only the PLAY passes
    # below are recorded — INIT-only scratch is paintable.
    access[:] = bytes(len(access))
    complete = _tick_until_budget(emu, ticks, budget, "PLAY access footprint")
    return FootprintSample(access, complete)


# PLAY pre-flight pass count. When EVERY pass bails at the cycle cap instead of
# returning in the usual ~1-2k cycles, the tune spins on a raster/IRQ this
# pure-Python 6502 never provides — and would hang the C64-side player too: its
# `SEI; JSR init` sits with IRQs masked, so the kernal IRQ never fires, $028D
# stops updating, and the machine goes dead and silent. 50 passes is ~1 s of
# PLAY at 50 Hz, and adds only ~5 ms for a healthy tune.
PREFLIGHT_TICKS = 50


def play_preflight_failure(
    emu: SidHostEmu, ticks: int = PREFLIGHT_TICKS, budget: HostEmuBudget | None = None
) -> str | None:
    """Return None when `emu`'s PLAY completes within its budget on at least
    one of `ticks` passes; otherwise a one-line reason the caller can put in
    front of a user.

    The reason is returned rather than a bare False because the two ways to
    fail are not the same fact and the caller's message has to say which. EVERY
    pass bailing means a raster/IRQ-spinning tune that would dead-machine the
    C64-side player. Running out of `budget` before any pass terminated means
    we never found out — a different sentence entirely, and reporting it as the
    first is the "error message blaming a raster spin that was not happening"
    this gate has already been wrong about once. Both refuse the tune: an
    un-pre-flighted PLAY that does hang leaves a machine needing a physical
    reset, while refusing costs one scene while the playlist advances.

    The healthy verdict reads `last_routine_capped` and nothing else, and that
    is the whole classifier: a pass that ends any other way — including one
    that stops at an undocumented opcode — counts as terminating, so the tune
    is accepted. It has to be that way round. LAX/SAX/SLO in PLAY is a normal
    hand-rolled-player idiom that the U64's real 6510 executes; gating on "py65
    could run every instruction" refused a large share of HVSC at scene setup.
    What such a tune loses is the trust placed in its RAM footprint, not the
    ability to play — see FootprintSample.

    The rule lives here so its two callers can't drift: `sid_play_preflight`
    builds a throwaway emulator for SidFileAudioSource, and WaveformScene runs
    it against the live `_host_emu` it is about to render from. Both leave the
    emulator advanced by however many passes it took to reach the verdict.

    `budget` bounds the passes in seconds as well as in count. Without it the
    only bound was the per-pass cycle/step cap, and 50 of those measured 0.6 s
    per candidate — re-paid for every candidate in a pool walk."""
    for done in range(ticks):
        if budget is not None and budget.expired():
            return (
                f"PLAY could not be pre-flighted within the {ANALYSIS_BUDGET_S:.0f}s host "
                f"analysis budget — {done} of {ticks} passes ran and none of them "
                f"returned, so whether it would hang the C64-side player is unknown"
            )
        emu.tick_play(None if budget is None else budget.run_deadline(_PLAY_DEADLINE_S))
        if not emu.last_routine_capped:
            return None
    return (
        f"PLAY never completes within the host emulator's budget over {ticks} passes "
        f"— the tune spins on a raster/IRQ the player environment doesn't provide; "
        f"it would hang the C64-side player (silent + unresponsive)"
    )


def init_truncation_notice(emu: SidHostEmu) -> str | None:
    """One line for a caller that is about to *render* from `emu`, when its
    INIT did not run to completion; None when it did.

    Reads `emu.init_truncation`, which the constructor froze from the INIT's
    own ending. Not `any_routine_capped`: that flag is sticky across PLAY
    passes, so it stops meaning "the INIT" the moment the caller ticks, and it
    is not set at all when a routine ends on an undocumented opcode — which is
    the most common way an INIT stops short here, since LAX/SAX/SLO are a
    normal hand-rolled-player idiom. A capped-flag reading was silent on
    exactly that case.

    This is deliberately not a refusal, and it is not the footprint's
    `complete` flag either. The two whole-tune placement consumers already
    distrust a prefix, and the pre-flight already refuses a PLAY that never
    terminates. What neither covers is the emulator the scene then renders
    *from*: an INIT stopped at `_INIT_CYCLE_CAP`, at the shared analysis
    budget, or at an opcode py65 will not execute leaves that emulator holding
    a register state that is a prefix of what the tune sets up — and nothing
    above DEBUG said so, so a scope drawing the wrong waveform or reactive
    visuals keyed off the wrong registers looked like a tune that simply
    sounds that way. Refusing instead would take every such tune off the air
    for a fault that is usually cosmetic, so the caller says it out loud and
    plays on.

    The detected PLAY rate is named as *possibly* affected rather than as
    affected. `detect_play_rate_hz` runs its own throwaway emulator, and in
    WaveformScene that one gets a fresh budget while the scene's may be on a
    spent pool-walk budget — so the two can truncate independently, and this
    notice only ever knows about the one it was handed.
    """
    if emu.init_truncation is None:
        return None
    return (
        f"INIT did not run to completion — {emu.init_truncation}. The register "
        "state rendered from here is a prefix of what the tune really sets up, "
        "and the detected PLAY rate may be too: an INIT that never reached the "
        "tune's CIA #1 Timer A write leaves it at the video rate"
    )


def sid_play_preflight(
    sid_bytes: bytes,
    song: int = 0,
    ticks: int = PREFLIGHT_TICKS,
    budget: HostEmuBudget | None = None,
) -> str | None:
    """Construct-and-check wrapper around [play_preflight_failure] for callers
    that don't already hold an emulator (SidFileAudioSource) — see
    PREFLIGHT_TICKS. Returns None when the tune passes, else the reason.
    INIT already ran in __init__, under `budget` when one is given."""
    return play_preflight_failure(SidHostEmu(sid_bytes, song=song, budget=budget), ticks, budget)


class PlacementFootprints(NamedTuple):
    """Everything one tune's analysis licenses a caller to place hardware from.

    `avoid` is the RAM the relocated player MC must clear; `display` is the
    view the VIC bank is chosen from; `play_bank` is the $01 value to use
    around JSR play, or None to let run_sid_player's address heuristic decide.

    The point of the type is that there is no way to reach a raw bitmap
    without the trust decision having already been made. `complete` used to
    ride back on two separate FootprintSample values that three call sites
    each had to remember to consult, and two of them did not: they logged the
    warning and then handed the prefix to api._find_free_layout and
    _choose_display_layout anyway. `trusted` is reported for the log line, not
    for a decision the caller still has to make."""

    avoid: bytearray
    display: bytearray
    play_bank: int | None
    trusted: bool


def _union_of(first: bytes | bytearray, second: bytes | bytearray) -> bytearray:
    """Elementwise OR of two 64 KB bitmaps. Pure Python on purpose — see the
    note on _play_bank_for_footprints; it runs once, on the untrusted path."""
    return bytearray(a | b for a, b in zip(first, second, strict=True))


def analyze_placement(
    sid_bytes: bytes, *, song: int, budget: HostEmuBudget, what: str
) -> PlacementFootprints:
    """Footprint one tune both ways and return the placement inputs, already
    made safe for a sample that came back a prefix.

    A prefix has to make a placement MORE conservative, never less. Every
    address a truncated run marks is genuine; what is missing is the tail, and
    a missing late write reads as free RAM — the player MC goes there, PLAY
    overwrites it, and the tune is silent with a crash to BASIC, which is the
    regression the footprint was added to prevent. So on an untrusted sample:

      * both views widen to the union of everything the tune was observed to
        touch at all, INIT writes included. Normally the display view excludes
        INIT-only scratch because the bitmap is painted after INIT and may
        cover it; giving that concession up uses observed data rather than
        guesswork.
      * `play_bank` is dropped to None. Deriving $36 (BASIC out) from a prefix
        means reading an intersection that the missing tail could have created
        or destroyed either way; None is the pre-existing, correct-by-default
        address heuristic.

    **The widening does not close the class, and this is the load-bearing
    caveat.** It is near-inert for the cause that is common. Both runs execute
    the same 6502 code with the same tick count, so an undocumented opcode
    truncates BOTH at the identical instruction: the union adds only the
    read-versus-write difference between two samples that stopped in the same
    place. Measured on a PSID whose PLAY is
    ``LDA #$AA / STA $2000 / LAX $3000 / STA $4000 / RTS``, loaded at $0820
    behind a one-byte INIT — both samples incomplete, ``avoid[$4000] == 0``
    for a write PLAY makes on every frame, and the only bytes the two views
    differ at are ``$0821-$0825``: the LDA and the STA that actually executed,
    fetched as reads. What the union contributes on this tune is the traced
    prefix's own code bytes and nothing else; a PLAY that reads a table would
    contribute that read too, and still nothing past the cut. A tune with a
    LAX in PLAY can still get the player MC placed in RAM its untraced tail
    writes, which is the exact regression the footprint exists to prevent.
    What the widening genuinely buys is the *nondeterministic* truncation
    cause — the wall-clock deadline, where the two runs can stop at different
    points and the union really does carry information neither sample has
    alone.

    So the trust flag is not what protects the placement in the common case,
    and neither — reliably — is anything else. api._find_free_layout does
    supply a real margin: it excludes the payload extent and prefers the
    LARGEST free hole, which is the same margin that stands between a
    finite-but-complete sample and an unreached write pattern (a trusted sample
    is a sample too). But it is on the *relocation* path only.
    api._choose_player_layout tries the fixed historical $C300/$C400 layout
    first and reaches _find_free_layout only when _layout_fits rejects it.
    _layout_fits does enforce real constraints — the $0820-$D000 bounds, the
    $C000-$C2FF audio-handler region, non-overlap with the payload extent,
    non-overlap between the player and its stub, and the `avoid` bitmap
    itself — but the bitmap test is `any(avoid[base:end])`: exact overlap
    against a byte already marked occupied, with no hole preference and no
    margin of any kind. That is the whole difference, because a byte the
    sample never reached is a byte that test reads as free. A tune truncated
    by a LAX in PLAY whose untraced tail writes $C300-$C3FF therefore leaves
    those bytes clear in the bitmap, the default layout is accepted, and the
    player MC goes exactly where PLAY overwrites it. The display side is the
    same shape: waveform._choose_display_layout gets the payload extent, not a
    largest-hole preference.

    And if the widened bitmaps leave no room at all, the callers' existing
    ValueError paths abort the scene and the playlist advances — the
    fail-closed end, reached by the code that already handles "no free VIC
    bank" rather than a second refusal written beside it.

    Refusing every untrusted tune outright is the alternative, and choosing it
    is a product decision rather than a correctness one: an undocumented opcode
    anywhere in PLAY makes a sample a prefix, that is a normal hand-rolled-player
    idiom, and refusing on it takes a large share of HVSC off the air — see
    play_preflight_failure, which had to be talked out of the same gate.
    """
    write_sample = ram_write_footprint(sid_bytes, song=song, budget=budget)
    access_sample = ram_play_access_footprint(sid_bytes, song=song, budget=budget)
    trusted = write_sample.complete and access_sample.complete
    if trusted:
        return PlacementFootprints(
            avoid=write_sample.ram,
            display=access_sample.ram,
            play_bank=_play_bank_for_footprints(write_sample.ram, access_sample.ram),
            trusted=True,
        )
    union = _union_of(write_sample.ram, access_sample.ram)
    log.warning(
        "sid_host_emu: %s was only partially footprinted (%.1fs analysis budget) — "
        "the player's RAM slot and the display bank are being placed from the union "
        "of everything this tune was seen to touch, and its PLAY $01 bank falls back "
        "to the address heuristic; the scene aborts if that leaves nothing free",
        what,
        ANALYSIS_BUDGET_S,
    )
    # Two bitmaps, not one shared object: `avoid` and `display` are advertised
    # as independent views and both callers mark reservations into them, so a
    # shared bytearray would let an in-place mark on one rewrite the other.
    return PlacementFootprints(avoid=union, display=bytearray(union), play_bank=None, trusted=False)
