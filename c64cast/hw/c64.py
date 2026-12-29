"""Centralized C64 hardware constants — addresses, registers, magic numbers.

Naming an address or register value here is what keeps the code greppable
(`VIC.D018_MEMORY` rather than a bare `"d018"`) and porting to another
Commodore variant tractable. Constants are grouped by chip / subsystem, with the
derived timing helpers (CPU clock, frame rate, CIA latch, NMI budget) at the
end.

See docs/architecture/hardware-io.md#c64py--the-hardware-constant-register.
"""

from __future__ import annotations

from typing import Final, Literal, NamedTuple


class VIC:
    BASE: Final = 0xD000

    # Sprite X/Y position registers ($D000-$D00F: X0, Y0, X1, Y1, ..., X7, Y7).
    SPRITE_X0: Final = 0xD000
    SPRITE_Y0: Final = 0xD001
    SPRITE_X_MSB: Final = 0xD010  # high bit of each sprite's X position

    # Screen control / mode registers.
    D011_CONTROL_1: Final = 0xD011  # bit 7 = raster MSB, 4 = display enable, etc.
    D011_DISPLAY_ENABLE: Final = 0x10  # bit 4 (DEN): 0 = screen blanked to border
    D011_BITMAP_MODE: Final = 0x20  # bit 5 (BMM): 0 = a character (text) mode
    D012_RASTER: Final = 0xD012  # current raster line (read) / IRQ line (write)
    D015_SPRITE_EN: Final = 0xD015  # bit per sprite — enable/disable
    D016_CONTROL_2: Final = 0xD016  # bit 4 = multicolor mode, 3 = 38/40-col
    D017_SPRITE_YE: Final = 0xD017  # vertical expansion enable per sprite
    D018_MEMORY: Final = 0xD018  # screen-mem + char-set / bitmap base
    D018_CHAR_DEFAULT: Final = 0x14  # char mode: matrix bank+$0400, charset +$1000
    D019_IRQ_FLAGS: Final = 0xD019  # IRQ status; write to ack
    D01A_IRQ_ENABLE: Final = 0xD01A  # IRQ enable mask (raster, sprite, ...)
    D01B_SPRITE_PRI: Final = 0xD01B  # sprite priority (vs background)
    D01C_SPRITE_MC: Final = 0xD01C  # multicolor sprite enable per sprite
    D01D_SPRITE_XE: Final = 0xD01D  # horizontal expansion enable per sprite

    # Color registers.
    D020_BORDER: Final = 0xD020
    D021_BG0: Final = 0xD021  # background color 0 (the main bg)
    D022_BG1: Final = 0xD022
    D023_BG2: Final = 0xD023
    D024_BG3: Final = 0xD024
    D025_SPRITE_MC1: Final = 0xD025  # shared sprite multicolor 1
    D026_SPRITE_MC2: Final = 0xD026  # shared sprite multicolor 2
    SPRITE_COLOR_0: Final = 0xD027  # ..D02E: per-sprite color

    # Raster IRQ bit in $D019 / $D01A.
    IRQ_RASTER: Final = 0x01

    # Sprite pointers live in the last 8 bytes of screen RAM (default bank).
    SPRITE_POINTERS: Final = 0x07F8


class SID:
    BASE: Final = 0xD400
    BYTES_PER_VOICE: Final = 7
    N_VOICES: Final = 3

    # Per-voice offsets from voice base.
    OFF_FREQ_LO: Final = 0
    OFF_FREQ_HI: Final = 1
    OFF_PW_LO: Final = 2
    OFF_PW_HI: Final = 3
    OFF_CONTROL: Final = 4
    OFF_AD: Final = 5
    OFF_SR: Final = 6

    # Filter + master volume.
    FC_LO: Final = 0xD415
    FC_HI: Final = 0xD416
    RES_FILT: Final = 0xD417
    MODE_VOL: Final = 0xD418

    # Read-only ADC + osc3 / env3 outputs.
    POT_X: Final = 0xD419
    POT_Y: Final = 0xD41A
    OSC3: Final = 0xD41B
    ENV3: Final = 0xD41C

    # Control register bits.
    GATE: Final = 0x01
    SYNC: Final = 0x02
    RING_MOD: Final = 0x04
    TEST: Final = 0x08
    WAVE_TRIANGLE: Final = 0x10
    WAVE_SAWTOOTH: Final = 0x20
    WAVE_PULSE: Final = 0x40
    WAVE_NOISE: Final = 0x80

    @classmethod
    def voice_base(cls, voice_idx: int) -> int:
        """Return the base address of voice `voice_idx` (0..2)."""
        return cls.BASE + voice_idx * cls.BYTES_PER_VOICE


