"""Client for the Ultimate 64.

Two transports, used for orthogonal sets of operations:

  * **Socket DMA** ([socket_dma.py](socket_dma.py)) on TCP port 64 carries
    every memory write — `write_memory`, `write_memory_file`, `write_regs`,
    `write_region` — and every PRG kick (`run_basic_clear_loop`,
    `run_sid_player`, `.prg` launches) via DMARUN.
  * **REST** (`requests.Session`) on port 80 carries everything DMA can't:
    `read_memory` (GET), `reset` (PUT), `.crt` launches (POST
    /v1/runners:run_crt), and the startup `probe` (GET / and GET
    /v1/version).

The two transports run independently and share one thing: the device's
network password, which the firmware checks on both. DMA presents it in
AUTHENTICATE and REST in an ``X-Password`` header on every request.

`flush()` synchronizes the DMA pipeline against subsequent REST calls (e.g. before
`reset` or `run_sid_player`) by issuing a trailing DMA IDENTIFY round-trip;
by the FIFO guarantee of the U64's per-connection command loop, the IDENTIFY
reply lands only after every prior DMAWRITE has executed.

`run_sid_player` avoids `/v1/runners:sidplay` because that endpoint takes over
HDMI with the firmware's own SID-player UI. Instead the payload + a small 6502
player are DMA'd into C64 RAM and a BASIC SYS stub is run via DMARUN.

See docs/architecture/hardware-io.md#apipy--ultimate64api--socket_dmapy--socketdmaclient.
"""

from __future__ import annotations

import logging
import os
import time
from abc import abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, NamedTuple
from urllib.parse import quote, urlparse

import requests

from c64cast._json import decode_json
from c64cast._wire_log import LogThrottle

from . import machine_input
from .backend import (
    EMUSID_MIXER_CATEGORY,
    SID_CONFIG_CATEGORIES,
    SYSTEM_MODE_CATEGORY,
    ULTIMATE_64_HALT_CYCLES_PER_BYTE,
    ULTIMATE_64_LINK_COST,
    ULTIMATE_64_LINK_LIMITS,
    ULTIMATE_64_MK1_PRODUCTS,
    ULTIMATE_64_MK1_SAMPLER_FETCH_TICKS,
    ULTIMATE_64_SAMPLER_FETCH_TICKS,
    ULTIMATE_II_PLUS_LINK_COST,
    ULTIMATE_II_PLUS_LINK_LIMITS,
    ULTIMATE_II_PLUS_SAMPLER_FETCH_TICKS,
    ULTIMATE_PROFILE,
    BackendCapabilityError,
    BackendSetupError,
    BufferedWriteBackend,
    HardwareProfile,
    printable_device_text,
    read_program_file,
)
from .c64 import (
    CIA1,
    CPU,
    KERNAL,
    ROM,
    U64_API,
    VECTORS,
    actual_rate_for_latch,
    cia1_latch_for_rate,
    frame_rate,
    kernal_cia1_latch,
)
from .menu_screen import MenuScreen, decode_menu_screen
from .socket_dma import (
    DEFAULT_PORT,
    CommandsMayBeLostError,
    InvalidPasswordError,
    SocketDMAClient,
    SocketDMAError,
    encode_password,
)
from .vic_stream import VicStreamReceiver

__all__ = [
    "Ultimate64API",
    "RestAuthError",
    "InvalidPasswordError",
    "SocketDMAError",
    "ParsedPsid",
    "parse_psid_for_player",
]

log = logging.getLogger(__name__)

# Tokenized BASIC for `10 PRINT CHR$(147) : 20 GOTO 20` as a PRG file
# (2-byte load address $0801 prefix, then linked-list of BASIC lines,
# terminated by 00 00). PRINT=$99, CHR$=$C7, GOTO=$89.
BASIC_CLEAR_LOOP_PRG = bytes(
    [
        0x01,
        0x08,  # load address $0801
        0x0D,
        0x08,  # line 10 next-line ptr = $080D
        0x0A,
        0x00,  # line number 10
        0x99,  # PRINT
        0xC7,  # CHR$
        0x28,
        0x31,
        0x34,
        0x37,
        0x29,  # (147)
        0x00,  # end of line
        0x16,
        0x08,  # line 20 next-line ptr = $0816
        0x14,
        0x00,  # line number 20
        0x89,  # GOTO
        0x20,
        0x32,
        0x30,  # " 20"
        0x00,  # end of line
        0x00,
        0x00,  # end of program
    ]
)

# C64-side SID player. Default base $C300 (just past $C000-$C2FF: big_text
# at $C000-$C01F, then audio_handlers.py's NMI DAC + REU pump handlers); per-tune
# relocated by [_choose_player_layout] when the SID payload would overlap
# the default. 73 bytes; the IRQ handler entry sits at base +
# SID_PLAYER_IRQ_HANDLER_OFFSET.
#
# CPU-port ($01) banking is PER-CALL, mirroring the U64's own SID player
# (firmware software/6502/sidcrt/player.asm): the player RESTS at $37
# (BASIC + KERNAL + I/O all mapped) and switches the bank TRANSIENTLY around
# each routine call, restoring $37 immediately after:
#   init: LDA #initBank / STA $01 / JSR init / LDA #$37 / STA $01
#   play: LDA #playBank / STA $01 / JSR play / LDA #$37 / STA $01  (per IRQ)
# initBank (slot _SID_PATCH_INITBANK) and playBank (slot _SID_PATCH_PLAYBANK)
# are computed by [_init_bank_for]/[_play_bank_for] via the getBank rule
# ($Dx→$34, ≥$E0→$35, ≥$A0→$36, else $37): init from the load-END page, play
# from the play-address page. Do not collapse this to one $01 set at startup:
# the $36/$37 choice for the "data under ROM, entry points in RAM" class is
# undecidable offline (Election needs $37, Sunday_Night needs $36). See
# docs/architecture/sid.md#sid-player-prg--6502-player-relocation-and-per-call-banking.
#
# IRQ handler shape: `JSR play` then a tick divider — every N ticks the
# handler chains to the kernal IRQ tail at $EA31 (SCNKEY / UDTIM / cursor
# blink); the other N-1 ticks take a lean exit (`LDA $DC0D` to ack CIA #1,
# then `JMP $EA81` for the kernal's register-restore RTI). Without the
# divider, fast-PLAY tunes (Wizball at ~151 Hz; anything whose INIT
# reprograms CIA #1 Timer A below ~$3000) run SCNKEY + UDTIM + blink on
# every tick and waste 20-30% of CPU on kernal overhead, audibly distorting
# the player. N is patched in live by [_SidPlayerMixin._tune_play_divider]
# after INIT settles; the template seeds N=1, chaining on every tick until
# the host has measured the actual PLAY rate.
#
# After installing the IRQ vector the main thread spins in a tight `JMP *`
# rather than RTSing back to BASIC: many SID INITs clobber zero-page
# locations BASIC depends on (text pointers, evaluator state), so returning
# to BASIC's `GOTO 20` loop triggers a syntax / illegal-quantity error
# visible on screen. The kernal's CIA #1 Timer A IRQ keeps firing under the
# spin, so PLAY runs at IRQ time and `$028D` keeps updating for the keyboard
# poller (every N-th tick).
SID_PLAYER_MC_ADDR = 0xC300

# Offsets within the player MC of the address-bearing instructions and state
# bytes other code points at. Address slots are player_base + the offset.
#  * IRQ_HANDLER  — target of $0314/15 (start of `JSR play / divider / ...`)
#  * SPIN         — JMP <spin> own operand, so the CPU loops on the JMP
#  * COUNTER      — 1-byte live tick counter, decremented in the IRQ
#  * DIVIDER      — the LDA #N immediate inside the reload sequence;
#                   _tune_play_divider patches this byte in place
#  * PLAY_CALL    — opcode of the JSR play; set_sid_play_enabled swaps it
SID_PLAYER_IRQ_HANDLER_OFFSET = 42
SID_PLAYER_PLAY_CALL_OFFSET = 46
SID_PLAYER_SPIN_OFFSET = 39
SID_PLAYER_COUNTER_OFFSET = 72
SID_PLAYER_DIVIDER_OFFSET = 59

# Both take a 16-bit operand, so swapping one for the other leaves the bytes
# after it decoding the same.
_OP_JSR = 0x20
_OP_BIT_ABS = 0x2C

# Patch offsets into the player MC template. Three flavors:
#  * Per-tune operands (song / init / play) — filled from ParsedPsid.
#  * Internal references (irq / spin / counter address) — filled from the
#    chosen layout's player_base + the OFFSET constants above.
#  * Tick divider N — seeded to 1 in the template; live-patched by
#    [_SidPlayerMixin._tune_play_divider] after INIT.
# Bytes start at 0x00 (or 0x01 for the divider seed + counter) in the
# template so an unpatched address operand is obviously broken on use.
_SID_PATCH_INITBANK = 2  # LDA #<initBank> $01 value around JSR init
#              (see [_init_bank_for])
_SID_PATCH_SONG = 6  # LDA #song-1
_SID_PATCH_INIT_LO = 12  # JSR init operand low
_SID_PATCH_INIT_HI = 13  # JSR init operand high
_SID_PATCH_CTR_INIT_LO = 26  # STA counter (init seed) operand low
_SID_PATCH_CTR_INIT_HI = 27  # STA counter (init seed) operand high
_SID_PATCH_IRQ_LO = 29  # LDA #<irq_handler  (immediate operand)
_SID_PATCH_IRQ_HI = 34  # LDA #>irq_handler  (immediate operand)
_SID_PATCH_SPIN_LO = 40  # JMP <spin> operand low
_SID_PATCH_SPIN_HI = 41  # JMP <spin> operand high
_SID_PATCH_PLAYBANK = 43  # LDA #<playBank> $01 value around JSR play
#              (see [_play_bank_for])
_SID_PATCH_PLAY_LO = 47  # JSR play operand low  (inside IRQ handler)
_SID_PATCH_PLAY_HI = 48  # JSR play operand high
_SID_PATCH_CTR_DEC_LO = 54  # DEC counter operand low
_SID_PATCH_CTR_DEC_HI = 55  # DEC counter operand high
_SID_PATCH_DIVIDER = 59  # LDA #N immediate operand (live-patched)
_SID_PATCH_CTR_RELOAD_LO = 61  # STA counter (reload) operand low
_SID_PATCH_CTR_RELOAD_HI = 62  # STA counter (reload) operand high
#
# The `LDA #$0F / STA $D418` after JSR init restores the SID master volume
# nibble, which PSID INITs conventionally leave alone (assuming the host set
# it) and some write to zero. Without it a prior audio.stop() that zeroed
# $D418 leaves PLAY writing voice registers into a muted chip. It runs after
# INIT returns so an INIT write cannot wipe it, and before the IRQ install,
# still under the entry SEI, so no kernal IRQ can fire mid-restore.
SID_PLAYER_MC_TEMPLATE = bytes(
    [
        # --- init (offsets 0-41) -------------------------------------------
        0x78,  # 00  SEI
        0xA9,
        0x37,  # 01  LDA #<initBank>  (CPU port $01 around
        #               JSR init; $37 default, $36
        #               under BASIC ROM — patched
        #               by _init_bank_for)
        0x85,
        0x01,  # 03  STA $01   (transient bank so JSR init
        #               reaches the tune's RAM)
        0xA9,
        0x00,  # 05  LDA #song-1            (patched)
        0xA2,
        0x00,  # 07  LDX #$00
        0xA0,
        0x00,  # 09  LDY #$00
        0x20,
        0x00,
        0x00,  # 11  JSR init_addr          (patched)
        0xA9,
        0x37,  # 14  LDA #$37   (restore the resting bank:
        #               BASIC+KERNAL+I/O mapped, the
        #               environment tunes assume
        #               between calls)
        0x85,
        0x01,  # 16  STA $01
        0xA9,
        0x0F,  # 18  LDA #$0F   (master volume max)
        0x8D,
        0x18,
        0xD4,  # 20  STA $D418
        0xA9,
        0x01,  # 23  LDA #$01   (seed counter = 1 so the
        #               first IRQ chains + reloads
        #               with whatever N the host
        #               has patched by then)
        0x8D,
        0x00,
        0x00,  # 25  STA counter            (patched)
        0xA9,
        0x00,  # 28  LDA #<irq_handler      (patched)
        0x8D,
        0x14,
        0x03,  # 30  STA $0314
        0xA9,
        0x00,  # 33  LDA #>irq_handler      (patched)
        0x8D,
        0x15,
        0x03,  # 35  STA $0315
        0x58,  # 38  CLI
        0x4C,
        0x00,
        0x00,  # 39  JMP <spin>             (patched —
        #               points at itself; don't
        #               return to corrupted BASIC)
        # --- IRQ handler entry @ offset 42 -------------------------------
        0xA9,
        0x37,  # 42  LDA #<playBank>  (CPU port $01 around
        #               JSR play — patched by
        #               _play_bank_for)
        0x85,
        0x01,  # 44  STA $01
        0x20,
        0x00,
        0x00,  # 46  JSR play_addr          (patched)
        0xA9,
        0x37,  # 49  LDA #$37   (restore resting bank after
        #               play, before the kernal tail)
        0x85,
        0x01,  # 51  STA $01
        0xCE,
        0x00,
        0x00,  # 53  DEC counter            (patched)
        0xD0,
        0x08,  # 56  BNE lean_exit (+8 -> offset 66)
        0xA9,
        0x01,  # 58  LDA #N   (divider, live-patched by
        #              _tune_play_divider; seeded
        #              to 1 = chain every tick
        #              until measured)
        0x8D,
        0x00,
        0x00,  # 60  STA counter            (patched)
        0x4C,
        0x31,
        0xEA,  # 63  JMP $EA31  (kernal IRQ tail:
        #              SCNKEY + UDTIM + blink)
        # --- lean exit @ offset 66 ----------------------------------------
        0xAD,
        0x0D,
        0xDC,  # 66  LDA $DC0D  (ack CIA #1 IRQ — read
        #              clears the flag; skipping it
        #              would re-fire immediately)
        0x4C,
        0x81,
        0xEA,  # 69  JMP $EA81  (kernal register
        #              restore + RTI)
        # --- counter byte @ offset 72 -------------------------------------
        0x01,  # 72  counter (live: decremented per IRQ;
        #     reloaded to N on underflow)
    ]
)

# SHIFT-driven subtune cycling. Default base $C400 (clean page boundary
# past the player MC at $C300-$C348, with headroom for both regions to
# grow); per-tune relocated alongside the player by [_choose_player_layout].
# `cue_song_reinit(song)` DMA-patches the song byte at _REINIT_PATCH_SONG,
# then DMA-swaps $0314/$0315 to point here. The very next kernal IRQ tick
# (≤16ms NTSC / ≤20ms PAL) runs the stub once, which calls INIT on the
# new song, restores the SID master volume nibble, restores $0314/$0315
# back to the regular PLAY handler, and chains to $EA31. Subsequent IRQ
# ticks resume normal PLAY on the new subtune.
#
# Like the main player MC, the stub banks PER-CALL: `LDA #<initBank> /
# STA $01` (patched by [_init_bank_for]) so a BASIC-ROM-underlay tune's
# re-INIT reaches RAM, then `LDA #$37 / STA $01` after JSR init to restore
# the resting environment before handing control back to the PLAY handler
# (which does its own per-call playBank).
#
# It gives CIA #1 Timer A back to the kernal's rate first. A host write could
# not: the outgoing PLAY runs until this stub does, and one that sets the timer
# itself would set it again.
#
# No SEI/CLI: the kernal IRQ entry has already disabled IRQs before
# vectoring through $0314. INIT runs with IRQs masked, same as it would
# under the main player MC's initial SEI/CLI bracket.
REINIT_STUB_ADDR = 0xC400

# Patch offsets. Per-tune operands filled by [_build_reinit_stub] at
# upload; the song byte is then re-patched in place by [cue_song_reinit]
# each SHIFT.
_REINIT_PATCH_LATCH_LO = 1  # LDA #<kernal Timer A latch
_REINIT_PATCH_LATCH_HI = 6  # LDA #>kernal Timer A latch
_REINIT_PATCH_BANK = 11  # LDA #<initBank> $01 value around JSR init
_REINIT_PATCH_SONG = 15  # LDA #song-1
_REINIT_PATCH_INIT_LO = 21  # JSR init operand low
_REINIT_PATCH_INIT_HI = 22  # JSR init operand high
_REINIT_PATCH_IRQ_LO = 33  # LDA #<play handler (immediate operand)
_REINIT_PATCH_IRQ_HI = 38  # LDA #>play handler (immediate operand)

REINIT_STUB_TEMPLATE = bytes(
    [
        0xA9,
        0x00,  # 00  LDA #<kernal latch (patched)
        0x8D,
        0x04,
        0xDC,  # 02  STA $DC04
        0xA9,
        0x00,  # 05  LDA #>kernal latch (patched)
        0x8D,
        0x05,
        0xDC,  # 07  STA $DC05
        0xA9,
        0x37,  # 10  LDA #<initBank>  (patched; transient
        #               bank around JSR init)
        0x85,
        0x01,  # 12  STA $01
        0xA9,
        0x00,  # 14  LDA #song-1        (patched)
        0xA2,
        0x00,  # 16  LDX #$00
        0xA0,
        0x00,  # 18  LDY #$00
        0x20,
        0x00,
        0x00,  # 20  JSR init_addr      (patched)
        0xA9,
        0x37,  # 23  LDA #$37   (restore resting bank)
        0x85,
        0x01,  # 25  STA $01
        0xA9,
        0x0F,  # 27  LDA #$0F           (master volume max)
        0x8D,
        0x18,
        0xD4,  # 29  STA $D418
        0xA9,
        0x00,  # 32  LDA #<play handler (patched)
        0x8D,
        0x14,
        0x03,  # 34  STA $0314
        0xA9,
        0x00,  # 37  LDA #>play handler (patched)
        0x8D,
        0x15,
        0x03,  # 39  STA $0315
        0x4C,
        0x31,
        0xEA,  # 42  JMP $EA31          (chain kernal IRQ)
    ]
)

# Audio handler region — audio.AudioStreamer installs the NMI DAC at $C020 and
# REU pump handlers at $C100-$C2FF (handler bytes in audio_handlers.py). Player
# layouts overlapping it are refused.
_AUDIO_REGION_LO = 0xC000
_AUDIO_REGION_HI = 0xC300  # exclusive

# Highest legal end address for the player bundle. $D000+ is I/O space.
_PLAYER_BUNDLE_HI_MAX = 0xD000

# The bus window the U2+'s emulated stereo SIDs snoop. Its firmware takes SID
# writes off the cartridge port, which carries no signal distinguishing an I/O
# access from one to the RAM underneath, so a tune whose payload or buffers
# live in RAM here is heard as register writes by the emulations — audible
# garbage on the Ultimate's output, clean on the C64's own. Warned about, never
# refused: only one of the two outputs is affected.
_EMUSID_SNOOP_LO = 0xD400
_EMUSID_SNOOP_HI = 0xD800  # exclusive

# Lowest legal player base. The BASIC SYS stub lives at $0801-$0811, with
# the same $0820 margin parse_psid_for_player applies to load_addr.
_PLAYER_BASE_MIN = 0x0820

# Stub-from-player offset used when the player is relocated past its
# default position. 80 bytes clears the 73-byte player MC (7 bytes spare)
# while keeping the relocated bundle small enough to slot into modest free
# holes.
_RELOCATED_STUB_OFFSET = 80


@dataclass(frozen=True)
class _PlayerLayout:
    """Resolved on-C64 addresses for one SID-player upload.

    `player_base` is where SID_PLAYER_MC_TEMPLATE lands; `stub_base` is
    where REINIT_STUB_TEMPLATE lands. The internal references inside
    the player MC (IRQ handler entry, spin-loop target, counter byte,
    divider byte) are derived from `player_base` + the OFFSET constants
    — exposed as properties so the patching helpers don't recompute them
    inline."""

    player_base: int
    stub_base: int

    @property
    def irq_handler_addr(self) -> int:
        return self.player_base + SID_PLAYER_IRQ_HANDLER_OFFSET

    @property
    def play_call_addr(self) -> int:
        return self.player_base + SID_PLAYER_PLAY_CALL_OFFSET

    @property
    def spin_addr(self) -> int:
        return self.player_base + SID_PLAYER_SPIN_OFFSET

    @property
    def counter_addr(self) -> int:
        return self.player_base + SID_PLAYER_COUNTER_OFFSET

    @property
    def divider_addr(self) -> int:
        return self.player_base + SID_PLAYER_DIVIDER_OFFSET


_DEFAULT_PLAYER_LAYOUT = _PlayerLayout(player_base=SID_PLAYER_MC_ADDR, stub_base=REINIT_STUB_ADDR)


def _patch_word(buf: bytearray, lo_off: int, hi_off: int, addr: int) -> None:
    """Patch a 16-bit C64 address into `buf` at the given byte offsets.
    Used for both contiguous JSR/JMP operands (lo_off + 1 = hi_off) and
    split LDA-imm pairs where the high byte's operand sits a few bytes
    after the low byte's."""
    buf[lo_off] = addr & 0xFF
    buf[hi_off] = (addr >> 8) & 0xFF


def _layout_fits(
    layout: _PlayerLayout, parsed: ParsedPsid, avoid: bytes | bytearray | None = None
) -> bool:
    """True when the layout's player + stub blocks both land in legal
    free RAM (above $0820, below $D000), don't overlap audio_handlers.py's
    $C000-$C2FF region, don't overlap the SID payload, don't overlap
    each other, and (when `avoid` is given) don't overlap any RAM byte the
    tune writes / the caller reserved.

    `avoid` is an optional 64 KB bitmap (1 = occupied) — the union of the
    tune's observed RAM write footprint and the caller's scene-reserved
    regions. See [ram_write_footprint](../sid/sid_host_emu.py) and the
    scene-reserved regions assembled in WaveformScene.setup."""
    payload_lo = parsed.load_addr
    payload_hi = parsed.load_addr + len(parsed.payload)
    blocks = (
        (layout.player_base, len(SID_PLAYER_MC_TEMPLATE)),
        (layout.stub_base, len(REINIT_STUB_TEMPLATE)),
    )
    for base, size in blocks:
        end = base + size
        if base < _PLAYER_BASE_MIN or end > _PLAYER_BUNDLE_HI_MAX:
            return False
        if base < _AUDIO_REGION_HI and end > _AUDIO_REGION_LO:
            return False
        if base < payload_hi and end > payload_lo:
            return False
        if avoid is not None and any(avoid[base:end]):
            return False
    p_base, p_size = blocks[0]
    s_base, s_size = blocks[1]
    return not (p_base < s_base + s_size and s_base < p_base + p_size)


def _find_free_layout(parsed: ParsedPsid, avoid: bytes | bytearray) -> _PlayerLayout:
    """Place the player bundle in the LARGEST contiguous RAM hole the tune
    never writes (and the caller didn't reserve).

    `avoid` is the union of the tune's observed write footprint and the
    scene-reserved regions. We scan $0820-$D000 for runs of bytes that are
    free of `avoid`, the SID payload, and the $C000-$C2FF big_text/audio region,
    and pick the largest such run that can hold the 125-byte bundle (player
    MC 73 + re-INIT stub at player_base+80). Largest-first (tie-break
    lowest address) puts the player deep in genuinely-unused RAM, which
    both fixes scratch-near-payload tunes (e.g. Beat_Dis writes the page
    right after its payload) and leaves margin against patterns a finite
    footprint sample didn't reach.

    Raises ValueError if no hole is large enough.
    """
    bundle_size = _RELOCATED_STUB_OFFSET + len(REINIT_STUB_TEMPLATE)
    payload_lo = parsed.load_addr
    payload_hi = parsed.load_addr + len(parsed.payload)

    def _blocked(addr: int) -> bool:
        if payload_lo <= addr < payload_hi:
            return True
        if _AUDIO_REGION_LO <= addr < _AUDIO_REGION_HI:
            return True
        return bool(avoid[addr])

    runs: list[tuple[int, int]] = []  # (start, end_exclusive)
    addr = _PLAYER_BASE_MIN
    while addr < _PLAYER_BUNDLE_HI_MAX:
        if _blocked(addr):
            addr += 1
            continue
        start = addr
        while addr < _PLAYER_BUNDLE_HI_MAX and not _blocked(addr):
            addr += 1
        runs.append((start, addr))

    # Tie-break on lowest start for determinism.
    runs.sort(key=lambda r: (-(r[1] - r[0]), r[0]))
    for start, end in runs:
        if end - start >= bundle_size:
            return _PlayerLayout(player_base=start, stub_base=start + _RELOCATED_STUB_OFFSET)

    raise ValueError(
        f"no free slot for the SID player: payload "
        f"${payload_lo:04X}-${payload_hi:04X} plus the tune's RAM "
        f"footprint leave no {bundle_size}-byte hole in $0820-$CFFF"
    )


def _choose_player_layout(
    parsed: ParsedPsid, avoid: bytes | bytearray | None = None
) -> _PlayerLayout:
    """Pick on-C64 addresses for the player MC + re-INIT stub.

    Always tries the historical default ($C300 / $C400) first. When that
    doesn't fit:
      * with `avoid` (the tune's RAM write footprint ∪ scene-reserved
        regions): place the bundle in the largest footprint-clean hole via
        [_find_free_layout] — robust against tunes that use RAM adjacent to
        their payload as scratch.
      * without `avoid` (legacy callers): fall back to the old
        adjacent-to-payload heuristic (page just past, then just below the
        payload). Kept for backward compatibility; the footprint path is
        strictly better and is what WaveformScene uses.
    Raises ValueError if no candidate slot is free.

    The default is taken on exact overlap alone — [_layout_fits] has no hole
    preference — so [_find_free_layout]'s margin against write patterns a
    footprint sample never reached applies only once the default is rejected.
    That is what makes a *prefix* footprint dangerous rather than merely
    imprecise; see sid_host_emu.analyze_placement.
    """
    if _layout_fits(_DEFAULT_PLAYER_LAYOUT, parsed, avoid):
        return _DEFAULT_PLAYER_LAYOUT

    if avoid is not None:
        return _find_free_layout(parsed, avoid)

    def _relocated(base: int) -> _PlayerLayout:
        return _PlayerLayout(player_base=base, stub_base=base + _RELOCATED_STUB_OFFSET)

    payload_hi = parsed.load_addr + len(parsed.payload)
    payload_lo = parsed.load_addr
    bundle_size = _RELOCATED_STUB_OFFSET + len(REINIT_STUB_TEMPLATE)

    # Page-aligned just past the SID payload, bumped past audio's region.
    above = (payload_hi + 0xFF) & ~0xFF
    if above < _AUDIO_REGION_HI:
        above = _AUDIO_REGION_HI
    candidate = _relocated(above)
    if _layout_fits(candidate, parsed):
        return candidate

    # Page-aligned just below the SID payload.
    below = (payload_lo - bundle_size) & ~0xFF
    candidate = _relocated(below)
    if _layout_fits(candidate, parsed):
        return candidate

    raise ValueError(
        f"no free slot for the SID player: payload "
        f"${payload_lo:04X}-${payload_hi:04X} blocks the default "
        f"$C300/$C400 layout and both relocation candidates"
    )


def _bank_for_addr_hi(hi: int) -> int:
    """6510 CPU port ($01) value for running code/data whose page high-byte
    is `hi`. Mirrors the U64 firmware's getBank (sidcommon.asm):

      $Dx        -> $34  (all-RAM, I/O out: RAM under $Dxxx is reachable)
      >= $E0     -> $35  (KERNAL ROM banked out; I/O kept)
      >= $A0     -> $36  (BASIC ROM banked out; KERNAL + I/O kept)
      otherwise  -> $37  (default: BASIC + KERNAL + I/O all mapped)

    The SID player uses this per-call (init from the load-END page, play from
    the play page) and restores $37 between calls; see SID_PLAYER_MC_TEMPLATE.
    KERNAL-underlay tunes ($E000+) never reach here — parse_psid_for_player
    refuses them upfront (banking KERNAL out would kill the $EA31 IRQ chain).
    RSIDs are likewise refused; the U64's RSID->$37 branch is therefore moot.
    """
    if hi & 0xF0 == 0xD0:
        return CPU.PORT_IO_OUT
    if hi >= (ROM.KERNAL_LO >> 8):
        return CPU.PORT_KERNAL_OUT
    if hi >= (ROM.BASIC_LO >> 8):
        return CPU.PORT_BASIC_OUT
    return CPU.PORT_DEFAULT


def _init_bank_for(parsed: ParsedPsid) -> int:
    """Bank for the JSR init call: from the LOAD-END page (the U64 keys init
    banking on the load-end address, so a tune whose data spans into ROM
    space runs init with that space mapped as RAM)."""
    end_hi = (parsed.load_addr + len(parsed.payload) - 1) >> 8
    return _bank_for_addr_hi(end_hi)


def _play_bank_for(parsed: ParsedPsid) -> int:
    """Bank for the per-IRQ JSR play call: from the play-address page."""
    return _bank_for_addr_hi(parsed.play_addr >> 8)