class CIA1:
    BASE: Final = 0xDC00
    # PORT_A ($DC00) = keyboard column-select output / joystick port 2 input;
    # PORT_B ($DC01) = keyboard row input / joystick port 1 input. Joystick
    # lines are active-low: a pressed direction/fire pulls its bit to 0, idle
    # reads all-high. Bits 0-4 = up/down/left/right/fire. While a program runs
    # its own keyboard-matrix scan it drives PORT_A as output, so a read can
    # race that scan — joystick detection is best-effort.
    PORT_A: Final = 0xDC00
    PORT_B: Final = 0xDC01
    JOY_UP: Final = 0x01
    JOY_DOWN: Final = 0x02
    JOY_LEFT: Final = 0x04
    JOY_RIGHT: Final = 0x08
    JOY_FIRE: Final = 0x10
    JOY_MASK: Final = 0x1F  # low 5 bits = the four directions + fire
    TIMER_A_LO: Final = 0xDC04
    TIMER_A_HI: Final = 0xDC05
    TIMER_B_LO: Final = 0xDC06
    ICR: Final = 0xDC0D
    CRB: Final = 0xDC0F
    CRB_STOP: Final = 0x08  # the kernal's reset value: stopped, one-shot
    CRB_COUNT_TIMER_A: Final = 0x51  # start | force load | count Timer A underflows
    # ICR control words: bit 7 = 0 clears the mask bits set in 0-6, so $7F
    # masks every source; bit 7 = 1 sets them, so $81 re-arms Timer A only.
    # Masking stops the IRQ, not the underflow flag: it still latches, and the
    # kernal tail's (or a dispatcher's) $DC0D read still sees it.
    ICR_DISABLE_ALL: Final = 0x7F
    ICR_ENABLE_TIMER_A: Final = 0x81


class CIA2:
    BASE: Final = 0xDD00
    # PORT_A bit 0-1 = inverted VIC bank select (00=bank 3, 11=bank 0). The
    # upper bits drive the serial bus / RS-232 outputs, which the whole-byte
    # write below clobbers.
    PORT_A: Final = 0xDD00
    TIMER_A_LO: Final = 0xDD04
    TIMER_A_HI: Final = 0xDD05
    ICR: Final = 0xDD0D

    # Whole-byte values for PORT_A that select a given VIC bank. The 0x97
    # base (1001 0111) keeps serial-bus output lines high (idle, no device
    # active) which matches the kernal's post-init state; bits 0-1 are
    # inverted from the bank number (bank 0 = 11, bank 1 = 10, bank 2 = 01).
    # Banks 0 and 2 are the only ones with kernal char-ROM mapped at their
    # $1000 offset; the audio ring occupies bank 1 ($4000-$5FFF), which the
    # waveform scene (bitmap-only, ring stopped at setup) is free to claim —
    # see waveform._DISPLAY_BANKS.
    PORT_A_BANK_0: Final = 0x97  # bits 0-1 = 11 → VIC bank 0 ($0000-$3FFF)
    PORT_A_BANK_1: Final = 0x96  # bits 0-1 = 10 → VIC bank 1 ($4000-$7FFF)
    PORT_A_BANK_2: Final = 0x95  # bits 0-1 = 01 → VIC bank 2 ($8000-$BFFF)
    PORT_A_BANK_3: Final = 0x94  # bits 0-1 = 00 → VIC bank 3 ($C000-$FFFF)


# When VIC bank N is selected via CIA2.PORT_A, the addresses VIC fetches from
# are bank-base + the offset encoded in $D018:
#   $D018 = $14 → matrix at offset $0400, char gen at offset $1000.
# Banks 0 ($0000-$3FFF) and 2 ($8000-$BFFF) are the only ones with kernal
# char-ROM mapped at the $1000 offset, so char-mode double-buffering swaps
# CIA2.PORT_A between PORT_A_BANK_0 and PORT_A_BANK_2 and both render with the
# same $D018 = $14 layout.


class VIC_BANK_0:
    BASE: Final = 0x0000
    SCREEN: Final = 0x0400  # $D018 matrix nibble = 1
    SCREEN_ALT: Final = 0x0C00  # flicker-blend second page — see D018_HIRES_PAGE_*
    BITMAP: Final = 0x2000  # $D018 bitmap nibble = 8
    MCM_CHARSET: Final = 0x3000  # $D018 char nibble = C
    CHAR_ROM: Final = 0x1000  # $D018 char nibble = 4 (kernal-mapped)


class RamRegion(NamedTuple):
    """A span of main RAM a display mode draws from."""

    label: str
    base: int
    size: int

    @property
    def end(self) -> int:
        """The first address past it."""
        return self.base + self.size


class VIC_BANK_2:
    BASE: Final = 0x8000
    SCREEN: Final = 0x8400  # same $D018 ($14) as bank 0
    SCREEN_ALT: Final = 0x8C00  # same $D018 ($38) as bank 0's alt page
    BITMAP: Final = 0xA000  # same $D018 ($18) hires offset
    CHAR_ROM: Final = 0x9000  # kernal-mapped char-ROM in bank 2