def _build_player_mc(
    parsed: ParsedPsid, layout: _PlayerLayout, play_bank: int | None = None
) -> bytes:
    mc = bytearray(SID_PLAYER_MC_TEMPLATE)
    mc[_SID_PATCH_INITBANK] = _init_bank_for(parsed)
    # play_bank override: the static heuristic keys on the play *address*
    # page, but a tune can read its live song data from RAM under BASIC ROM
    # (e.g. Galway's Times of Lore subtunes 2-11 read $B400) while its code
    # sits below $A000. The caller detects that from the PLAY footprint and
    # passes $36. See WaveformScene.
    mc[_SID_PATCH_PLAYBANK] = play_bank if play_bank is not None else _play_bank_for(parsed)
    mc[_SID_PATCH_SONG] = (parsed.song_to_play - 1) & 0xFF
    _patch_word(mc, _SID_PATCH_INIT_LO, _SID_PATCH_INIT_HI, parsed.init_addr)
    _patch_word(mc, _SID_PATCH_PLAY_LO, _SID_PATCH_PLAY_HI, parsed.play_addr)
    _patch_word(mc, _SID_PATCH_IRQ_LO, _SID_PATCH_IRQ_HI, layout.irq_handler_addr)
    _patch_word(mc, _SID_PATCH_SPIN_LO, _SID_PATCH_SPIN_HI, layout.spin_addr)
    # All three counter-address operands point at the same byte, patched
    # together so a layout relocation can't desync them.
    counter = layout.counter_addr
    _patch_word(mc, _SID_PATCH_CTR_INIT_LO, _SID_PATCH_CTR_INIT_HI, counter)
    _patch_word(mc, _SID_PATCH_CTR_DEC_LO, _SID_PATCH_CTR_DEC_HI, counter)
    _patch_word(mc, _SID_PATCH_CTR_RELOAD_LO, _SID_PATCH_CTR_RELOAD_HI, counter)
    return bytes(mc)


def _build_reinit_stub(parsed: ParsedPsid, layout: _PlayerLayout, kernal_latch: int) -> bytes:
    stub = bytearray(REINIT_STUB_TEMPLATE)
    _patch_word(stub, _REINIT_PATCH_LATCH_LO, _REINIT_PATCH_LATCH_HI, kernal_latch)
    stub[_REINIT_PATCH_BANK] = _init_bank_for(parsed)
    stub[_REINIT_PATCH_SONG] = (parsed.song_to_play - 1) & 0xFF
    _patch_word(stub, _REINIT_PATCH_INIT_LO, _REINIT_PATCH_INIT_HI, parsed.init_addr)
    _patch_word(stub, _REINIT_PATCH_IRQ_LO, _REINIT_PATCH_IRQ_HI, layout.irq_handler_addr)
    return bytes(stub)


def _build_basic_sys_stub(sys_addr: int) -> bytes:
    """Tokenized BASIC PRG: `10 SYS <decimal sys_addr>`. The SID-player
    BASIC stub is a single-line program; supplying the address here
    lets the player be relocated per-tune without touching the template.

    On-disk PRG layout: 2-byte load-address header ($0801), one BASIC
    line (next-line ptr, line number, tokens, end-of-line null), then
    two terminating null bytes that flag end-of-program."""
    LOAD_ADDR = 0x0801
    sys_tokens = bytes([0x9E, 0x20])  # SYS, ' '
    digits = str(sys_addr).encode("ascii")
    line_body = sys_tokens + digits + b"\x00"  # ... + end-of-line
    # next_line_ptr = where the *following* line's next-line ptr field
    # would start = load_addr + 2 (skip own ptr field) + 2 (line num) + body.
    next_line_ptr = LOAD_ADDR + 4 + len(line_body)
    return (
        bytes([LOAD_ADDR & 0xFF, (LOAD_ADDR >> 8) & 0xFF])
        + next_line_ptr.to_bytes(2, "little")
        + bytes([0x0A, 0x00])  # line number 10
        + line_body
        + bytes([0x00, 0x00])
    )  # end of program


# PSID v2+ flags ($76-$77, big-endian): clock is bits 2-3 of the LOW byte.
# Mirrors sid_host_emu._CLOCK_TABLE (hw must not import sid);
# tests/test_api.py asserts they agree.
_PSID_CLOCK_TABLE = {0: "?", 1: "PAL", 2: "NTSC", 3: "PAL+NTSC"}


class ParsedPsid(NamedTuple):
    """A PSID file post-validation, ready to drive both the C64-side player
    and the host-side py65 emulator. `payload` has any inline load-address
    header bytes already consumed, so `payload[0]` is the byte that goes at
    `load_addr` on the C64. `song_to_play` is 1-based and bounds-checked
    against `num_songs`."""

    load_addr: int
    init_addr: int
    play_addr: int
    num_songs: int
    start_song: int
    song_to_play: int
    payload: bytes
    # PSID v2+ clock flag: "PAL", "NTSC", "PAL+NTSC", "?" or None (v1 header).
    # Also decoded in sid_host_emu.parse_sid_header (`hw` must not import
    # `sid`); tests/test_api.py pins the two against each other.
    clock: str | None = None
    # PSID `speed` word ($12-$15, big-endian): one bit per subtune, 0 = the
    # tune expects PLAY once per video frame ("vsync"), 1 = its INIT programs
    # CIA #1 Timer A and self-times. Songs past 32 reuse bit 31.
    speed: int = 0

    def song_is_vsync(self, song: int | None = None) -> bool:
        """True when subtune `song` (1-based; default `song_to_play`) expects
        PLAY once per video frame rather than off its own CIA timer."""
        bit = min((song if song is not None else self.song_to_play) - 1, 31)
        return not (self.speed >> bit) & 1


def parse_psid_for_player(sid_bytes: bytes, song: int = 0) -> ParsedPsid:
    """Parse + validate a PSID for the kernal-chained player path used by
    [Ultimate64API.run_sid_player](api.py) and the host-side SidHostEmu.

    Shared so the C64-side player and the host emulator both reject the
    same set of unsupported tunes — keeps WaveformScene errors consistent
    regardless of which side surfaces them.

    Raises ValueError on:
      * Magic != PSID (RSID is called out specifically).
      * load_addr inside the BASIC stub window ($0801-$081F).
      * play_addr == 0 (INIT installs its own IRQ — incompatible with
        kernal IRQ chaining).
      * payload/init/play reaching into KERNAL ROM ($E000-$FFFF) — the
        player keeps KERNAL mapped to chain the $EA31 IRQ tail, so it
        can't bank KERNAL out to expose RAM there. (BASIC-ROM-underlay
        tunes at $A000-$BFFF ARE supported: the player banks BASIC out
        per-call around init/play — see [_bank_for_addr_hi].)
      * song out of range 1..num_songs.
    """
    if len(sid_bytes) < 22:
        raise ValueError("SID file too short to contain a header")
    magic = sid_bytes[:4]
    if magic == b"RSID":
        raise ValueError(
            "RSID tunes are not supported by run_sid_player — they "
            "expect their own raster IRQ and don't cooperate with "
            "the kernal-chained player. Use a PSID-format tune."
        )
    if magic != b"PSID":
        raise ValueError(f"not a SID file (expected PSID/RSID magic, got {magic!r})")
    version = int.from_bytes(sid_bytes[4:6], "big")
    data_offset = int.from_bytes(sid_bytes[6:8], "big")
    load_addr = int.from_bytes(sid_bytes[8:10], "big")
    init_addr = int.from_bytes(sid_bytes[10:12], "big")
    play_addr = int.from_bytes(sid_bytes[12:14], "big")
    num_songs = int.from_bytes(sid_bytes[14:16], "big")
    start_song = int.from_bytes(sid_bytes[16:18], "big")
    # If load_addr is 0, the first 2 bytes of the data payload carry the
    # real load address (PSID v1+ convention).
    payload = sid_bytes[data_offset:]
    if load_addr == 0:
        if len(payload) < 2:
            raise ValueError(
                f"SID data_offset ${data_offset:04X} leaves no room for the "
                f"inline load-address header load_addr=0 requires "
                f"(file is {len(sid_bytes)} bytes)"
            )
        load_addr = payload[0] | (payload[1] << 8)
        payload = payload[2:]
    if init_addr == 0:
        init_addr = load_addr
    if play_addr == 0:
        raise ValueError(
            "SID has play_addr=0 (INIT installs its own IRQ); "
            "run_sid_player only supports tunes with an explicit "
            "PLAY entry point."
        )
    # The BASIC stub at $0801 occupies 17 bytes ($0801-$0811 — the tokenized
    # `10 SYS 49920` plus the 2-byte load-address header), and
    # the DMARUN kick would clobber a payload starting inside it. The
    # threshold is rounded up to $0820.
    if load_addr < 0x0820:
        raise ValueError(
            f"SID load_addr ${load_addr:04X} conflicts with the BASIC "
            f"SYS stub at $0801-$0811 — choose a tune that loads at "
            f"$0820 or higher."
        )
    # Tunes whose code/data live under KERNAL ROM ($E000-$FFFF) can't be
    # played: the kernal-chained player keeps KERNAL mapped (to JMP $EA31 at
    # IRQ time), so banking it out to expose that RAM is not an option.
    # BASIC-ROM-underlay tunes ($A000-$BFFF) are fine — the player banks BASIC
    # out per-call (see [_bank_for_addr_hi]) with KERNAL + I/O left mapped.
    payload_hi = load_addr + len(payload)
    kernal_spans = [
        (load_addr, payload_hi),
        (init_addr, init_addr + 1),
        (play_addr, play_addr + 1),
    ]
    for lo, hi in kernal_spans:
        if lo < ROM.KERNAL_HI and hi > ROM.KERNAL_LO:
            raise ValueError(
                f"SID has code/data under KERNAL ROM "
                f"(payload ${load_addr:04X}-${payload_hi:04X}, "
                f"init ${init_addr:04X}, play ${play_addr:04X}; "
                f"overlaps $E000-$FFFF) — the kernal-chained player keeps "
                f"KERNAL mapped for its $EA31 IRQ tail and can't expose "
                f"RAM there. Unsupported."
            )
    song_to_play = song if song > 0 else start_song
    if song_to_play < 1 or song_to_play > num_songs:
        raise ValueError(f"song {song_to_play} out of range 1..{num_songs}")
    clock = None
    if version >= 2 and len(sid_bytes) >= 0x78:
        clock = _PSID_CLOCK_TABLE[(sid_bytes[0x77] >> 2) & 0x03]
    return ParsedPsid(
        load_addr=load_addr,
        init_addr=init_addr,
        play_addr=play_addr,
        num_songs=num_songs,
        start_song=start_song,
        song_to_play=song_to_play,
        payload=payload,
        clock=clock,
        speed=int.from_bytes(sid_bytes[0x12:0x16], "big"),
    )


class _SidLaunch(NamedTuple):
    """One SID-player launch, bundled for the backend-specific kick: the
    parsed tune, the resolved layout, the built player MC + re-INIT stub
    blobs, and the caller's launch options."""

    parsed: ParsedPsid
    layout: _PlayerLayout
    mc: bytes
    reinit: bytes
    timeout: float
    avoid: bytes | bytearray | None = None
    defer_audio: bool = False


class _SidPlayerMixin(BufferedWriteBackend):
    """SID-player state + the host-side work of running a tune on the 6510.

    All of it is backend-agnostic — PSID parse, player-layout choice, player MC
    / re-INIT stub build, the CIA #1 PLAY-rate divider auto-tune, SHIFT-driven
    subtune re-INIT (`cue_song_reinit`), and the audio-start instant the scope's
    host-emu clock anchors to — and rides only the buffered write path +
    `read_memory`. The one backend-specific step is `_launch_sid_player`, the
    kick that hands the CPU to the uploaded player MC:

      * Ultimate — DMARUN a `10 SYS <player_base>` PRG (a soft reset that
        preserves RAM, then RUN), which starts audio synchronously.
      * TeensyROM — swap `$0314` to the re-INIT stub so the next kernal IRQ
        runs INIT and installs the PLAY handler; no reset, no boot, and the
        start is deferrable (see teensyrom_api.TeensyROMBackend).

    Mixed into each concrete backend alongside `_StubRunnerBackend`, whose stub
    running it shares the *shape* of but no state. It overrides the ABC's
    capability-gated (raising) `run_sid_player` / `cue_song_reinit` with the
    working implementations, so a backend that mixes it in also sets
    `profile.supports_run_prg = True`.
    """

    def __init__(self) -> None:
        super().__init__()
        # Set by run_sid_player so cue_song_reinit patches the stub at the same
        # address the player MC was uploaded to.
        self._sid_player_layout: _PlayerLayout | None = None
        # The address-keyed heuristic playBank for the current tune, constant
        # across its subtunes; cue_song_reinit restores it when a cycle target
        # needs no override.
        self._sid_player_default_play_bank: int | None = None
        # The tune currently loaded + the [ultimate64].sid_play_rate it was
        # launched with. The PSID speed flag is per-subtune, so cue_song_reinit
        # re-decides whether the new song is vsync-timed.
        self._sid_parsed: ParsedPsid | None = None
        self._sid_play_rate: str | float | None = None
        # True from a player launch until restore_kernal_play_rate: the tune or
        # _apply_play_rate may have reprogrammed CIA #1 Timer A.
        self._sid_timer_a_taken = False
        # What a vsync tune's PLAY is being called at: the retuned rate, or the
        # KERNAL's jiffy rate when it was left alone. The scope's host emulator
        # ticks at this to stay locked to the audio.
        self._sid_vsync_play_rate_hz: float | None = None
        # Wall-clock instant the real SID began playing, exposed via
        # sid_audio_start_time() for the scope's host-emu clock.
        self._sid_audio_start: float | None = None
        # True between a run_sid_player(defer_audio=True) and the matching
        # begin_sid_audio() on backends that can defer (the TeensyROM), which
        # guards against a double-start.
        self._sid_audio_pending = False

    @abstractmethod
    def _launch_sid_player(self, launch: _SidLaunch) -> bool:
        """DMA the SID payload + player MC + re-INIT stub into C64 RAM and hand
        control to the player MC. Use `_write_sid_blobs` for the standard
        three-blob upload. `launch.avoid` is the caller's RAM footprint bitmap
        (or None), forwarded for backends that need it.

        Returns True to have `run_sid_player` run the standard post-start
        finalize — record the audio-start instant + auto-tune the PLAY-rate
        divider — used by a backend that starts audio synchronously right here
        (the Ultimate's `run_prg`). Returns False if the backend manages that
        itself: either the start is deferred to `begin_sid_audio()`, or the
        backend self-finalizes after its own kick (the TeensyROM, whose `$0314`
        vector-swap must precede the divider's CIA #1 read, so it can't let
        `run_sid_player` finalize before the swap)."""
        ...

    def _write_sid_blobs(self, launch: _SidLaunch) -> None:
        """DMA the SID payload + patched player MC + re-INIT stub to their C64
        addresses. Invalidates the delta cache first (the payload + player MC
        overlap arbitrary RAM regions; a clean baseline keeps the next scene's
        writes diffing against fresh state). Does NOT flush — the caller flushes
        once all blobs (plus any backend-specific extras, e.g. the TR
        trampoline) have been queued, so they all land before the BASIC SYS
        fires."""
        self.invalidate_cache()
        self.write_memory_file(f"{launch.parsed.load_addr:04X}", launch.parsed.payload)
        self.write_memory_file(f"{launch.layout.player_base:04X}", launch.mc)
        self.write_memory_file(f"{launch.layout.stub_base:04X}", launch.reinit)

    def _warn_if_payload_snooped(self, parsed: ParsedPsid) -> None:
        """Warn when a tune's payload lands in the RAM under ``$D400-$D7FF`` on
        a backend whose emulated SIDs snoop that window (the U2+). Only the
        Ultimate's own audio output is affected — the C64's is fed by real
        chips, which decode I/O properly — so this is a warning about one
        listening path, not a reason to refuse a tune that plays fine.

        Catches the load-time case only. A tune that merely *uses* that RAM at
        run time hits the same problem and can't be detected from the header;
        the message says so rather than implying the check is exhaustive."""
        if not self.profile.supports_emusid_mixer:
            return
        payload_hi = parsed.load_addr + len(parsed.payload)
        if parsed.load_addr >= _EMUSID_SNOOP_HI or payload_hi <= _EMUSID_SNOOP_LO:
            return
        log.warning(
            "SID payload $%04X-$%04X overlaps $%04X-$%04X, the window this "
            "device's emulated SIDs snoop off the cartridge port — which can't "
            "tell those writes from real SID writes. Expect clicks or stray "
            "notes on the Ultimate's audio output (the C64's own output is "
            "unaffected). Tunes that use this RAM only at run time have the "
            "same effect and can't be detected here.",
            parsed.load_addr,
            payload_hi,
            _EMUSID_SNOOP_LO,
            _EMUSID_SNOOP_HI - 1,
        )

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
        """Play a SID on the real 6510 without going through the firmware's
        own SID-player UI.

        `play_bank` overrides the CPU-port ($01) value used transiently around
        the per-IRQ JSR play. Pass $36 (BASIC ROM out) for tunes whose PLAY
        reads live data from RAM under BASIC ROM ($A000-$BFFF) even though their
        code sits below it — the address-keyed heuristic can't see that, but the
        caller's PLAY footprint can. None = use the heuristic ([_play_bank_for]).

        Sequence:
          1. Parse the PSID/RSID header for load/init/play addresses. Refuse
             RSIDs, tunes loading below $0820 (would collide with the BASIC SYS
             stub), tunes with play_addr 0, and code/data under KERNAL ROM.
          2. Choose where to place the player MC + re-INIT stub. Default is
             $C300/$C400; relocates per-tune when the SID payload would overlap
             (see [_choose_player_layout]). Pass `avoid` (a 64 KB bitmap of RAM
             the tune writes ∪ the caller's reserved regions) to relocate into
             the largest footprint-clean hole.
          3-5. DMA the payload + player MC + re-INIT stub, then hand control to
             the player via the backend-specific `_launch_sid_player`. The player
             banks $01 per-call, calls INIT once, installs a $0314 IRQ that calls
             PLAY then chains to kernal $EA31, then spins forever in `JMP *` (so
             the kernal IRQ keeps firing PLAY + updating $028D for the keyboard
             poller; returning to BASIC would syntax-error on INIT-clobbered ZP).
          6. Measure the post-INIT CIA #1 Timer A rate, optionally retune it to
             the tune's own PLAY rate (`play_rate`), and patch the player MC's
             kernal-chain divider so fast-PLAY tunes don't run SCNKEY every tick.

        `song` is the 1-based subtune; pass 0 to use the SID's default.

        `play_rate` sets what a *vsync-timed* tune's PLAY is called at, by
        reprogramming CIA #1 Timer A after INIT (see `_apply_play_rate` for why
        after, and for the gates):

          * None / "off" — leave the KERNAL's jiffy latch alone. That is ~60 Hz
            on BOTH standards, so a PAL tune plays ~19.7% fast. This was the
            only behavior before the option existed.
          * "auto" — the frame rate of the tune's own PSID clock flag, so a PAL
            tune plays at ~50.12 Hz on either machine.
          * a float — that rate in Hz, for every vsync tune regardless of flag.

        CIA-timed (multispeed) tunes are never touched: their INIT programs
        Timer A itself and is the authority on their tempo.

        `defer_audio=True` loads the player but leaves it silent until
        `begin_sid_audio()` — WaveformScene uses it to bring the oscilloscope up
        before the first note. A backend that can't defer (the Ultimate's
        synchronous `run_prg`) starts immediately and ignores the flag.

        v1 limitations: PSID only. See [docs/caveats.md] for the full rationale.
        """
        parsed = parse_psid_for_player(sid_bytes, song=song)
        self._lend_timer_a_to_tune()
        self._sid_parsed = parsed
        self._sid_play_rate = play_rate
        self._warn_if_payload_snooped(parsed)
        layout = _choose_player_layout(parsed, avoid)
        self._sid_player_layout = layout
        self._sid_player_default_play_bank = _play_bank_for(parsed)

        if layout is not _DEFAULT_PLAYER_LAYOUT:
            log.info(
                "SID player relocated to player=$%04X stub=$%04X "
                "(default $C300/$C400 conflicts with payload "
                "$%04X-$%04X)",
                layout.player_base,
                layout.stub_base,
                parsed.load_addr,
                parsed.load_addr + len(parsed.payload),
            )

        mc = _build_player_mc(parsed, layout, play_bank=play_bank)
        reinit = _build_reinit_stub(parsed, layout, kernal_cia1_latch(self.profile.system))
        launch = _SidLaunch(
            parsed, layout, mc, reinit, timeout=timeout, avoid=avoid, defer_audio=defer_audio
        )
        finalize = self._launch_sid_player(launch)

        if finalize:
            # The kick started audio synchronously (the Ultimate's run_prg). A
            # backend that self-finalizes or defers (the TeensyROM) returns
            # False and owns this itself, in begin_sid_audio or its own kick.
            self._start_sid_clock()

    def begin_sid_audio(self) -> None:
        """Release a SID start deferred by `run_sid_player(defer_audio=True)`.

        The base implementation is a no-op: the only backend that defers is the
        TeensyROM (which DMA-swaps `$0314` to the re-INIT stub here); the
        Ultimate starts audio synchronously inside `_launch_sid_player` and never
        reaches a deferred state."""
        return

    def _lend_timer_a_to_tune(self) -> None:
        """Forget the last tune's rate. The Ultimate's reset or the re-INIT stub
        puts the timer itself back to the kernal's, just ahead of INIT."""
        self._sid_vsync_play_rate_hz = None
        self._sid_timer_a_taken = True

    def _start_sid_clock(self, settle_s: float = 0.2, song: int | None = None) -> None:
        """Note when the tune started, and settle the rate its PLAY runs at."""
        started = time.time()
        self._tune_play_divider(settle_s=settle_s, song=song)
        # PLAY ran at the KERNAL's rate until now. Whatever follows the tune
        # counts at the settled rate from the start, so the start moves instead.
        system = self.profile.system
        jiffy_hz = actual_rate_for_latch(kernal_cia1_latch(system), system)
        gained = jiffy_hz / self.sid_vsync_play_rate_hz() - 1.0
        self._sid_audio_start = started - (time.time() - started) * gained

    def sid_audio_start_time(self) -> float | None:
        return self._sid_audio_start

    def set_sid_play_enabled(self, enabled: bool) -> None:
        layout = self._sid_player_layout
        if layout is None:
            raise RuntimeError("set_sid_play_enabled called before run_sid_player")
        opcode = _OP_JSR if enabled else _OP_BIT_ABS
        self.write_memory(f"{layout.play_call_addr:04X}", f"{opcode:02X}")

    def cue_song_reinit(self, song: int, *, play_bank: int | None = None) -> None:
        """Cue the next kernal IRQ tick to re-INIT the SID on a new subtune,
        without going through the BASIC-runs-SYS-stub path. Avoids the runner
        round-trip that resets VIC mode + clears screen RAM, so SHIFT-driven
        song cycling in WaveformScene stays flicker-free.

        Requires `run_sid_player` to have been called first — it picks the
        per-tune player layout and uploads the re-INIT stub at the layout's
        stub_base.
        Sequence:
          1. DMA-patch the song operand at stub_base + _REINIT_PATCH_SONG.
          2. When `play_bank` is given (or restore the tune default otherwise),
             DMA-patch the player MC's playBank operand so PLAY of the new
             subtune uses the right $01 value. The player MC isn't rebuilt on a
             cue, so a subtune that needs a different bank than the start song
             would otherwise keep the start song's bank and play silent.
          3. Put the tick divider back to 1, to go with the kernal's rate the
             stub returns CIA #1 Timer A to.
          4. Atomically DMA-swap $0314/$0315 to point at the stub.
          5. The next kernal IRQ runs the stub: Timer A back to the kernal's
             rate, so the last subtune's is not read as this one's own, JSR
             init(new song), restore $D418=$0F, restore $0314/$0315 back to the
             regular PLAY handler, JMP $EA31. Subsequent IRQs resume PLAY on the new subtune.
        `song` is the 1-based subtune number.
        """
        layout = self._sid_player_layout
        if layout is None:
            raise RuntimeError(
                "cue_song_reinit called before run_sid_player — the "
                "re-INIT stub hasn't been uploaded yet"
            )
        parsed = self._sid_parsed
        if parsed is not None and not (1 <= song <= parsed.num_songs):
            raise ValueError(f"song {song} out of range 1..{parsed.num_songs}")
        self.write_memory(
            f"{layout.stub_base + _REINIT_PATCH_SONG:04X}", f"{(song - 1) & 0xFF:02X}"
        )
        # Patch playBank BEFORE the vector swap so the first PLAY after the
        # re-INIT stub restores the vector already uses it. None restores the
        # tune's heuristic default, so a previous subtune's $36 override cannot
        # leak into one that wants $37.
        bank = play_bank if play_bank is not None else self._sid_player_default_play_bank
        if bank is not None:
            self.write_memory(
                f"{layout.player_base + _SID_PATCH_PLAYBANK:04X}", f"{bank & 0xFF:02X}"
            )
        self._lend_timer_a_to_tune()
        self.write_memory(f"{layout.divider_addr:04X}", "01")
        self.write_regs(
            f"{VECTORS.IRQ:04X}", layout.stub_base & 0xFF, (layout.stub_base >> 8) & 0xFF
        )
        # The new subtune's INIT may reprogram CIA #1 Timer A. Longer settle
        # than run_sid_player's path: the cue takes effect on the NEXT kernal
        # IRQ, then the stub runs INIT, and only then is the post-INIT latch
        # observable. The PSID speed flag is per-subtune, so the play-rate
        # decision is re-made for `song`.
        self._start_sid_clock(settle_s=0.08, song=song)

    # CIA #1 Timer A latch sampling for [_tune_play_divider]. $DC04/$DC05 are
    # write-only; a read returns the live down-count, so the latch is estimated
    # as the max over a burst of reads. That max is biased low: over REST, where
    # a read is slow enough to land anywhere in the count, the max of n reads
    # averages n/(n+1) of the true latch with a fat tail — at n=8, one run in
    # six lands below 0.8 and one in sixty below 0.6, and on hardware an 8-sample
    # burst against a kernal 60 Hz jiffy reported 75.6 Hz. 16 keeps that tail off
    # `_apply_play_rate`'s self-timed floor (a false trip there silently skips
    # the tempo correction) at ~110 ms of REST reads once per tune.
    _DIVIDER_LATCH_SAMPLES = 16

    # The least time those reads cover: one turn of the timer at its longest
    # period, 65536 cycles at PAL's 985 kHz. A TeensyROM+ answers a read in
    # 0.3 ms, so 16 of them span 4.5 ms, and measured against a 50 Hz latch 29%
    # of such bursts missed the top of the count and fell below that floor.
    _DIVIDER_LATCH_WINDOW_S = 0.067

    # Target kernal-services rate. SCNKEY at >= 30 Hz keeps $028D updating fast
    # enough for the 10 Hz keyboard poller.
    _DIVIDER_TARGET_KERNAL_HZ = 30

    # Cap the divider so a misread PLAY rate can't starve kernal services.
    _DIVIDER_MAX = 8

    # PHI2 approximation in Hz. PAL is 985248, NTSC is 1022730 — using 1e6
    # introduces 1.5% error on PAL and 2.2% on NTSC, well within the rounding
    # tolerance.
    _DIVIDER_PHI2_HZ = 1_000_000

    # Floor, as a fraction of this machine's kernal latch, below which the
    # sampled post-INIT latch is taken as proof the tune reprogrammed Timer A
    # regardless of what its speed flag claims — see `_apply_play_rate`.
    _PLAY_RATE_SELF_TIMED_BELOW = 0.6

    def target_play_rate_hz(self, song: int | None = None) -> float | None:
        """The rate PLAY should be called at for the loaded tune's subtune
        `song`, or None to leave the KERNAL's jiffy latch alone.

        None whenever: no tune is loaded, the setting is off, the subtune is
        CIA-timed (it self-times — its INIT is the authority), or the setting
        is "auto" and the tune declares no single definite standard (a v1
        header, "PAL+NTSC", or "?" — there is nothing to infer from)."""
        parsed, setting = self._sid_parsed, self._sid_play_rate
        if parsed is None or setting is None or setting == "off":
            return None
        if not parsed.song_is_vsync(song):
            return None
        if isinstance(setting, str):
            return frame_rate(parsed.clock) if parsed.clock in ("PAL", "NTSC") else None
        return float(setting)

    def _apply_play_rate(self, sampled_latch: int, song: int | None = None) -> float | None:
        """Reprogram CIA #1 Timer A so a vsync-timed tune's PLAY runs at its
        own frame rate. Returns the resulting rate in Hz, or None if nothing
        was written.

        WHY THIS RUNS AFTER INIT rather than before: on the Ultimate the player
        is kicked via `run_prg`, which soft-resets the C64 — and the KERNAL's
        reset path reloads Timer A. Any latch written before the kick is gone
        before the first PLAY. So the write lands here, ~200 ms in, and the
        gates below are what keep it off tunes that time themselves.

        Two gates, because the PSID speed flag alone is not trustworthy enough
        to overwrite a tune's own timer with:

          * the flag must say vsync (`target_play_rate_hz`), and
          * the latch sampled after INIT must not already be far below this
            machine's kernal default. A tune running 2x/3x/4x multispeed sits
            at 1/2, 1/3, 1/4 of it — well clear of the noise in a
            max of a free-running down-counter read for at least one of its
            turns, which is what `sampled_latch` is.

        Best-effort: a failed write logs and returns None, leaving the tune at
        the kernal rate exactly as before."""
        rate = self.target_play_rate_hz(song)
        if rate is None:
            return None
        system = self.profile.system
        floor = kernal_cia1_latch(system) * self._PLAY_RATE_SELF_TIMED_BELOW
        if sampled_latch < floor:
            log.info(
                "SID player: tune is flagged vsync but INIT left CIA1 at ~$%04X "
                "(well under this machine's kernal $%04X) — treating it as "
                "self-timed and leaving its rate alone",
                sampled_latch,
                kernal_cia1_latch(system),
            )
            return None
        latch = cia1_latch_for_rate(rate, system)
        try:
            self.write_memory(
                f"{CIA1.TIMER_A_LO:04X}", f"{latch & 0xFF:02X}{(latch >> 8) & 0xFF:02X}"
            )
            self.flush()
        except Exception:
            log.warning("SID player: could not set the PLAY rate to %.3f Hz", rate, exc_info=True)
            return None
        return actual_rate_for_latch(latch, system)

    def sid_vsync_play_rate_hz(self) -> float:
        """The rate a vsync-timed tune's PLAY is actually being called at on
        this machine right now — the retuned rate when `_apply_play_rate`
        wrote one, else the KERNAL's own jiffy rate.

        Note the fallback is ~60 Hz on BOTH standards: the jiffy IRQ is a
        wall-clock service, not a frame interrupt. Anything modeling the
        tune's progress (the scope's host emulator) has to tick at this, not at
        the video frame rate."""
        if self._sid_vsync_play_rate_hz is not None:
            return self._sid_vsync_play_rate_hz
        system = self.profile.system
        return actual_rate_for_latch(kernal_cia1_latch(system), system)

    def restore_kernal_play_rate(self) -> None:
        """Put CIA #1 Timer A back to this machine's kernal default, undoing
        `_apply_play_rate` or a multispeed tune's own latch. Called at SID-scene
        teardown so the jiffy clock, SCNKEY and the cursor blink resume at
        ~60 Hz. No-op when no player has been launched since the last call.
        Best-effort — teardown must not raise."""
        self._sid_vsync_play_rate_hz = None
        if not self._sid_timer_a_taken:
            return
        self._sid_timer_a_taken = False
        latch = kernal_cia1_latch(self.profile.system)
        try:
            self.write_memory(
                f"{CIA1.TIMER_A_LO:04X}", f"{latch & 0xFF:02X}{(latch >> 8) & 0xFF:02X}"
            )
        except Exception as e:
            log.debug("SID player: kernal PLAY-rate restore failed: %s", e)

    def _tune_play_divider(self, settle_s: float = 0.2, song: int | None = None) -> int:
        """Sample CIA #1 Timer A to estimate the SID's PLAY rate, retune it to
        the tune's own rate when `[ultimate64].sid_play_rate` asks for that
        (`_apply_play_rate`), then live-patch the player MC's tick divider so
        the kernal IRQ tail (SCNKEY + UDTIM + cursor blink at $EA31) only runs
        every Nth PLAY tick.

        Returns the patched N (1 = chain every tick = legacy behavior).
        Best-effort: a read or write failure logs and returns 1 without raising.

        Works on any backend whose `read_memory` reaches CIA #1 — the Ultimate
        (REST) and cycle-clean TeensyROM (ReadC64Mem) both do. A backend that
        can't read returns None from read_memory and the divider stays at the
        template default (N=1), which is correct but leaves fast-PLAY tunes
        running the kernal tail every tick.
        """
        layout = self._sid_player_layout
        if layout is None:
            return 1
        # Settle so INIT has had a chance to reprogram CIA #1 Timer A.
        time.sleep(settle_s)
        # The CIA latch is write-only at $DC04/$DC05; reading those returns the
        # current down-count, so the highest one seen stands in for it.
        max_count = 0
        samples = 0
        window_end = time.monotonic() + self._DIVIDER_LATCH_WINDOW_S
        while samples < self._DIVIDER_LATCH_SAMPLES or time.monotonic() < window_end:
            samples += 1
            buf = self.read_memory(CIA1.TIMER_A_LO, 2)
            if buf is None or len(buf) < 2:
                log.debug(
                    "_tune_play_divider: CIA1 read failed; leaving divider at template default"
                )
                return 1
            v = buf[0] | (buf[1] << 8)
            if v > max_count:
                max_count = v
        if max_count == 0:
            log.debug(
                "_tune_play_divider: CIA1 latch sampled as 0; leaving divider at template default"
            )
            return 1
        play_rate_hz = self._DIVIDER_PHI2_HZ / max_count
        retuned = self._apply_play_rate(max_count, song)
        if retuned is not None:
            log.info(
                "SID player: vsync %s tune — PLAY retuned %.2fHz -> %.2fHz (CIA1 latch $%04X)",
                (self._sid_parsed.clock if self._sid_parsed else None) or "?",
                play_rate_hz,
                retuned,
                cia1_latch_for_rate(retuned, self.profile.system),
            )
            play_rate_hz = retuned
        # Never the sampled rate: the sample falls short of the latch, by about
        # 6% on average, and the scope's clock would run that much fast.
        self._sid_vsync_play_rate_hz = retuned
        divider = max(1, int(play_rate_hz / self._DIVIDER_TARGET_KERNAL_HZ))
        if divider > self._DIVIDER_MAX:
            divider = self._DIVIDER_MAX
        try:
            self.write_memory(f"{layout.divider_addr:04X}", f"{divider & 0xFF:02X}")
            self.flush()
        except Exception:
            log.warning(
                "_tune_play_divider: failed to patch divider byte at $%04X",
                layout.divider_addr,
                exc_info=True,
            )
            return 1
        log.info(
            "SID player: CIA1 latch~=$%04X (~%.0fHz PLAY) -> "
            "kernal-chain divider=%d (~%.0fHz service rate)",
            max_count,
            play_rate_hz,
            divider,
            play_rate_hz / divider,
        )
        return divider