# Flicker-blend page pair for the hires bitmap modes: bitmap pinned at the
# $2000 offset, screen matrix alternating between the $0400 and $0C00 offsets.
# Both are bank-relative, so one pair is correct in bank 0 and bank 2 alike.
#
# $0C00 rather than $0800: $0801 is where run_prg drops a PRG, so a screen page
# there would be shot through by the clear-loop / SID player upload. It is the
# same page overlays/big_text.py picked, for the same reason — which is why the
# two cannot be live at once (resolve_flicker_tolerance gates on buffer overlays).
# Page A is also the plain (non-flickering) hires layout: every bitmap engage
# in the tree installs it except waveform.py's bank-1 fallback, which needs its
# own matrix offset (waveform.D018_BANK1) to clear the SID payload. The flicker
# handler alternates away from page A and back. Bits 7-4 are the matrix offset
# in units of $0400, bit 3 puts the bitmap at bank+$2000.
D018_HIRES_PAGE_A: Final = 0x18  # matrix offset $0400, bitmap offset $2000
D018_HIRES_PAGE_B: Final = 0x38  # matrix offset $0C00, bitmap offset $2000


# The U64 emulates a 17xx-style REU with one DMA-capable controller (the REC)
# mapped at $DF00-$DF0A. Triggers move bytes between REU FPGA SRAM and the C64
# bus (main RAM or I/O space) at ~1 byte per cycle while halting the 6510. The
# REC is a single shared resource: audio (the REU pump) and video (REU-staged
# display modes) are mutually excluded at scene setup.


class REU:
    BASE: Final = 0xDF00
    STATUS: Final = 0xDF00  # read-only status / version
    COMMAND: Final = 0xDF01  # write to trigger a DMA
    C64_ADDR_LO: Final = 0xDF02  # main RAM dest/src LO
    C64_ADDR_HI: Final = 0xDF03  # main RAM dest/src HI
    REU_ADDR_LO: Final = 0xDF04  # REU offset LO (24-bit)
    REU_ADDR_MI: Final = 0xDF05  # REU offset MI
    REU_ADDR_HI: Final = 0xDF06  # REU offset HI; an Ultimate reads it back as (bank & 7) | $F8
    LENGTH_LO: Final = 0xDF07  # transfer length LO (decremented in flight!)
    LENGTH_HI: Final = 0xDF08  # transfer length HI
    IRQ_MASK: Final = 0xDF09
    ADDR_CONTROL: Final = 0xDF0A  # bits 6-7: hold-src, hold-dst; 0=both auto-inc

    # COMMAND byte composition. exec(bit 7) + FF00-disable(bit 4) + direction(bits 0-1).
    # autoload(bit 5) = OFF so src/dst auto-increment carries across triggers.
    CMD_EXEC: Final = 0x80
    CMD_FF00_OFF: Final = 0x10
    CMD_DIR_C64_TO_REU: Final = 0x00
    CMD_DIR_REU_TO_C64: Final = 0x01  # REU → main RAM (the c64cast direction)
    CMD_DIR_SWAP: Final = 0x02
    CMD_DIR_VERIFY: Final = 0x03
    CMD_FETCH_EXEC: Final = CMD_EXEC | CMD_FF00_OFF | CMD_DIR_REU_TO_C64  # $91


class ULTIMATE_AUDIO:
    """The U64's Ultimate Audio FPGA PCM sampler, mapped into cartridge I/O 2
    by the firmware's "Map Ultimate Audio $DF20-DFFF" switch (hw_provision
    enables it live+volatile per run). Seven 32-byte channel register files
    fill the page from $DF20 to its end — the register spec itself lives in
    c64cast.audio.sampler, which takes its base from here."""

    IO_BASE: Final = 0xDF20
    IO_END: Final = 0xDFFF


# I/O that c64cast drives *itself*, as inclusive ``(lo, hi)`` byte ranges.
#
# Both windows sit inside the $DE00-$DFE0 "cartridge I/O" range the PSID spec
# lets a .sid header declare an extra SID on, and which the U64 firmware lets
# an UltiSID core be based at. Two independent paths must refuse a window
# overlapping these ranges — sid_host_emu._decode_extra_sid_addr (the header
# byte a tune declares) and asid_sidmap._plan_ultisid_cores (which force-aligns
# a split core's base DOWNWARD, so a declared $DF20 becomes an emitted $DF00) —
# and they share this one tuple rather than each carrying a copy.
RESERVED_IO_WINDOWS: Final[tuple[tuple[int, int], ...]] = (
    (REU.BASE, REU.ADDR_CONTROL),
    (ULTIMATE_AUDIO.IO_BASE, ULTIMATE_AUDIO.IO_END),
)


class KERNAL:
    IRQ_HANDLER: Final = 0xEA31  # BASIC IRQ handler tail; chain to here
    IRQ_RETURN: Final = 0xEA81  # kernal IRQ register-restore + RTI (lean
    # exit: skip the kernal tail, just ack+RTI)
    DEFAULT_NMI: Final = 0xFE47  # default NMI vector target
    CHROUT: Final = 0xFFD2  # output a char to current channel
    CLR_HOME: Final = 0x93  # PETSCII code for clear-screen + home


class VECTORS:
    """RAM-shadowed jump vectors (kernal jumps through these so user code
    can patch them)."""

    IRQ: Final = 0x0314  # IRQ vector (lo/hi)
    NMI: Final = 0x0318  # NMI vector (lo/hi)


class CPU:
    """6510 processor I/O port at $0001 — bits 0-2 (LORAM/HIRAM/CHAREN)
    control which ROMs and I/O are visible in the memory map."""

    PORT: Final = 0x0001  # 6510 processor port (bank control)
    # $37 = power-on default: BASIC ROM + KERNAL ROM + I/O all mapped.
    PORT_DEFAULT: Final = 0x37
    # $36 = BASIC ROM banked out (LORAM=0); KERNAL ROM + I/O still mapped.
    # The minimum config for running SID tunes whose code/data live under
    # BASIC ROM while keeping the $EA31 kernal IRQ chain + $D4xx/CIA I/O.
    PORT_BASIC_OUT: Final = 0x36
    # $35 = BASIC + KERNAL ROM banked out (HIRAM=0 too); I/O still mapped.
    # For code/data under KERNAL ROM ($E000-$FFFF). Used by the SID player's
    # per-call banking (mirrors the U64 firmware's getBank).
    PORT_KERNAL_OUT: Final = 0x35
    # $34 = LORAM=HIRAM=0 (bank mode 4): full RAM, no $Dxxx I/O. CHAREN (bit
    # 2) is still 1 here — LORAM=HIRAM=0 is what maps RAM under the whole
    # $A000-$FFFF window instead of ROM/I/O, not a cleared CHAREN.
    # For code/data living under the I/O window ($D000-$DFFF) that must be
    # read/written as RAM.
    PORT_IO_OUT: Final = 0x34
    # $33 = $37 with CHAREN cleared: BASIC + KERNAL still mapped, but the
    # CHARACTER ROM replaces I/O at $D000-$DFFF. The only way the CPU can see
    # the charset (which is why char_rom's dump stub has to run on the C64 —
    # a host read of $D000 gets I/O). See api.build_char_rom_dump_stub.
    PORT_CHARROM: Final = 0x33


class ROM:
    """ROM windows in the C64 memory map (the bytes a ROM covers when
    mapped via CPU.PORT_DEFAULT). Used to decide when a SID tune's RAM
    is hidden behind a ROM and needs the bank config adjusted."""

    BASIC_LO: Final = 0xA000  # BASIC ROM $A000-$BFFF
    BASIC_HI: Final = 0xC000  # exclusive
    KERNAL_LO: Final = 0xE000  # KERNAL ROM $E000-$FFFF
    KERNAL_HI: Final = 0x10000  # exclusive


class SCREEN:
    RAM: Final = 0x0400  # default screen RAM ($0400-$07E7)
    COLOR_RAM: Final = 0xD800  # color RAM ($D800-$DBE7)
    BITMAP: Final = 0x2000  # hires bitmap area ($2000-$3F40)
    CHAR_ROM: Final = 0xD000  # character ROM (banked)

    W_CHARS: Final = 40
    H_CHARS: Final = 25
    N_CELLS: Final = 1000  # 40 * 25
    BITMAP_BYTES: Final = 8000  # 320 * 200 / 8
    BITMAP_W: Final = 320
    BITMAP_H: Final = 200

    # Keyboard scratch bytes.
    LAST_KEY: Final = 0x00C5  # matrix code of last key pressed (64 = none)
    KB_BUFFER_LEN: Final = 0x00C6  # NDX — count of keys in the buffer below
    KB_BUFFER: Final = 0x0277  # KEYD — decoded PETSCII keystroke FIFO (10 bytes)
    MODIFIERS: Final = 0x028D  # bit 1 = COMMODORE, 0 = SHIFT, 2 = CTRL
    CASE_SWITCH: Final = 0x0291  # bit 7 = 1 disables the C= + SHIFT charset toggle

    # Common screen codes (what goes into $0400 — not the same as PETSCII
    # for chars above 0x40; e.g. PETSCII '@' = 0x40 but screen code 0x00).
    SC_SPACE: Final = 0x20  # blank cell — invisible against bg
    SC_FULL_BLOCK: Final = 0xA0  # inverse space — fully filled in FG color


CHARSET_BYTES: Final = 2048  # 256 characters of 8 rows

SCREEN_REGION: Final = RamRegion("screen RAM", VIC_BANK_0.SCREEN, SCREEN.N_CELLS)
MCM_CHARSET_REGION: Final = RamRegion("character set", VIC_BANK_0.MCM_CHARSET, CHARSET_BYTES)
BITMAP_REGION: Final = RamRegion("hires bitmap", VIC_BANK_0.BITMAP, SCREEN.BITMAP_BYTES)