# Character-ROM dump stub. The character ROM is not RAM — a host
# `read_memory($D000)` sees the I/O page — so the charset comes off a machine
# only by running code on it: bank CHAREN out, copy the ROM into plain RAM,
# restore the bank, let the host read the copy back.
#
# Both addresses are load-bearing. The landing zone must be RAM readable under
# default banking ($37), which rules out the $A000/$D000 underlay RAM;
# $C000-$CFFF also survives run_prg's soft reset (RAMTAS's memory-size scan
# restores every byte it probes). The stub cannot share those 4 KB (the copy
# would overwrite it mid-flight) and cannot live at $0200-$03FF (RAMTAS zeroes
# the cassette buffer on every reset, and the Ultimate kick IS a reset); $8100
# is BASIC program RAM above the one-line SYS program run_prg loads at $0801,
# and clear of the $8004 cartridge-signature window.
#
# The last byte of the blob is uploaded as $00 and set to $FF by the stub as
# its final act: polling that byte is the only signal the ~45 ms copy has
# finished, since the DMARUN kick returns once BASIC has *started* the program.
#
# See docs/architecture/hardware-io.md#char_rompy--reading-the-character-rom-off-the-machine.
CHAR_ROM_DUMP_STUB_ADDR = 0x8100
CHAR_ROM_DUMP_DEST = 0xC000
CHAR_ROM_SRC_PAGE = 0xD0
CHAR_ROM_DUMP_PAGES = 16
CHAR_ROM_DUMP_BYTES = CHAR_ROM_DUMP_PAGES * 256  # the full 4 KB CHARGEN

# Patch offsets into the template below.
_CR_PATCH_SRC_HI = 14  # LDA $D000,Y operand high (self-modified per page)
_CR_PATCH_DST_HI = 17  # STA $C000,Y operand high (self-modified per page)
_CR_PATCH_INC_SRC_LO = 22  # INC <src_hi operand> address low
_CR_PATCH_INC_SRC_HI = 23
_CR_PATCH_INC_DST_LO = 25  # INC <dst_hi operand> address low
_CR_PATCH_INC_DST_HI = 26
_CR_PATCH_PAGES = 29  # CPX #<pages>
_CR_PATCH_FLAG_LO = 38  # STA <flag> address low
_CR_PATCH_FLAG_HI = 39

# Common body: mask IRQs, save + switch the bank, copy 16 pages with
# self-modified page pointers (X/Y only — no zero page, so nothing of BASIC's
# is clobbered), restore the bank, raise the completion flag.
_CHAR_ROM_DUMP_BODY = bytes(
    [
        0x78,  # 00  SEI        (the KERNAL IRQ cannot ack CIA #1 with
        #                        I/O banked out — it would re-fire forever)
        0xA5,
        CPU.PORT,  # 01  LDA $01
        0x48,  # 03  PHA        (save the caller's bank)
        0xA9,
        CPU.PORT_CHARROM,  # 04  LDA #$33   (CHAREN=0 → character ROM
        #                             at $D000-$DFFF)
        0x85,
        CPU.PORT,  # 06  STA $01
        0xA2,
        0x00,  # 08  LDX #$00   (page counter)
        # --- page loop @ 10 ------------------------------------------------
        0xA0,
        0x00,  # 10  LDY #$00
        # --- byte loop @ 12 ------------------------------------------------
        0xB9,
        0x00,
        0xD0,  # 12  LDA $D000,Y  (high byte patched + self-modified)
        0x99,
        0x00,
        0xC0,  # 15  STA $C000,Y  (high byte patched + self-modified)
        0xC8,  # 18  INY
        0xD0,
        0xF7,  # 19  BNE -9 → 12
        0xEE,
        0x00,
        0x00,  # 21  INC <src page byte>   (patched)
        0xEE,
        0x00,
        0x00,  # 24  INC <dst page byte>   (patched)
        0xE8,  # 27  INX
        0xE0,
        0x10,  # 28  CPX #<pages>          (patched)
        0xD0,
        0xEA,  # 30  BNE -22 → 10
        0x68,  # 32  PLA
        0x85,
        CPU.PORT,  # 33  STA $01    (restore the caller's bank)
        0xA9,
        0xFF,  # 35  LDA #$FF
        0x8D,
        0x00,
        0x00,  # 37  STA <flag>            (patched; the host polls this)
    ]
)

# Tail for the Ultimate kick: entered from BASIC `SYS`, so re-enable IRQs and
# return to it.
_CHAR_ROM_DUMP_TAIL_SYS = bytes(
    [
        0x58,  # CLI
        0x60,  # RTS
    ]
)

# Tail for the TeensyROM kick: entered as the kernal IRQ handler through a
# $0314 vector swap, so restore the vector — one run only — and exit through
# the kernal tail, which acks CIA #1 and RTIs. No CLI: RTI restores the I flag
# from the stacked status byte. Same shape as the SID re-INIT stub.
_CHAR_ROM_DUMP_TAIL_IRQ = bytes(
    [
        0xA9,
        KERNAL.IRQ_HANDLER & 0xFF,  # LDA #$31
        0x8D,
        VECTORS.IRQ & 0xFF,
        (VECTORS.IRQ >> 8) & 0xFF,  # STA $0314
        0xA9,
        (KERNAL.IRQ_HANDLER >> 8) & 0xFF,  # LDA #$EA
        0x8D,
        (VECTORS.IRQ + 1) & 0xFF,
        ((VECTORS.IRQ + 1) >> 8) & 0xFF,  # STA $0315
        0x4C,
        KERNAL.IRQ_HANDLER & 0xFF,
        (KERNAL.IRQ_HANDLER >> 8) & 0xFF,  # JMP $EA31
    ]
)


def build_char_rom_dump_stub(*, base: int = CHAR_ROM_DUMP_STUB_ADDR, irq_exit: bool) -> bytes:
    """The character-ROM dump stub, assembled for `base`.

    `irq_exit` picks the tail: False returns via `RTS` (entered from a BASIC
    `SYS`, the Ultimate kick), True restores `$0314` and chains to `$EA31`
    (entered as the kernal IRQ handler, the TeensyROM kick).

    The returned blob is DMA'd verbatim to `base`; its **last byte is the
    completion flag**, uploaded as $00 and set to $FF by the stub, so the flag
    address is always `base + len(stub) - 1` (:func:`char_rom_flag_addr`).
    """
    stub = bytearray(_CHAR_ROM_DUMP_BODY)
    stub[_CR_PATCH_SRC_HI] = CHAR_ROM_SRC_PAGE
    stub[_CR_PATCH_DST_HI] = (CHAR_ROM_DUMP_DEST >> 8) & 0xFF
    _patch_word(stub, _CR_PATCH_INC_SRC_LO, _CR_PATCH_INC_SRC_HI, base + _CR_PATCH_SRC_HI)
    _patch_word(stub, _CR_PATCH_INC_DST_LO, _CR_PATCH_INC_DST_HI, base + _CR_PATCH_DST_HI)
    stub[_CR_PATCH_PAGES] = CHAR_ROM_DUMP_PAGES
    stub += _CHAR_ROM_DUMP_TAIL_IRQ if irq_exit else _CHAR_ROM_DUMP_TAIL_SYS
    stub += b"\x00"  # completion flag, raised by the stub
    _patch_word(stub, _CR_PATCH_FLAG_LO, _CR_PATCH_FLAG_HI, base + len(stub) - 1)
    return bytes(stub)


def char_rom_flag_addr(stub: bytes, base: int = CHAR_ROM_DUMP_STUB_ADDR) -> int:
    """Address of `stub`'s completion flag byte — always its last byte."""
    return base + len(stub) - 1


# How long to wait for the stub's completion flag. The copy itself is ~45 ms
# (4096 bytes × ~11 cycles at 1 MHz); the rest covers the Ultimate's reset +
# BASIC bring-up, which `run_prg` may return ahead of.
_CHAR_ROM_FLAG_TIMEOUT_S = 6.0
_CHAR_ROM_FLAG_POLL_S = 0.05