class KEYBUF:
    """Decoded PETSCII codes as they land in the kernal keyboard buffer
    (KEYD, SCREEN.KB_BUFFER / $0277), counted by NDX (SCREEN.KB_BUFFER_LEN /
    $00C6). This is exactly what the U64's CMD_KEYB opcode injects and what
    the on-C64 menu poller drains — distinct from the raw matrix scan codes
    at $00CB. The kernal folds SHIFT into the cursor codes for us
    (SHIFT+CRSR-down decodes to CRSR-up = $91, SHIFT+CRSR-right to CRSR-left
    = $9D), so the menu reads direction straight off the code with no
    separate modifier read. Only the handful the on-C64 menu navigates."""

    SPACE: Final = 0x20
    RETURN: Final = 0x0D
    CRSR_DOWN: Final = 0x11
    CRSR_UP: Final = 0x91
    CRSR_RIGHT: Final = 0x1D
    CRSR_LEFT: Final = 0x9D


# First raster line below the picture, on both PAL and NTSC: the last badline
# is 51 + 24*8 = 243 at the default YSCROLL=3, and that cell row's eighth pixel
# line is 250. A bank or page commit at 248, just past the badline, still
# changed the bitmap fetches for lines 249-250. NOT the start of vblank (vblank
# is ~line 300+ on PAL, ~13-40 on NTSC) — a narrower property than that, and
# one that stops holding if YSCROLL or the row count changes.
RASTER_VBLANK_LINE: Final = 0xFB

# Last raster line on which a bank/page commit is still invisible. The VIC
# starts fetching a frame's video matrix on its first badline (51 with the
# default YSCROLL=3), so anything committed at or before this line is fetched
# consistently for the whole picture. Kept below 51 because the flip lands a
# few instructions after the compare, and audio NMIs plus one host DMA halt can
# stretch those to about 9 PAL lines; tests/test_commit_window.py computes
# that worst case from the handlers' bytes. At 42 a flip could land on 51.
RASTER_COMMIT_LAST_SAFE_LINE: Final = 41


class U64_API:
    # /v1/machine:writemem is absent because writes go over Socket DMA, and
    # /v1/runners:sidplay because the firmware UI it draws hides VIC output
    # (see api.run_sid_player). Neither may be added here.
    READ_MEM: Final = "/v1/machine:readmem"
    RESET: Final = "/v1/machine:reset"
    REBOOT: Final = "/v1/machine:reboot"
    RUN_CRT: Final = "/v1/runners:run_crt"
    VERSION: Final = "/v1/version"
    # Firmware 3.15+; probed per connection (Ultimate64API.probe_route).
    MENU_SCREEN: Final = "/v1/machine:menu_screen"
    INPUT: Final = "/v1/machine:input"


# System clocks in Hz.
CLOCK_NTSC: Final = 1022727
CLOCK_PAL: Final = 985248


def _canonical_system(system: str) -> Literal["NTSC", "PAL"]:
    """Normalize `system` to "NTSC" or "PAL" (case-insensitive, surrounding
    whitespace tolerated — config load canonicalizes the spelling, but a
    caller handed a string from anywhere else gets no such guarantee).

    Raises ValueError for anything else, "auto" included: every derived
    timing constant (CPU clock, frame rate, CIA latch, NMI budget) is wrong
    for the actual machine if this silently picked one, so a caller holding
    an unresolved "auto" or a typo must settle it before reaching here —
    `hw_provision.resolve_system` does this against live hardware; the two
    offline-only validators (`scene_factory.validate_nmi_sample_rate`,
    `doctor._validate_audio_nmi_rate`) assume NTSC, matching
    `Ultimate64Cfg.system`'s own documented fallback.
    """
    normalized = system.strip().upper()
    if normalized == "NTSC":
        return "NTSC"
    if normalized == "PAL":
        return "PAL"
    raise ValueError(f"unrecognized system {system!r}: expected 'NTSC' or 'PAL'")


def cpu_clock(system: str) -> int:
    """Return the CPU clock in Hz for the given system ('NTSC' or 'PAL').

    Raises ValueError for anything else — see :func:`_canonical_system`.
    """
    return CLOCK_NTSC if _canonical_system(system) == "NTSC" else CLOCK_PAL


# A VIC-II frame is (cycles per raster line) x (lines per frame), so the frame
# rate follows from the CPU clock rather than being an independent constant.
# The round numbers ("50 Hz", "60 Hz") are both ~0.25% off, and that error
# compounds against the CIA latch derived from them.
CYCLES_PER_FRAME_PAL: Final = 63 * 312  # 19656
CYCLES_PER_FRAME_NTSC: Final = 65 * 263  # 17095

FRAME_HZ_PAL: Final = CLOCK_PAL / CYCLES_PER_FRAME_PAL  # 50.1246
FRAME_HZ_NTSC: Final = CLOCK_NTSC / CYCLES_PER_FRAME_NTSC  # 59.8261

# BA drops 3 cycles before a badline's 40 matrix fetches, so the 6510 can lose
# all 43.
BADLINE_STALL_CYCLES: Final = 43
BADLINES_PER_FRAME: Final = 25


def cycles_per_frame(system: str) -> int:
    """Return the PHI2 cycles in one VIC-II frame for the given system.

    Raises ValueError for anything but 'NTSC'/'PAL' — see :func:`_canonical_system`.
    """
    return CYCLES_PER_FRAME_NTSC if _canonical_system(system) == "NTSC" else CYCLES_PER_FRAME_PAL


def frame_rate(system: str) -> float:
    """Return the VIC-II frame rate in Hz for the given system.

    Raises ValueError for anything but 'NTSC'/'PAL' — see :func:`_canonical_system`.
    """
    return FRAME_HZ_NTSC if _canonical_system(system) == "NTSC" else FRAME_HZ_PAL


# The value the KERNAL's reset path leaves in CIA #1 Timer A, per standard.
# Both give ~60 Hz: the jiffy IRQ is a wall-clock service (TI$, SCNKEY, cursor
# blink), not a frame interrupt, so the KERNAL does NOT tick it at the PAL
# frame rate. That is exactly why a PAL vsync tune driven off this IRQ plays
# ~19.7% fast unless something reprograms the latch (see
# docs/architecture/sid.md -> "System timing").
KERNAL_CIA1_LATCH_PAL: Final = 0x4025  # 16421 -> 59.996 Hz
KERNAL_CIA1_LATCH_NTSC: Final = 0x4295  # 17045 -> 59.999 Hz


def kernal_cia1_latch(system: str) -> int:
    """The CIA #1 Timer A latch the KERNAL installs at reset, for `system`.

    Anything that reprograms Timer A writes this back on teardown so the jiffy
    clock, SCNKEY and the cursor blink resume at the stock rate. Raises
    ValueError for anything but 'NTSC'/'PAL' — see :func:`_canonical_system`.
    """
    return KERNAL_CIA1_LATCH_NTSC if _canonical_system(system) == "NTSC" else KERNAL_CIA1_LATCH_PAL


# A CIA timer latch is two 8-bit registers, so a derived latch above this is
# silently truncated modulo 65536 by the register write.
CIA_TIMER_LATCH_MAX: Final = 0xFFFF


def nearest_latch(rate_hz: float, system: str) -> int:
    """The CIA timer latch whose period (``latch + 1`` cycles) brings a timer
    closest to `rate_hz`: ``round(cpu_clock/rate) - 1``, unclamped.

    The one rounding the NMI timer, the load-time rate rule and
    :func:`cia1_latch_for_rate` share, so load cannot accept a rate the timer
    then arms on a different latch."""
    return round(cpu_clock(system) / rate_hz) - 1


def cia1_latch_for_rate(rate_hz: float, system: str) -> int:
    """CIA #1 Timer A latch for a consume rate: :func:`nearest_latch`,
    clamped to a valid 16-bit timer value (>= 1)."""
    if rate_hz <= 0:
        raise ValueError(f"rate must be positive, got {rate_hz}")
    return max(1, min(nearest_latch(rate_hz, system), CIA_TIMER_LATCH_MAX))


def actual_rate_for_latch(latch: int, system: str) -> float:
    """The exact rate the CIA clocks a given latch: ``cpu_clock / (latch + 1)``.
    A consumer's read head is computed from this so it matches the hardware.

    Raises ValueError for a negative latch — not reachable from
    :func:`cia1_latch_for_rate`'s own ``max(1, ...)`` floor, but a 16-bit
    timer value has no negative reading, and ``latch == -1`` would otherwise
    divide by zero rather than fail with a message that names the problem."""
    if latch < 0:
        raise ValueError(f"latch must be >= 0, got {latch}")
    return cpu_clock(system) / (latch + 1)


# The $D418 DAC NMI handler's cycle budget. HW-measured 2026-07-02 by a
# ring-prefill tone sweep on a real NTSC C64 with a TeensyROM+
# (scripts/diags/tr_nmi_rate_ceiling.py), display on at 25 badlines/frame, and
# the same onset in char and bitmap modes; see
# docs/architecture/audio.md#audiopy--audiostreamer.
NMI_HANDLER_WORST_CYCLES: Final = 68  # measured overrun onset
# The handler's STA $D418 lands up to 78 cycles after its Timer A underflow when
# a badline stretches it (HW-measured 2026-10-29 on a U64 Elite II, firmware
# 3.15a, NTSC and PAL, 10 x 7936 stores per period:
# scripts/diags/halt_shape_probe.py --store-timing). A period at or under that
# lets the next NMI nest ahead of the store, which plays one sample twice and
# skips the next: 0.92% of samples NTSC and 0.83% PAL at 75 cycles, none from 79.
NMI_STORE_WORST_CYCLES: Final = 78
NMI_STORE_MARGIN_CYCLES: Final = 2
NMI_SAFE_MIN_PERIOD_CYCLES: Final = NMI_STORE_WORST_CYCLES + NMI_STORE_MARGIN_CYCLES
NMI_CEILING_LATCH: Final = max(1, NMI_SAFE_MIN_PERIOD_CYCLES - 1)