class _StubRunnerBackend(BufferedWriteBackend):
    """On-C64 stub orchestration shared by the Ultimate + TeensyROM backends.

    A feature that needs code running on the real 6510 splits the same way:
    identical host-side work — which touches only the buffered write path +
    `read_memory` — and one backend-specific step that hands the CPU to the
    uploaded stub. This class is the **character-ROM dump**: `dump_char_rom`
    uploads the copy stub, waits on its completion flag and reads the landing
    zone back; the backend-specific step is `_kick_char_rom_dump` (run_prg vs.
    a `$0314` vector swap). The SID player splits the same way in
    `_SidPlayerMixin`, which each concrete backend inherits alongside this one.

    Both real backends set `profile.supports_run_prg = True`; this class
    overrides the ABC's capability-gated (raising) `dump_char_rom` with the
    working implementation.
    """

    @abstractmethod
    def _kick_char_rom_dump(self, stub_addr: int, timeout: float, mark: int) -> None:
        """Hand the CPU to the already-uploaded character-ROM dump stub at
        `stub_addr`. `mark` is the caller's `write_loss_mark()` from before it
        uploaded the stub; a kick that fires an irreversible runner checks it
        with `_flush_or_raise`. Returning does NOT mean the copy finished — `dump_char_rom`
        polls the stub's completion flag for that.

        The two kicks differ in whether the stub is entered as ordinary code or
        as an interrupt handler, which is why `build_char_rom_dump_stub` takes
        `irq_exit`: the Ultimate SYSes it from BASIC (`RTS` tail), the
        TeensyROM swaps `$0314` to it (`JMP $EA31` tail)."""
        ...

    def _char_rom_stub_wants_irq_exit(self) -> bool:
        """True when `_kick_char_rom_dump` enters the stub as the kernal IRQ
        handler (the TeensyROM's `$0314` swap) rather than as a BASIC `SYS`."""
        return False

    def dump_char_rom(self, timeout: float = 10.0) -> bytes:
        """Read the C64's character ROM by running a copy stub on the machine.

        Uploads the stub (see `build_char_rom_dump_stub`), kicks it via the
        backend hook, waits for its completion flag, then reads the 4 KB landing
        zone at `$C000` back over the ordinary read path. The flag poll is what
        makes this deterministic: the copy takes ~45 ms of 6510 time that
        neither kick's return tells us about.

        Raises RuntimeError if the stub never signaled or the read-back failed,
        and BackendCapabilityError if this backend can't read C64 memory.
        Verifying that the bytes *are* a charset is `char_rom.dump`'s job.
        """
        if not self.profile.supports_read:
            raise BackendCapabilityError("dump_char_rom (needs read_memory)")
        irq_exit = self._char_rom_stub_wants_irq_exit()
        stub = build_char_rom_dump_stub(base=CHAR_ROM_DUMP_STUB_ADDR, irq_exit=irq_exit)
        flag_addr = char_rom_flag_addr(stub, CHAR_ROM_DUMP_STUB_ADDR)

        # The landing zone overlaps regions other writers own ($C000-$C2FF is
        # audio's NMI/REU handler area, $C300+ the SID player), so the next
        # scene must diff against fresh state.
        self.invalidate_cache()
        mark = self.write_loss_mark()
        self.write_memory_file(f"{CHAR_ROM_DUMP_STUB_ADDR:04X}", stub)
        self.flush()
        self._kick_char_rom_dump(CHAR_ROM_DUMP_STUB_ADDR, timeout, mark)

        deadline = time.time() + _CHAR_ROM_FLAG_TIMEOUT_S
        while time.time() < deadline:
            flag = self.read_memory(flag_addr, 1)
            if flag == b"\xff":
                break
            time.sleep(_CHAR_ROM_FLAG_POLL_S)
        else:
            raise RuntimeError(
                f"the character-ROM dump stub never signaled completion "
                f"(flag at ${flag_addr:04X} still clear after "
                f"{_CHAR_ROM_FLAG_TIMEOUT_S:.0f}s) — it may not have been reached"
            )

        data = self.read_memory(CHAR_ROM_DUMP_DEST, CHAR_ROM_DUMP_BYTES, timeout=timeout)
        if data is None or len(data) != CHAR_ROM_DUMP_BYTES:
            got = "nothing" if data is None else f"{len(data)} bytes"
            raise RuntimeError(
                f"could not read the dumped character ROM back from "
                f"${CHAR_ROM_DUMP_DEST:04X} (got {got}, want {CHAR_ROM_DUMP_BYTES})"
            )
        return data


#: The request header the Ultimate firmware reads its network password from on
#: every REST API route (``software/api/routes.h`` → ``find_api_call``).
PASSWORD_HEADER = "X-Password"

_PASSWORD_SOURCES = "C64CAST_DMA_PASSWORD or [ultimate64].dma_password"


class RestAuthError(RuntimeError):
    """The Ultimate's REST API answered 403: its network password is set and
    the request carried none, or the wrong one. The message names where the
    password comes from and never carries the password itself."""


def password_header_value(password: str) -> bytes:
    """The ``X-Password`` header value for `password`: its UTF-8 bytes, the same
    bytes `SocketDMAClient` sends in AUTHENTICATE, so both links present one
    password identically.

    Raises InvalidPasswordError, without echoing the password, when HTTP cannot carry it
    as a header value: a control character, or a leading or trailing space or
    tab (which header parsing strips), or when it is not valid UTF-8. Left to
    `requests`, the first surfaces on the first REST call as an
    ``InvalidHeader`` whose message quotes the value."""
    if password != password.strip(" \t") or any(ord(c) < 0x20 or ord(c) == 0x7F for c in password):
        raise InvalidPasswordError(
            f"the network password in {_PASSWORD_SOURCES} contains a control "
            "character or leading/trailing whitespace, which the X-Password "
            "header of a REST request cannot carry; change the password on the "
            "Ultimate (F2 -> Network Settings -> Network Password) and here"
        )
    return encode_password(password)


class _UltimateSession(requests.Session):
    """A `requests.Session` that drops ``X-Password`` on a redirect to another
    host, as `requests` already does for ``Authorization``. A session-level
    header otherwise rides every hop of a redirect chain.

    It also ignores the environment's proxy settings: a plain-HTTP request
    through ``HTTP_PROXY`` hands the proxy every header, the password included,
    and the Ultimate is a LAN device that no proxy has to reach."""

    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False

    def rebuild_auth(
        self, prepared_request: requests.PreparedRequest, response: requests.Response
    ) -> None:
        super().rebuild_auth(prepared_request, response)  # type: ignore[no-untyped-call]
        old_url = response.request.url
        new_url = prepared_request.url
        if (
            PASSWORD_HEADER in prepared_request.headers
            and old_url is not None
            and new_url is not None
            and self.should_strip_auth(old_url, new_url)  # type: ignore[no-untyped-call]
        ):
            del prepared_request.headers[PASSWORD_HEADER]


def make_rest_session(password: str | None) -> requests.Session:
    """A `requests.Session` for an Ultimate's REST API, carrying `password` as
    ``X-Password`` on every request when one is set. The firmware ignores the
    header while no password is set on the device, so there is nothing to
    probe first. Raises InvalidPasswordError as `password_header_value` does."""
    header = password_header_value(password) if password else None
    session = _UltimateSession()
    if header is not None:
        session.headers[PASSWORD_HEADER] = header
    return session


def read_config_category_body(
    session: requests.Session, base_url: str, category: str, *, timeout: float = 3.0
) -> object | None:
    """``GET /v1/configs/<category>`` and return the decoded JSON body, or
    ``None`` when this device registers no category of that name.

    The firmware says "no such category" two ways, and both come back as
    ``None``:

    * 3.15 and later (GideonZ/1541ultimate#805): HTTP 404 with a JSON body
      whose ``errors`` list names the category.
    * Earlier firmware, including C64 Ultimate 1.1.0: HTTP 200 with a body
      that holds only the ``errors`` list and no category key.

    A 404 without that JSON error body is the route itself missing (firmware
    without ``/v1/configs``) and raises like any other HTTP failure. Raises
    ``requests.RequestException`` on transport/HTTP failure, and
    ``requests.exceptions.JSONDecodeError`` (a ``RequestException`` that is
    also a ``ValueError``) when a 200 body does not decode."""
    r = session.get(f"{base_url}/v1/configs/{quote(category)}", timeout=timeout)
    if r.status_code == 404 and _names_an_error(r):
        return None
    r.raise_for_status()
    body = decode_json(r)
    if isinstance(body, dict) and category not in body and set(body) <= {"errors"}:
        return None
    return body


RouteAnswer = Literal["present", "unsupported", "absent", "unknown"]


def classify_route_answer(status: int, body: bytes) -> RouteAnswer:
    """What one ``GET`` says about whether this firmware has the route.

    * ``present`` — 200, or a 404 whose JSON body names an error: the route
      ran and refused for a reason of its own (``menu_screen`` with the menu
      closed).
    * ``unsupported`` — 501: the firmware registers the route and says this
      hardware cannot do it (``machine:input`` on an Ultimate II+).
    * ``absent`` — a 404 with an empty body, which is what the firmware's
      router answers for a path nothing registered (3.14 and C64 Ultimate
      1.1.0 for the 3.15 routes).
    * ``unknown`` — anything else. Callers treat it as not present."""
    if status == 200:
        return "present"
    if status == 501:
        return "unsupported"
    if status != 404:
        return "unknown"
    if not body.strip():
        return "absent"
    return "present" if _names_an_error(body) else "unknown"


def _names_an_error(body: bytes | requests.Response) -> bool:
    try:
        parsed = decode_json(body)
    except ValueError:
        return False
    errors = parsed.get("errors") if isinstance(parsed, dict) else None
    return isinstance(errors, list) and bool(errors)