# The live-pipeline overrun onset is ~12.5 kHz (docs/architecture/audio.md).
DEFAULT_DAC_SAMPLE_RATE: Final = 12000
# A TeensyROM+ slice locked to the sample store shrinks with the NMI period:
# at the default rate a bitmap video cannot send its frame rate through them
# (measured NTSC MultiHires: ~14 fps sent at 12 kHz and 20-byte slices, the
# clip's full 20 fps at 10 kHz and 36). REU-staged frames go out in no slices, but the
# C64's own REU copies then land late samples at the default rate, and the copies
# get less time between samples (12.0 fps, against 14.9 at 10 kHz).
LOCKED_BITMAP_DAC_SAMPLE_RATE: Final = 10000


def clamp_nmi_latch(latch: int, *, ceiling: int = NMI_CEILING_LATCH) -> int:
    """`latch` held to [``ceiling``, ``CIA_TIMER_LATCH_MAX``]: the handler
    budget and the 16-bit Timer A."""
    return max(ceiling, min(CIA_TIMER_LATCH_MAX, latch))


def nmi_latch_for_rate(rate_hz: float, system: str, *, ceiling: int = NMI_CEILING_LATCH) -> int:
    """The CIA #2 Timer A latch the $D418 DAC's NMI arms for ``rate_hz``:
    :func:`nearest_latch` held to [``ceiling``, ``CIA_TIMER_LATCH_MAX``].

    ``NmiTimer.nominal_latch`` is this. A probe of rates past the handler
    budget passes ``ceiling=1`` to arm the latch it asked for. Raises
    ValueError for a rate that is not positive, which no clamp could make
    meaningful."""
    if not rate_hz > 0:
        raise ValueError(f"rate must be positive, got {rate_hz}")
    return clamp_nmi_latch(nearest_latch(rate_hz, system), ceiling=ceiling)


# A host DMAWRITE halts the 6510 for the whole transfer, and CIA #2 is
# edge-triggered: two Timer A underflows inside one halt latch as one NMI, so
# every tick past the first is lost, not merely late. The halt costs ~1 cycle
# per byte (HW-measured 2026-08-05, scripts/diags/audio_fm_probe.py: 1.02
# us/byte on the U64, 0.97 on a TeensyROM+), so a payload kept under one NMI
# period cannot swallow an underflow. The margin covers the fixed per-write
# cost and PAL/unit variation. See
# docs/architecture/audio.md#audiopy--audiostreamer.
HALT_QUANTUM_MARGIN_CYCLES: Final = 20


def halt_quantum_bytes(period_cycles: int) -> int:
    """Largest host-DMAWRITE payload whose CPU halt still fits inside one NMI
    period of `period_cycles`, at the measured ~1 cycle/byte.

    Floored at 16 so a pathologically fast rate can't collapse the quantum to
    something that costs more in per-write overhead than it saves in halt time.
    """
    return max(16, period_cycles - HALT_QUANTUM_MARGIN_CYCLES)