class Ultimate64API(_SidPlayerMixin, _StubRunnerBackend):
    def __init__(
        self,
        base_url: str,
        *,
        dma_port: int = DEFAULT_PORT,
        dma_password: str | None = None,
        profile: HardwareProfile | None = None,
    ):
        # Init _SidPlayerMixin and, below it in the MRO, the shared write path.
        super().__init__()
        # make_backend() passes a profile with the NTSC/PAL-resolved
        # default_fps; a direct construction (tests, doctor) gets the generic
        # Ultimate profile.
        self.profile = profile if profile is not None else ULTIMATE_PROFILE
        self.base_url = base_url.rstrip("/")
        self.read_url = f"{self.base_url}{U64_API.READ_MEM}"
        self.reset_url = f"{self.base_url}{U64_API.RESET}"
        self.reboot_url = f"{self.base_url}{U64_API.REBOOT}"
        self._cartridge_started = False
        self._reset_listeners: list[Callable[[], None]] = []
        # Per connection: a firmware update needs a reconnect anyway.
        self._route_answers: dict[str, RouteAnswer] = {}
        # A performer's pad can fire many events a second into a dead link.
        self._input_errors = LogThrottle(log)

        # The firmware has one network password, and it guards the REST API
        # routes as well as the DMA socket.
        self._password_configured = bool(dma_password)
        self.session = make_rest_session(dma_password)

        # The DMA host is the REST host — the same physical box, so there is no
        # second config field.
        host = urlparse(self.base_url).hostname
        if not host:
            raise BackendSetupError(f"could not extract hostname from {base_url!r}")
        self.socket_dma = SocketDMAClient(host=host, port=dma_port, password=dma_password)
        # connect() raises SocketDMAError on refused/auth-rejected; the CLI
        # renders that into a user-actionable message.
        self.socket_dma.connect()

    def add_reset_listener(self, callback: Callable[[], None]) -> None:
        """Call `callback` after every C64 reset this API issues: `reset()`
        and every `run_prg`/`run_crt` kick, which reset the machine too.

        The firmware re-applies part of its configuration on each of those
        resets (the `Palette Definition` among it), so a listener is how
        volatile state set over the run gets put back. A listener that raises
        is logged and skipped."""
        self._reset_listeners.append(callback)

    def remove_reset_listener(self, callback: Callable[[], None]) -> None:
        if callback in self._reset_listeners:
            self._reset_listeners.remove(callback)

    def _notify_reset(self) -> None:
        for callback in list(self._reset_listeners):
            try:
                callback()
            except Exception:
                log.exception("reset listener raised; continuing")

    _EMIT_WRITE_LABEL = "U64 dma write"
    _EMIT_DEVICE_LABEL = "U64"

    def _possible_loss_count(self) -> int:
        return self.socket_dma.check_for_loss()

    def _thread_possible_loss_count(self) -> int:
        return self.socket_dma.thread_loss_count()

    @property
    def link_generation(self) -> int:
        return self.socket_dma.reconnect_count

    def _emit(self, addr: int, payload: bytes) -> None:
        """Route a write through Socket DMA. On OSError or SocketDMAError
        (server died completely, reconnect failed, or mid-handshake
        IDENTIFY/auth round-trip didn't reply), the shared failure ladder
        logs on an escalating schedule so the user eventually sees a problem
        even without -v, but never raises — a transient network issue
        shouldn't crash the playlist. The next call retries the reconnect."""
        try:
            self.socket_dma.dmawrite(addr, payload)
            self._stats["writes"] += 1
            self._note_emit_success()
        except (OSError, SocketDMAError) as e:
            self._note_emit_failure(addr, e)

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        """Read `length` bytes from the U64. Returns None on failure.

        REST GET — Socket DMA has no read opcode. Cheap enough for 10 Hz
        polling of small ranges (e.g. the Commodore-key poller reads
        $028D-$033B); a request costs about the same at 1 byte and 175."""
        try:
            r = self.session.get(
                self.read_url,
                params={"address": f"{address:04X}", "length": str(length)},
                timeout=timeout,
            )
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            log.debug("read_memory %04X failed: %s", address, e)
            return None

    def put_config_item(
        self, category: str, item: str, value: str, *, timeout: float = 3.0
    ) -> None:
        """Set one Ultimate config item LIVE over the REST config API.

        ``PUT /v1/configs/<category>/<item>?value=<value>``. The firmware
        applies the change immediately through its per-item effectuate hook —
        no reboot (verified in the 1541ultimate source: C64::effectuate_settings
        / U64Config::setCpuSpeed) — and does NOT persist it to flash, so it
        reverts on the next power-cycle (we never call ``:save_to_flash``).
        Used by the REU auto-provisioner (hw_provision.provision_reu) to enable + size
        the REU for a run and to restore the original at teardown. Raises
        ``requests.RequestException`` on transport/HTTP failure; callers treat
        provisioning as best-effort (a config we can't write just leaves the
        existing doctor/probe degradation in place)."""
        url = f"{self.base_url}/v1/configs/{quote(category)}/{quote(item)}"
        r = self.session.put(url, params={"value": value}, timeout=timeout)
        r.raise_for_status()

    def get_config_category(self, category: str, *, timeout: float = 3.0) -> dict[str, str]:
        """Read one Ultimate config category LIVE over the REST config API.

        ``GET /v1/configs/<category>`` → ``{"<category>": {"<item>": <value>,
        ...}}`` (see the firmware's ``emit_store``). Returns the inner
        ``{item: value}`` map with every value coerced to ``str`` (enum items
        come back as their label string, value items as integers). Used by
        AsidScene to read `SID Detected Socket 1/2` (prefer-physical policy) and
        to snapshot the `SID Addressing` map so teardown can restore it.
        Returns ``{}`` for a category this device does not register (see
        `read_config_category_body`). Raises ``requests.RequestException`` on
        transport/HTTP failure; callers treat the read as best-effort.

        Not to be confused with `get_config_categories` (plural) — that
        returns the *names* of every category this firmware exposes, not
        one category's items."""
        body = read_config_category_body(self.session, self.base_url, category, timeout=timeout)
        inner = body.get(category, {}) if isinstance(body, dict) else {}
        return {k: str(v) for k, v in inner.items()} if isinstance(inner, dict) else {}

    def get_device_info(self, *, timeout: float = 3.0) -> dict[str, str]:
        """Read device identity LIVE over the REST API.

        ``GET /v1/info`` → ``{"product": ..., "firmware_version": ...,
        "fpga_version": ..., "hostname": ..., "unique_id": ..., ...}``. The
        ``unique_id`` (e.g. ``"5D327C"``) is a stable per-unit identifier —
        unlike the host/IP, it survives a DHCP re-lease — so
        :mod:`c64cast.audio.dac_calibration` uses it to key a system's calibrated
        DAC table. Raises ``requests.RequestException`` on transport/HTTP
        failure (older firmware without ``/v1/info``, unreachable device);
        callers treat the read as best-effort and fall back to a host-keyed
        name. A body that does not decode raises
        ``requests.exceptions.JSONDecodeError``, which is a
        ``RequestException`` too."""
        url = f"{self.base_url}/v1/info"
        r = self.session.get(url, timeout=timeout)
        r.raise_for_status()
        body = decode_json(r)
        return {k: str(v) for k, v in body.items()} if isinstance(body, dict) else {}

    def describe_device(self, *, detailed: bool = False) -> str:
        """This unit's identity for the connect-time log, from ``GET /v1/info``:
        ``"Ultimate 64-II B95B01 (firmware 3.15a, FPGA 125, core 1.50)"``, and
        with ``detailed`` the firmware build too — ``"firmware 3.15a build
        dddd29b2"``. Empty when the device won't answer (older firmware without
        ``/v1/info``).

        ``product`` is the only thing that distinguishes a U64 from a U2+ over
        this API, and the two differ in which config categories they expose — so
        without this line a config-surface failure reads as a bare 404.

        Every field is optional and only a field the device reported is shown:
        ``git_commit_hash`` first appears in 3.15a, ``core_version`` only on
        U64-family hardware (never a U2/U2+), and ``unique_id`` only while the unit's ``Unique ID`` network
        setting is non-empty. ``fpga_version`` is ``"1"`` plus two *hex*
        digits (``"124"`` is FPGA 0x24), so it is shown verbatim, never
        compared as a number. The ``ethernet_mac``/``wifi_mac`` fields 3.15a
        added are not shown: this line goes into logs and bug reports, and a
        MAC adds a second per-unit identifier while naming nothing a reader
        needs."""
        try:
            info = self.get_device_info()
        except requests.RequestException:
            log.debug("device identity read failed", exc_info=True)
            return ""
        parts = [info.get("product") or "Ultimate"]
        if unique_id := info.get("unique_id"):
            parts.append(unique_id)
        firmware = info.get("firmware_version")
        if firmware and detailed and (build := info.get("git_commit_hash")):
            firmware = f"{firmware} build {build}"
        versions = [
            f"{label} {value}"
            for label, value in (
                ("firmware", firmware),
                ("FPGA", info.get("fpga_version")),
                ("core", info.get("core_version")),
            )
            if value
        ]
        if versions:
            parts.append(f"({', '.join(versions)})")
        return printable_device_text(" ".join(parts))

    def get_config_categories(self, *, timeout: float = 3.0) -> list[str]:
        """The config category *names* this device's firmware exposes
        (``GET /v1/configs`` → ``{"categories": [...]}``) — the capability
        contract `refine_capabilities` checks the multi-SID surface against.
        Raises ``requests.RequestException`` on transport/HTTP failure or a
        body that does not decode; an unrecognized response shape returns
        ``[]``.

        Not to be confused with `get_config_category` (singular) — that
        reads one category's ``{item: value}`` map."""
        r = self.session.get(f"{self.base_url}/v1/configs", timeout=timeout)
        r.raise_for_status()
        body = decode_json(r)
        categories = body.get("categories") if isinstance(body, dict) else None
        if not isinstance(categories, list):
            return []
        return [category for category in categories if isinstance(category, str)]

    def probe_route(self, path: str, feature: str, *, timeout: float = 3.0) -> bool:
        """Whether this firmware has ``GET <path>``, which `feature` needs.

        One ``GET`` per path per connection, classified by
        `classify_route_answer`; only ``present`` counts as yes. A route that
        is absent or unsupported logs one INFO line naming `feature` as
        skipped, and an answer that fits neither (a transport failure, an
        unexpected status) logs a WARNING and is not cached, so a later call
        asks again. Only ever a ``GET``: a probe must not change machine
        state."""
        answer = self._route_answers.get(path)
        if answer is None:
            try:
                r = self.session.get(f"{self.base_url}{path}", timeout=timeout)
            except requests.RequestException as e:
                log.warning(
                    "could not tell whether the firmware has GET %s (%s) — %s skipped",
                    path,
                    e,
                    feature,
                )
                return False
            answer = classify_route_answer(r.status_code, r.content)
            if answer == "unknown":
                log.warning(
                    "could not tell whether the firmware has GET %s (HTTP %d) — %s skipped",
                    path,
                    r.status_code,
                    feature,
                )
                return False
            self._route_answers[path] = answer
            if answer == "absent":
                log.info("this firmware has no GET %s — %s skipped", path, feature)
            elif answer == "unsupported":
                log.info("this hardware cannot serve GET %s (HTTP 501) — %s skipped", path, feature)
        return answer == "present"

    def read_menu_screen(self, *, timeout: float = 2.0) -> MenuScreen | None:
        """What the Ultimate menu is drawing, or None while it is closed.

        ``GET /v1/machine:menu_screen`` answers 200 with the 2000-byte screen
        only while the menu is open, and a 404 with a JSON error otherwise.
        A transport failure is also None, logged at DEBUG; any other answer —
        a payload of the wrong size, or a status that is not one of those
        two — logs a WARNING, since the menu's state is then unknown rather
        than closed. Callers gate on ``profile.supports_menu_screen``."""
        try:
            r = self.session.get(f"{self.base_url}{U64_API.MENU_SCREEN}", timeout=timeout)
        except requests.RequestException as e:
            log.debug("menu screen read failed: %s", e)
            return None
        if r.status_code != 200:
            if classify_route_answer(r.status_code, r.content) != "present":
                log.warning("menu screen read answered HTTP %d, check skipped", r.status_code)
            return None
        try:
            return decode_menu_screen(r.content)
        except ValueError as e:
            log.warning("menu screen unreadable, check skipped: %s", e)
            return None

    def send_input(
        self, events: Sequence[dict[str, Any]], *, timeout: float = machine_input.POST_TIMEOUT_S
    ) -> dict[str, Any] | None:
        """Inject keyboard, joystick and mouse events with ``POST /v1/machine:input``
        and return the state the machine reports afterwards: what the API and
        the Ultimate menu hold, not the physical keyboard or joysticks.

        The events are validated and split into bodies the firmware accepts
        by `machine_input.encode_batches`, which raises ValueError for an
        invalid event before anything is sent. Each body is applied whole or
        not at all, but a later body failing leaves the earlier ones applied.
        Never raises otherwise: a refusal or a transport failure logs a
        throttled WARNING and returns None, and a 404 or 501 also revokes
        ``supports_rest_input`` for the rest of the connection. A 200 whose
        body is not a JSON object returns ``{}``: the input was applied, only
        the state is unreadable. Callers gate on
        ``profile.supports_rest_input``."""
        url = f"{self.base_url}{U64_API.INPUT}"
        state: dict[str, Any] | None = None
        for body in machine_input.encode_batches(events):
            try:
                r = self.session.post(
                    url, data=body, headers={"Content-Type": "application/json"}, timeout=timeout
                )
            except requests.RequestException as e:
                self._input_errors.warn("input injection failed: %s", e)
                return None
            if r.status_code in (404, 501):
                self._input_errors.warn(
                    "the machine refused input injection (HTTP %d) — disabled for this run",
                    r.status_code,
                )
                self.profile = replace(self.profile, supports_rest_input=False)
                return None
            if r.status_code != 200:
                self._input_errors.warn(
                    "input batch refused (HTTP %d): %s",
                    r.status_code,
                    printable_device_text(r.text[:200]),
                )
                return None
            try:
                answer = decode_json(r)
            except ValueError:
                answer = None
            state = answer if isinstance(answer, dict) else {}
        return state

    def input_state(self, *, timeout: float = 2.0) -> dict[str, Any] | None:
        """``GET /v1/machine:input``: what the API and the Ultimate menu hold
        right now, or None when it cannot be read. It sees only injected
        input, so it confirms what `send_input` did and nothing else."""
        try:
            r = self.session.get(f"{self.base_url}{U64_API.INPUT}", timeout=timeout)
            r.raise_for_status()
            answer = decode_json(r)
        except requests.RequestException as e:
            log.debug("input state read failed: %s", e)
            return None
        return answer if isinstance(answer, dict) else None

    def _refine_route_capabilities(self) -> None:
        has_menu_screen = self.probe_route(U64_API.MENU_SCREEN, "menu-open check")
        if has_menu_screen != self.profile.supports_menu_screen:
            self.profile = replace(self.profile, supports_menu_screen=has_menu_screen)
        has_input = self.probe_route(U64_API.INPUT, "keyboard and joystick injection")
        if has_input != self.profile.supports_rest_input:
            self.profile = replace(self.profile, supports_rest_input=has_input)
        has_mouse = has_input and self._input_has_mouse()
        if has_mouse != self.profile.supports_rest_mouse:
            self.profile = replace(self.profile, supports_rest_mouse=has_mouse)

    def _input_has_mouse(self) -> bool:
        mouse = (self.input_state() or {}).get("mouse")
        if not isinstance(mouse, dict):
            log.info("this firmware's input API has no mouse — mouse injection skipped")
            return False
        return True

    def _ultimate_64_sampler_fetch_ticks(self) -> float:
        """An Ultimate 64's `HardwareProfile.sampler_fetch_ticks`, by its
        generation. An unreadable product gets the lower figure, whose error
        on a first-generation board is sound that lags, where the higher one
        would stop an Ultimate 64-II's sound mid-scene."""
        try:
            product = self.get_device_info().get("product")
        except requests.RequestException as e:
            log.debug("capability probe: /v1/info unreadable (%s)", e)
            return ULTIMATE_64_SAMPLER_FETCH_TICKS
        if product in ULTIMATE_64_MK1_PRODUCTS:
            return ULTIMATE_64_MK1_SAMPLER_FETCH_TICKS
        return ULTIMATE_64_SAMPLER_FETCH_TICKS

    def refine_capabilities(self) -> None:
        """Probe the REST routes firmware 3.15 added (`probe_route`), then one
        cheap REST call resolving which config surfaces this device
        actually carries: revoke the U64 multi-SID surface the family profile
        claims optimistically when its categories are absent (Ultimate II+),
        and grant the U2+ emulated-stereo-SID surface and the U64 System Mode
        surface when their categories are present, and price the link with
        the Ultimate II+'s write costs where System Mode is absent. Category
        presence, not the
        ``product`` string, is the test:
        the category list is the actual contract and tracks firmware
        differences within one product, the product string is presentation.
        The sampler's fetch ticks are the exception: they follow the FPGA's
        clock, and both Ultimate 64 generations list the same categories.

        A failed or unrecognizable read keeps the profile untouched: every
        SID config call site already absorbs a missing surface per-call, but
        nothing could absorb SID config wrongly *disabled* on a healthy U64
        over a transient read error. The emusid flag stays conservative-False
        on such a run — an unprobed run behaves exactly as before the flag
        existed."""
        self._refine_route_capabilities()
        try:
            categories = set(self.get_config_categories())
        except (requests.RequestException, ValueError) as e:
            log.debug("capability probe: /v1/configs unreadable (%s) — keeping optimism", e)
            return
        if not categories:
            log.debug("capability probe: unrecognized /v1/configs shape — keeping optimism")
            return

        has_emusid = EMUSID_MIXER_CATEGORY in categories
        if has_emusid != self.profile.supports_emusid_mixer:
            self.profile = replace(self.profile, supports_emusid_mixer=has_emusid)

        # The System Mode enum, the VIC stream and the debug register read
        # are all compiled under the firmware's `#ifdef U64`, so a device
        # registering this category is an Ultimate 64 and one that doesn't is
        # an Ultimate II+ with none of them, and the II+'s own link.
        has_system_mode = SYSTEM_MODE_CATEGORY in categories
        if has_system_mode != self.profile.supports_system_mode:
            self.profile = replace(self.profile, supports_system_mode=has_system_mode)
        if has_system_mode != self.profile.supports_video_stream:
            self.profile = replace(self.profile, supports_video_stream=has_system_mode)
        if has_system_mode != self.profile.supports_debug_register:
            self.profile = replace(self.profile, supports_debug_register=has_system_mode)
        halt = ULTIMATE_64_HALT_CYCLES_PER_BYTE if has_system_mode else 0.0
        if halt != self.profile.halt_cycles_per_byte:
            self.profile = replace(self.profile, halt_cycles_per_byte=halt)
        self.profile = replace(
            self.profile,
            sampler_fetch_ticks=(
                self._ultimate_64_sampler_fetch_ticks()
                if has_system_mode
                else ULTIMATE_II_PLUS_SAMPLER_FETCH_TICKS
            ),
        )
        self.profile = self.profile.with_link_cost(
            ULTIMATE_64_LINK_COST if has_system_mode else ULTIMATE_II_PLUS_LINK_COST
        ).with_link_limits(
            ULTIMATE_64_LINK_LIMITS if has_system_mode else ULTIMATE_II_PLUS_LINK_LIMITS
        )
        self.socket_dma.max_unanswered_segments = self.profile.max_unanswered_segments

        missing = [c for c in SID_CONFIG_CATEGORIES if c not in categories]
        if not missing or not self.profile.supports_sid_config:
            return
        self.profile = replace(self.profile, supports_sid_config=False)
        if has_emusid:
            log.info(
                "this device has no multi-SID config surface (no %s) — SID "
                "socket/UltiSID routing and chip-model matching are "
                "unavailable; using the emulated stereo-SID surface (%s) for "
                "snoop routing, panning and volume instead",
                ", ".join(missing),
                EMUSID_MIXER_CATEGORY,
            )
        else:
            log.info(
                "this device has no multi-SID config surface (no %s) — SID "
                "routing, chip-model matching and mixer control are "
                "unavailable; tunes play on whatever answers their addresses",
                ", ".join(missing),
            )

    def run_basic_clear_loop(self, timeout: float = 5.0) -> None:
        """Upload and run a tiny BASIC program: `10 PRINT CHR$(147) : 20 GOTO 20`.

        `PRINT CHR$(147)` clears + homes the screen, and the infinite
        `GOTO 20` loop keeps BASIC out of the editor's direct-input mode
        so the kernal cursor blink stays suppressed for free. Call right
        after `reset()` so the BASIC READY banner is wiped before the
        first scene paints. The border and background are set to black once
        the program runs, because its launch boots BASIC into the KERNAL's blue.
        """
        self.flush()
        self.invalidate_cache()
        try:
            self._run_prg(BASIC_CLEAR_LOOP_PRG, timeout=timeout)
        except RuntimeError as e:
            log.warning("%s (clear loop)", e)
            return
        self._blacken_border_and_background()

    def launch_program(self, path: str, timeout: float = 10.0) -> None:
        """Upload and run a C64 program on the real machine.

        Picks the firmware runner by file extension: `.prg` → DMARUN
        (loads + RUNs the program), `.crt` → REST run_crt (resets with the
        cartridge active). The program then owns the machine — c64cast
        stops painting and `LauncherScene` only polls for player input.

        Unlike `run_basic_clear_loop`, failures re-raise: the caller
        (LauncherScene.setup) needs to know the launch never happened so
        it can advance instead of idling on a black screen.
        """
        ext, payload = read_program_file(path)
        mark = self.write_loss_mark()

        self._flush_or_raise("launch_program", mark)
        self.invalidate_cache()
        if ext == ".prg":
            self._run_prg(payload, timeout=timeout)
            return
        self._post_crt(os.path.basename(path), payload, timeout=timeout)

    def reset(self) -> None:
        """Hard machine reset. Invalidates the delta cache since the C64 side
        will be reinitialized.

        Blanks the VIC display first (best-effort) so a hires / bitmap scene
        doesn't flash its leftover RAM as a glitchy image during the
        reset-latency window — the VIC holds the outgoing mode + bank until
        the kernal reinitializes it, so without this a bitmap scene shows
        garbage for a few hundred ms before the boot screen. Guarded + flushed
        so the blank lands before the reset takes effect; a dead socket on
        shutdown just skips it (the reset PUT still fires).

        No pre-flush of the general write stream: reset wipes the state any
        OTHER in-flight writes would touch, so waiting for them is pointless
        and adds a stall on shutdown if the socket has gone unresponsive."""
        try:
            self.blank_display()
            self.flush()
        except Exception as e:
            log.debug("U64 reset: pre-reset display blank skipped (%s)", e)
        self.invalidate_cache()
        # `machine:reset` restarts the cartridge `run_crt` started;
        # `machine:reboot` puts the configured cartridge back first.
        url = self.reboot_url if self._cartridge_started else self.reset_url
        try:
            self.session.put(url, timeout=2.0)
        except requests.RequestException as e:
            log.warning("U64 reset failed: %s", e)
        else:
            self._cartridge_started = False
            self._notify_reset()

    def _launch_sid_player(self, launch: _SidLaunch) -> bool:
        """Ultimate kick: DMA the SID payload + player MC + re-INIT stub, flush
        so all three land, then DMARUN a `10 SYS <player_base>` PRG. The
        kick soft-resets the C64 (RAM preserved — the player
        MC at $C300 survives) and RUNs the stub; BASIC's SYS jumps to the player
        MC, which installs the IRQ and spins forever (never re-entering BASIC).

        Blanks the display first (same guard as `reset()`): run_prg's reset has
        its own reset-latency window during which the VIC still holds the
        OUTGOING scene's mode/bank, so without this a bitmap/hires scene (e.g.
        another waveform or a video scene) flashes its leftover bitmap RAM until
        the kernal reinitializes VIC and, in turn, `_setup_hires()` re-engages
        the scope. This is the same class of glitch `reset()`'s pre-blank fixes;
        `run_prg` here is a parallel reset path that needs the same guard.

        `avoid` is unused here (no trampoline to place). `defer_audio` is ignored:
        run_prg is a synchronous reset+RUN that also re-inits VIC to text mode, so
        there's no loaded-but-silent window to hold — audio starts here. Returns
        True so `run_sid_player` runs the standard finalize (timestamp + divider).
        WaveformScene's `begin_sid_audio()` is then a no-op, and it (re)asserts the
        bitmap display *after* this call as it always has."""
        mark = self.write_loss_mark()
        self.blank_display()
        self._write_sid_blobs(launch)
        self._flush_or_raise("run_sid_player", mark)
        self._run_prg(_build_basic_sys_stub(launch.layout.player_base), timeout=launch.timeout)
        return True

    def _kick_char_rom_dump(self, stub_addr: int, timeout: float, mark: int) -> None:
        """Ultimate kick: DMARUN a `10 SYS <stub_addr>` PRG, exactly like the
        SID player's. The kick soft-resets the C64
        (RAM preserved — RAMTAS restores every byte its memory-size scan
        probes, which is why the stub at $8100 and the landing zone at $C000
        both survive) and RUNs the stub, whose `SYS` calls into our copy.

        The reset is also why the display is blanked first (same guard as
        `reset()`: the VIC holds the outgoing scene's mode/bank through the
        reset-latency window and would otherwise flash leftover bitmap RAM),
        and why the BASIC clear loop is re-established afterwards — the caller
        gets the machine back in the idle state it handed over."""
        self.blank_display()
        self._flush_or_raise("dump_char_rom", mark)
        self._run_prg(_build_basic_sys_stub(stub_addr), timeout=timeout)

    def dump_char_rom(self, timeout: float = 10.0) -> bytes:
        """Dump the character ROM, then put the machine back in the BASIC
        clear loop the kick's reset knocked it out of (see
        `_kick_char_rom_dump`). Restored even on failure — a half-dumped
        machine sitting at a READY banner is not a state any caller wants."""
        try:
            return super().dump_char_rom(timeout=timeout)
        finally:
            self.run_basic_clear_loop()

    def probe(self, timeout: float = 2.0) -> str | None:
        """Verify the U64 REST endpoint is reachable. Returns a status string
        on success, or None on failure. Use to fail fast at startup with a
        clear message. (DMA connectivity is verified separately by the
        SocketDMAClient.connect() in __init__.)

        The web root is not an API route, so the firmware does not check the
        network password there; ``GET /v1/version`` is, and a 403 from it
        raises `RestAuthError` rather than letting every later REST call fail
        on its own. Any other answer from it leaves the result alone."""
        try:
            r = self.session.get(self.base_url + "/", timeout=timeout)
        except requests.RequestException as e:
            log.debug("probe failed: %s", e)
            return None
        try:
            version = self.session.get(self.base_url + U64_API.VERSION, timeout=timeout)
        except requests.RequestException as e:
            log.debug("REST API version probe failed: %s", e)
        else:
            if version.status_code == 403:
                raise RestAuthError(self._rest_auth_message())
        return f"HTTP {r.status_code}"

    def _rest_auth_message(self) -> str:
        if self._password_configured:
            return (
                "the Ultimate's REST API refused the configured network password "
                f"(HTTP 403). Check {_PASSWORD_SOURCES} (the env var wins) against "
                "F2 -> Network Settings -> Network Password."
            )
        return (
            "the Ultimate's REST API refused c64cast (HTTP 403): a network "
            "password is set on the device and none is configured. Supply it via "
            f"{_PASSWORD_SOURCES}."
        )

    def prioritize_writes_from_this_thread(self) -> None:
        if self.profile.max_unanswered_segments is not None:
            self.socket_dma.prioritize_this_thread()

    def flush(self) -> None:
        """Block until every queued DMA write has been processed by the U64.

        Implementation: trailing IDENTIFY round-trip on the DMA socket; by
        the per-connection FIFO guarantee, the reply arrives only after
        every prior DMAWRITE has executed. Call before a REST reset or
        runner so it doesn't race ahead of in-flight scene writes."""
        self._flush_failure()

    def _flush_failure(self) -> Exception | None:
        """`flush()`, returning the failure it logged instead of dropping it,
        so a caller that must act on one sees its own flush's outcome and
        not whichever thread flushed last."""
        try:
            self.socket_dma.flush()
        except (OSError, SocketDMAError) as e:
            log.warning("dma flush failed: %s", e)
            return e
        return None

    def link_answers(self) -> bool:
        """An IDENTIFY round trip on the DMA socket, redialing first under
        the client's redial backoff, so a refused redial answers False with
        no network I/O. Nothing is logged: the caller reports the outage.
        A redial that may have dropped earlier commands still answers True:
        `SocketDMAClient.flush` reports that loss only after the reply, and
        the caller already knows of it from `delivery_epoch`. Reading it as
        a link that does not answer would send a link that resets once per
        setup down the playlist's unbounded outage wait instead of its
        bounded lossy retry."""
        try:
            self.socket_dma.flush()
        except CommandsMayBeLostError:
            return True
        except (OSError, SocketDMAError):
            return False
        return True

    def _flush_or_raise(self, action: str, mark: int) -> None:
        """`flush()`, but raise instead of only logging when it fails, or when
        a write the calling thread issued since `mark` (its own
        `write_loss_mark()`, taken before those writes) may not have reached
        the machine.

        For call sites that flush right before an irreversible kick (DMARUN
        or REST `run_crt`, both of which reset the C64): proceeding on a
        failed flush risks starting a program without writes it depends on
        (the SID payload, the re-INIT stub, ...), so those call sites abort
        the launch instead. Only this thread's writes count: another
        thread's lost write is its own to repeat, and a flush it already
        consumed the report of must not hide this thread's.

        A `CommandsMayBeLostError` is a drained flush reporting a loss
        charged to this thread, possibly before `mark` (a frame the render
        path lost and never flushed); `mark` alone decides whether it took
        a write issued since."""
        failure = self._flush_failure()
        if isinstance(failure, CommandsMayBeLostError):
            failure = None
        if failure is not None or self.writes_lost_since(mark):
            raise RuntimeError(f"{action}: dma flush failed — refusing to launch")

    def _run_prg(self, prg: bytes, *, timeout: float) -> None:
        """Load and RUN `prg` over the DMA socket's DMARUN, returning once the
        firmware has started it. The REST `run_prg` runner would do the same
        load, but from an uploaded copy in the device's `/Temp`, which it
        never deletes and suffixes `_1`, `_2`, ... on every later upload of
        the same name — the name the C64 prints while loading.

        A link failure is raised as RuntimeError, as a failed pre-kick flush
        is: `--dump-char-rom` reports OSError and RuntimeError, and a
        `SocketDMAError` is neither."""
        try:
            self.socket_dma.dmarun(prg, timeout=timeout)
        except (OSError, SocketDMAError) as e:
            raise RuntimeError(f"DMARUN failed: {e}") from e
        # The kick boots through the firmware's own cartridge, which unseats one `run_crt` started.
        self._cartridge_started = False
        self._notify_reset()

    def _post_crt(self, filename: str, payload: bytes, *, timeout: float) -> None:
        """POST a cartridge image to the REST `run_crt` runner, translating
        a 404 (older firmware without the runner) into a clear RuntimeError
        instead of an opaque HTTPError. The DMA socket's RUN_CRT would save
        the image to `/Temp` just the same and answer no error, so this one
        kick stays on REST."""
        url = f"{self.base_url}{U64_API.RUN_CRT}"
        try:
            r = self.session.post(url, files={"file": (filename, payload)}, timeout=timeout)
            r.raise_for_status()
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                raise RuntimeError(
                    f"U64 endpoint {url} returned 404 — the .crt runner is required "
                    "to launch this program (check firmware version)."
                ) from e
            raise
        self._cartridge_started = True
        self._notify_reset()

    def reu_write(self, reu_offset: int, data: bytes) -> None:
        """Bus-clean write into FPGA-mapped REU SRAM at 24-bit ``reu_offset``.

        Forwards to the socket DMA client's REUWRITE opcode. Part of the
        capability-gated `C64Backend` surface (``profile.supports_reu``);
        existing audio/video REU paths still reach `self.socket_dma.reuwrite`
        directly, this is the backend-agnostic entry point."""
        self.socket_dma.reuwrite(reu_offset, data)
        self._notify_reu(reu_offset, data)

    def open_video_stream(self) -> VicStreamReceiver:
        """A stopped receiver for this machine's own VIC output.

        Shares the render path's socket-DMA client, which is not an
        optimization but the only option: the U64's DMA service is
        single-connection, so a second socket for two commands would lock out
        the one every write goes through. The commands themselves are two
        control frames on that link and nothing more — the pixels never touch
        it, they come back out of the FPGA's own MAC as UDP."""
        if not self.profile.supports_video_stream:
            raise BackendCapabilityError(
                "open_video_stream: this device has no VIC of its own to stream "
                "(the firmware's stream commands are Ultimate 64 only)"
            )
        host = urlparse(self.base_url).hostname
        if not host:
            raise BackendCapabilityError(f"open_video_stream: no host in {self.base_url!r}")
        return VicStreamReceiver(self.socket_dma, machine_host=host)

    def stop_video_stream(self) -> None:
        """Tell the machine to stop streaming its VIC output. Over socket DMA,
        so it has to run before :meth:`close`. See the base class for why it is
        unconditional, and ``app.session.teardown_stack`` for why its one
        caller sits where it does in the teardown order."""
        if not self.profile.supports_video_stream:
            return
        self.socket_dma.vicstream_off()

    def read_debug_register(self) -> int:
        """Over socket DMA rather than REST's ``machine:debugreg``, because
        REST reads during a stream wedge the machine."""
        if not self.profile.supports_debug_register:
            raise BackendCapabilityError(
                "read_debug_register: only an Ultimate 64 answers socket DMA 0xFF76"
            )
        return self.socket_dma.read_debug_register()

    def close(self) -> None:
        self.socket_dma.close()
        self.session.close()

    def format_write_latency(self) -> str | None:
        """One-line summary of per-DMA-write latency suitable for the log.
        Returns None when no samples have been recorded yet."""
        return self.socket_dma.format_latency()