def min_sample_rate(system: str) -> int:
    """Lowest sample rate whose latch still fits the 16-bit CIA timer on
    `system` (~16 Hz on both standards) — the floor :func:`nmi_rate_safety`
    refuses below, and the number its message and --doctor's hint quote."""
    return -(-cpu_clock(system) // (CIA_TIMER_LATCH_MAX + 1))


def max_safe_sample_rate(system: str) -> int:
    """Highest sample rate whose NMI period stays at/above the safe minimum
    (the measured latest $D418 store + margin) for `system`: 12784 Hz NTSC /
    12315 Hz PAL — the comfortable default sits lower."""
    return int(cpu_clock(system) // NMI_SAFE_MIN_PERIOD_CYCLES)


def nmi_rate_safety(system: str, sample_rate: int) -> tuple[Literal["ok", "error"], str]:
    """Classify an audio sample rate against what the NMI DAC consumer can arm
    on `system`. Returns ``(level, message)`` — pure (no I/O), so config
    validation, --doctor, and tests share one source of truth.

    The latch is :func:`nearest_latch`, the one ``NmiTimer.nominal_latch``
    clamps, and "error" is any rate whose latch falls outside what the
    timer will arm: a period under ``NMI_SAFE_MIN_PERIOD_CYCLES`` (NMIs queue
    below the handler worst case, and above it until the period clears the
    latest $D418 store a nested NMI plays a sample twice and skips the next)
    or a latch past the 16-bit timer. A rate the timer would clamp would
    otherwise load and play at a rate nobody asked for.
    """
    if sample_rate <= 0:
        return ("error", f"sample_rate must be positive, got {sample_rate}")
    period = cpu_clock(system) / sample_rate
    latch = nearest_latch(sample_rate, system)
    safe_max = max_safe_sample_rate(system)
    if latch > CIA_TIMER_LATCH_MAX:
        min_rate = min_sample_rate(system)
        return (
            "error",
            f"sample_rate {sample_rate} Hz → CIA #2 latch {latch} on {system}, past "
            f"the 16-bit timer. Min on {system} ≈ {min_rate} Hz.",
        )
    if period < NMI_HANDLER_WORST_CYCLES:
        return (
            "error",
            f"sample_rate {sample_rate} Hz → NMI period {period:.0f} cycles on "
            f"{system}, below the {NMI_HANDLER_WORST_CYCLES}-cycle handler worst "
            f"case: NMIs queue and pitch drops. Max safe on {system} ≈ {safe_max} Hz.",
        )
    if latch + 1 < NMI_SAFE_MIN_PERIOD_CYCLES:
        return (
            "error",
            f"sample_rate {sample_rate} Hz → NMI period {latch + 1} cycles on "
            f"{system}, too close to the {NMI_STORE_WORST_CYCLES} cycles the $D418 "
            f"store can lag its underflow: a nested NMI plays a sample twice and "
            f"skips the next, so the NMI timer arms no period under "
            f"{NMI_SAFE_MIN_PERIOD_CYCLES}. Max safe on {system} ≈ {safe_max} Hz.",
        )
    return (
        "ok",
        f"sample_rate {sample_rate} Hz → NMI period {latch + 1} cycles on "
        f"{system} (safe; the $D418 store lags ≤ {NMI_STORE_WORST_CYCLES}).",
    )


# Region IDs for write_region's dirty cache, which keys by ID rather than by
# address. IDs must be unique across all callers, reserved strides included —
# claim a fresh slot here so a collision is visible at definition time rather
# than as silent cache corruption mid-run.


class RegionID:
    # Char-mode displays (video/modes/, interstitial.py, midi_scene.py).
    SCREEN: Final = 1  # $0400 (1000 bytes)
    COLOR: Final = 2  # $D800 (1000 bytes)
    BITMAP: Final = 3  # $2000 (8000 bytes)

    # Waveform scene (waveform.py). 10 IDs reserved per base for per-voice
    # offsets: `RegionID.WAVE_BITMAP + voice_idx`.
    WAVE_BITMAP: Final = 4000  # +0..+9
    WAVE_SCREEN: Final = 4010  # +0..+9
    WAVE_COLOR: Final = 4020  # +0..+9

    # Waveform-scene metadata rows (hires display only). Each text row is one
    # cache entry for the bitmap glyphs + one for the screen-RAM color nibble;
    # the IDs are stable across paints so the delta cache absorbs unchanged
    # columns on a song change.
    WAVE_TITLE_BITMAP: Final = 4030
    WAVE_TITLE_SCREEN: Final = 4031
    WAVE_META_BITMAP: Final = 4032
    WAVE_META_SCREEN: Final = 4033
    # One-time full screen-matrix clear at _setup_hires — zeroes the spacer
    # rows the per-voice/title/meta paints don't cover.
    WAVE_SCREEN_CLEAR: Final = 4034

    # On-C64 menu overlay (overlays/menu.py). Per-panel-row IDs (+row offset,
    # panel is at most 25 rows). Bitmap displays use ROW_BITMAP + ROW_SCREEN
    # (color in the screen nibble); char displays use ROW_SCREEN + ROW_COLOR.
    MENU_ROW_BITMAP: Final = 5000  # +row 0..24
    MENU_ROW_SCREEN: Final = 5100  # +row 0..24
    MENU_ROW_COLOR: Final = 5200  # +row 0..24

    # Host-DMA double-buffer (video/modes/). The off-screen VIC bank must diff
    # against its own prior content, so bank 2 gets its own bitmap/screen IDs;
    # bank 0 reuses BITMAP/SCREEN above. Color RAM ($D800) is un-banked and
    # stays on COLOR.
    BITMAP_BANK2: Final = 6000  # $A000 (8000 bytes), VIC bank 2
    SCREEN_BANK2: Final = 6001  # $8400 (1000 bytes), VIC bank 2

    # VIC color registers a display mode pushes every frame (video/modes/).
    # Through write_region rather than a mode-side "last value" check, so a
    # write the connection may have lost is resent with the rest of the frame.
    VIC_D020: Final = 7000  # $D020: border, then bg0 (hires/petscii/blank) or bg0-bg2 (mcm)
    VIC_D021: Final = 7001  # $D021: bg0 (mhires)
