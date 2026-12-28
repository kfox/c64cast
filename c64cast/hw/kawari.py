"""A VIC-II Kawari over the cartridge bus: what it is, its palette, and its
hires modes.

The Kawari is an FPGA replacement for the VIC-II. Its extra registers sit at
$D02F-$D03F behind an unlock sequence, and its configuration — chip model,
capabilities, the 16-color RGB palette its digital output drives and the
luma, phase and amplitude its composite output draws the same 16 from — is
reachable as an "overlay" over the first 256 bytes of its video memory. The
register map is the project's own: `doc/REGISTERS.md` in randyrossi/vicii-kawari.

A stock VIC-II returns $FF from every one of those registers, so $D03F reading
anything else after the unlock, and then a chip-model byte of 0-3, is what
tells the two apart.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Protocol

from .c64 import CIA2
from .spans import Span
from .uci import MemoryBus

log = logging.getLogger(__name__)


class KawariBus(MemoryBus, Protocol):
    """A `MemoryBus` that can say when a write it took may not have landed
    (`C64Backend.write_loss_mark`)."""

    def write_loss_mark(self) -> int: ...

    def writes_lost_since(self, mark: int) -> bool: ...


DMA_COUNT = 0xD035  # lo then hi, while both ports are set to DMA
HIRES_MODE = 0xD037
# Bits 1-0 pick the 16K block of video memory a 160x200 or 640x200 picture is
# fetched from, and bit 0 alone the 32K half a 320x200 one is.
HIRES_BLOCK = 0xD038
VIDEO_MEM_1_ADDR = 0xD039  # port A address, lo then hi
VIDEO_MEM_1_VAL = 0xD03B
VIDEO_MEM_2_ADDR = 0xD03C  # port B address, lo then hi
VIDEO_MEM_FLAGS = 0xD03F

UNLOCK = b"VIC2"
LOCKED = 0xFF
FLAGS_PORT_A_INC = 0x01
FLAGS_BOTH_PORTS_DMA = 0x0F
FLAGS_OVERLAY = 0x20
# Set, it writes palette and other changes to the EEPROM. Nothing here ever
# sets it.
FLAGS_PERSIST = 0x40
FLAGS_DEACTIVATE = 0x80

OVERLAY_CHIP_MODEL = 0x1F
OVERLAY_PALETTE_RGB = 0x40  # 16 x (R, G, B, unused), 6 bits a channel
OVERLAY_LUMA = 0xA0  # 16 luma levels, 6 bits
OVERLAY_PHASE = 0xB0  # 16 phases, 256 to the turn
OVERLAY_AMPLITUDE = 0xC0  # 16 chroma amplitudes, 4 bits
OVERLAY_COMPOSITE_END = 0xD0
OVERLAY_VERSION = 0x83
OVERLAY_CAP_LO = 0x87
OVERLAY_CAP_HI = 0x88
OVERLAY_VARIANT = 0x90
OVERLAY_COPROCESSOR_START = 0x20  # lo then hi
OVERLAY_COPROCESSOR_CONTROL = 0x22
OVERLAY_COPROCESSOR_SPEED = 0x2B
VARIANT_BYTES = 16
CAP_COMPOSITE = 0x04
CAP_CONFIG_RGB = 0x08
CAP_HIRES = 0x80
CAP_HI_COPROCESSOR = 0x01
COPROCESSOR_IN_RESET = 0x01
COPROCESSOR_RUNNING = 0x00
COPROCESSOR_FULL_SPEED = 0
# How many cycles it runs in one of the C64's, at full speed.
COPROCESSOR_CLOCK_RATIO = 16
HIRES_ENABLE = 0x10
# Modes 010 and 100 in bits 7-5. Bit 3 would bring back the legacy modes' badlines,
# which only take bus cycles from the DRAM copies.
HIRES_320X200 = 0x40 | HIRES_ENABLE
HIRES_160X200 = 0x80 | HIRES_ENABLE
HIRES_OFF_TRIES = 3
CHIP_MODELS = ("6567R8", "6569R3", "6567R56A", "6569R1")
PALETTE_COLORS = 16
PALETTE_CHANNELS = PALETTE_COLORS * 3
CHANNEL_MAX = 63
PALETTE_BYTES = PALETTE_COLORS * 4
COMPOSITE_BYTES = PALETTE_COLORS * 3
LUMA_MAX = 63
PHASE_STEPS = 256
AMPLITUDE_MAX = 15
# From the RGB table through the composite registers: one copy carries both,
# so the two outputs change in the same commit. The bytes between them
# ($80-$9F) are rewritten with what the probe read, which leaves black level,
# burst and the cursor as they were; the rest there are read-only.
COMPOSITE_COPY_BYTES = OVERLAY_COMPOSITE_END - OVERLAY_PALETTE_RGB

DMA_COPY_VMEM = 1
DMA_FILL_VMEM = 4
# The source's top two address bits come from the VIC bank $DD00 selects.
DMA_COPY_DRAM = 8
# 8000 bytes take about 0.7 of a frame with badlines off; a copy still running
# after this many seconds never started.
DMA_WAIT_S = 0.25
# The first firmware whose VMEM copy can write into the overlay.
OVERLAY_COPY_FIRMWARE = (1, 16)
# Where a shot's table waits in video memory for its copy into the overlay:
# the top of VRAM, clear of $0000-$00FF, which the overlay maps.
PALETTE_SLOT = 0xFF00
# The copy `Kawari.stage_palette` sets up, as 6502 source. The double
# buffer's swap IRQ runs it in the commit that flips to a shot's first frame
# (video/modes_irq.py): that commit can come fields after the frame is armed,
# so a host write cannot be timed to it. Clobbers A.
COPY_STAGED_PALETTE_ASM = f"""
            LDA #${OVERLAY_PALETTE_RGB:02X}
            STA ${VIDEO_MEM_1_ADDR:04X}
            LDA #$00
            STA ${VIDEO_MEM_1_ADDR + 1:04X}
            LDA #${DMA_COPY_VMEM:02X}
            STA ${VIDEO_MEM_1_VAL:04X}
"""

# Where a shot's table waits in C64 RAM on its way to PALETTE_SLOT while a
# hires picture shows: VIC bank 1, clear of the DAC audio ring and of the part
# of a frame a hires mode stages below it. The table's length follows it, since only a
# Kawari whose composite registers take a write gets the longer one.
HIRES_PALETTE_STAGING = 0x7F40
HIRES_PALETTE_COUNT = HIRES_PALETTE_STAGING + COMPOSITE_COPY_BYTES
# The copy COPY_STAGED_PALETTE_ASM starts, with nothing set up ahead of it, for
# a hires picture's flip: the frame copies in between reuse every register
# `stage_palette` would have set. Clobbers A.
COPY_HIRES_PALETTE_ASM = "".join(
    f"""
            LDA {value}
            STA ${register:04X}"""
    for register, value in (
        (VIDEO_MEM_FLAGS, f"#${FLAGS_BOTH_PORTS_DMA | FLAGS_OVERLAY:02X}"),
        (VIDEO_MEM_2_ADDR, f"#${PALETTE_SLOT & 0xFF:02X}"),
        (VIDEO_MEM_2_ADDR + 1, f"#${PALETTE_SLOT >> 8:02X}"),
        (DMA_COUNT, f"${HIRES_PALETTE_COUNT:04X}"),
        (DMA_COUNT + 1, "#$00"),
        (VIDEO_MEM_1_ADDR, f"#${OVERLAY_PALETTE_RGB:02X}"),
        (VIDEO_MEM_1_ADDR + 1, "#$00"),
        (VIDEO_MEM_1_VAL, f"#${DMA_COPY_VMEM:02X}"),
    )
)

_PALETTE_OFFSETS = tuple(
    OVERLAY_PALETTE_RGB + 4 * color + channel
    for color in range(PALETTE_COLORS)
    for channel in range(3)
)
_SPARE_OFFSETS = tuple(OVERLAY_PALETTE_RGB + 4 * color + 3 for color in range(PALETTE_COLORS))
_COMPOSITE_OFFSETS = tuple(range(OVERLAY_LUMA, OVERLAY_COMPOSITE_END))
_BETWEEN_OFFSETS = tuple(range(OVERLAY_PALETTE_RGB + PALETTE_BYTES, OVERLAY_LUMA))
_COMPOSITE_MASKS = (
    (LUMA_MAX,) * PALETTE_COLORS
    + (PHASE_STEPS - 1,) * PALETTE_COLORS
    + (AMPLITUDE_MAX,) * PALETTE_COLORS
)


def to_8bit(channel: int) -> int:
    return round((channel & CHANNEL_MAX) * 255 / CHANNEL_MAX)


def to_6bit(channel: int) -> int:
    return round(channel * CHANNEL_MAX / 255)


@dataclass(frozen=True)
class KawariInfo:
    """What a Kawari said about itself when the run started. `palette_rgb` is
    16 RGB triples scaled to 8 bits a channel; `palette_spare` is the unused
    fourth byte of each color, which a copy of a whole table rewrites.

    `composite` is its 16 luma levels, then 16 phases, then 16 amplitudes,
    where the composite output takes them from registers c64cast can set;
    None where it cannot. `between` is overlay $80-$9F, which a copy of both
    tables passes over."""

    model: str
    version: tuple[int, int]
    variant: str
    cap_lo: int
    palette_rgb: tuple[tuple[int, int, int], ...]
    palette_spare: tuple[int, ...]
    composite: tuple[int, ...] | None = None
    between: tuple[int, ...] = ()
    cap_hi: int = 0

    @property
    def configurable_rgb(self) -> bool:
        return bool(self.cap_lo & CAP_CONFIG_RGB)

    @property
    def has_hires(self) -> bool:
        return bool(self.cap_lo & CAP_HIRES)

    @property
    def has_coprocessor(self) -> bool:
        return bool(self.cap_hi & CAP_HI_COPROCESSOR)


_VIC_BANKS = (
    CIA2.PORT_A_BANK_0,
    CIA2.PORT_A_BANK_1,
    CIA2.PORT_A_BANK_2,
    CIA2.PORT_A_BANK_3,
)


def dram_copy_spans(src: int, dest: int, count: int) -> list[Span]:
    """The writes that start copying `count` bytes of C64 RAM at `src` to
    video memory at `dest`, the trigger last. They select `src`'s VIC bank, so
    they are for a hires picture, which no VIC bank shows through."""
    return [
        (CIA2.PORT_A, bytes([_VIC_BANKS[src >> 14]])),
        (VIDEO_MEM_FLAGS, bytes([FLAGS_BOTH_PORTS_DMA])),
        (DMA_COUNT, count.to_bytes(2, "little")),
        (VIDEO_MEM_2_ADDR, (src & 0x3FFF).to_bytes(2, "little")),
        (VIDEO_MEM_1_ADDR, dest.to_bytes(2, "little") + bytes([DMA_COPY_DRAM])),
    ]


class Kawari:
    """The run's one way into a Kawari's extra registers.

    Every user shares port A, port B and $D03F, so two of them interleaving
    would corrupt each other's addresses; each operation holds the lock until
    it is done. Outside a hires mode it locks the registers again behind
    itself. While one shows they stay active with both ports set to DMA, which
    is what the flip IRQ's block store and copy-count test need.

    Each palette operation takes the 48 6-bit RGB channels (R, G, B for colors
    0-15) and, on a Kawari whose `info.composite` is set, the 48 composite
    values in the same layout, so both outputs change together."""

    def __init__(self, bus: KawariBus, info: KawariInfo) -> None:
        self._bus = bus
        self.info = info
        self._lock = threading.Lock()
        self._hires = False
        self._frames_held: Callable[[], AbstractContextManager[object]] = nullcontext
        self._c64_copies = False

    def with_info(self, info: KawariInfo) -> Kawari:
        """This Kawari, taken to be in the state `info` describes."""
        return Kawari(self._bus, info)

    def write_palette(
        self,
        channels: Sequence[int],
        composite: Sequence[int] | None = None,
        *,
        read_back: bool = True,
    ) -> tuple[int, ...] | None:
        """Write the palette and read it back, channels then composite values,
        or None when the Kawari would not activate, a hires copy did not finish
        or a read went unanswered. Without `read_back` it answers with what it
        wrote, or None when the link may have lost a write, and while the C64
        drives a hires picture's copies it reads nothing at all: the registers
        are already active, and the hold has waited the copies out."""
        writes = _palette_writes(channels, composite)
        bus = self._bus
        mark = bus.write_loss_mark()
        with self._lock, self._frames_held():
            if not self._c64_copies and not _activate(bus):
                return None
            # The overlay flag would redirect a frame copy still running.
            if self._hires and not self._c64_copies and not _wait_for_dma(bus):
                return None
            try:
                _write_flags(bus, FLAGS_OVERLAY)
                for offset, value in writes:
                    # The overlay port does not auto-increment on these
                    # registers, so each carries its own address.
                    _write_overlay(bus, offset, value)
                read = (
                    _read_palette(bus, writes)
                    if read_back
                    else tuple(value for _offset, value in writes)
                )
            finally:
                self._release()
        if not read_back and bus.writes_lost_since(mark):
            return None
        return read

    def stage_palette(
        self,
        channels: Sequence[int],
        stop: Callable[[], bool],
        composite: Sequence[int] | None = None,
    ) -> bool:
        """Put the palette in video memory for the copy a flip starts:
        `COPY_STAGED_PALETTE_ASM`, whose registers this sets up and which must
        hold that setup until it has run, or `COPY_HIRES_PALETTE_ASM` while a
        hires picture shows. False when the Kawari would not take it or `stop`
        cut the staging short; `drop_palette` then owes it a deactivate. Left
        active either way."""
        table = bytearray(PALETTE_BYTES)
        table[3::4] = bytes(self.info.palette_spare)
        for i, value in enumerate(channels):
            table[4 * (i // 3) + i % 3] = value & CHANNEL_MAX
        if composite is not None:
            table += bytes(self.info.between)
            table += bytes(v & mask for v, mask in zip(composite, _COMPOSITE_MASKS, strict=True))
        bus = self._bus
        with self._lock, self._frames_held():
            if self._hires:
                return not stop() and self._stage_hires_palette(bytes(table))
            if not _activate(bus):
                return False
            _write_flags(bus, FLAGS_PORT_A_INC)
            # Outside DMA this is port A's index, and a table staged but never
            # copied leaves its count there, even for the next run.
            _write_word(bus, DMA_COUNT, 0)
            _write_word(bus, VIDEO_MEM_1_ADDR, PALETTE_SLOT)
            for i, value in enumerate(table):
                # Writing past $D03B would land on port B, so each byte
                # goes to the data register on its own.
                if i % 16 == 0 and stop():
                    return False
                bus.write_memory(f"{VIDEO_MEM_1_VAL:04X}", f"{value:02X}")
            _write_flags(bus, FLAGS_BOTH_PORTS_DMA | FLAGS_OVERLAY)
            _write_word(bus, VIDEO_MEM_2_ADDR, PALETTE_SLOT)
            _write_word(bus, DMA_COUNT, len(table))
            bus.flush()
        return True

    def _stage_hires_palette(self, table: bytes) -> bool:
        """By way of C64 RAM, in one write and one copy: a write a byte to the
        data register would hold the frames back for longer than a frame."""
        bus = self._bus
        staged = table.ljust(COMPOSITE_COPY_BYTES, b"\0") + bytes([len(table)])
        bus.write_memory(f"{HIRES_PALETTE_STAGING:04X}", staged.hex())
        bus.flush()
        # `check_palette` does not read a hires palette back, so this is where
        # a write the link lost shows.
        if bus.read_memory(HIRES_PALETTE_STAGING, len(staged)) != staged:
            return False
        if not _wait_for_dma(bus):
            return False
        for address, data in dram_copy_spans(HIRES_PALETTE_STAGING, PALETTE_SLOT, len(table)):
            bus.write_memory(f"{address:04X}", data.hex())
        return _wait_for_dma(bus)

    def check_palette(
        self, channels: Sequence[int], composite: Sequence[int] | None = None
    ) -> bool:
        """Whether the palette now holds `channels` and `composite`. Not read
        back while a hires picture shows, where the reads would stall it for
        0.1 s or more."""
        writes = _palette_writes(channels, composite)
        bus = self._bus
        with self._lock:
            if self._hires:
                return True
            try:
                _write_flags(bus, FLAGS_OVERLAY)
                read = _read_palette(bus, writes)
            finally:
                _deactivate(bus)
        return read == tuple(value for _offset, value in writes)

    def drop_palette(self) -> None:
        with self._lock:
            if not self._hires:
                _deactivate(self._bus)

    def enter_hires(self, mode: int, block: int) -> bool:
        """Show `mode` from video memory block `block`, and keep the extra
        registers active until `leave_hires`. False when the Kawari would not
        activate."""
        bus = self._bus
        with self._lock:
            if not _activate(bus):
                return False
            bus.write_memory(f"{HIRES_BLOCK:04X}", f"{block:02X}")
            bus.write_memory(f"{HIRES_MODE:04X}", f"{mode:02X}")
            self._hires = True
            self._release()
        return True

    def leave_hires(self) -> None:
        """Turn the hires mode off, confirmed by a read, since it would hide
        every later scene. VIC bank 0 is selected again too: a palette can
        still be staged after the flip IRQ's teardown has selected it."""
        bus = self._bus
        with self._lock:
            if not self._hires:
                return
            self._hires = False
            bus.write_memory(f"{CIA2.PORT_A:04X}", f"{CIA2.PORT_A_BANK_0:02X}")
            if not _turn_hires_off(bus):
                log.warning("Kawari: its hires mode may still be on, hiding what follows")
            _deactivate(bus)

    def copies_driven_by_the_c64(
        self, hold: Callable[[], AbstractContextManager[object]] | None
    ) -> None:
        """While the C64 starts a hires picture's copies itself, `hold` keeps
        it off the registers for each palette write; None once it no longer
        does."""
        with self._lock:
            self._frames_held = nullcontext if hold is None else hold
            self._c64_copies = hold is not None

    def flips_held_by(self, hold: Callable[[], AbstractContextManager[object]] | None) -> None:
        """While a hires picture's flip IRQ reads video memory, `hold` keeps
        it off the registers for each palette operation; None once it no
        longer does."""
        with self._lock:
            self._frames_held = nullcontext if hold is None else hold

    @contextmanager
    def frame_copies(self) -> Iterator[None]:
        """Keep every other user off the registers while a hires frame's
        copies (`dram_copy_spans`) are set up and waited on."""
        with self._lock:
            yield

    def fill_vram(self, dest: int, count: int, value: int) -> bool:
        """Set `count` bytes of video memory from `dest` to `value`. False
        when the Kawari would not activate or the fill did not finish."""
        bus = self._bus
        with self._lock:
            if not _activate(bus):
                return False
            try:
                _write_flags(bus, FLAGS_BOTH_PORTS_DMA)
                _write_word(bus, VIDEO_MEM_1_ADDR, dest)
                _write_word(bus, DMA_COUNT, count)
                bus.write_memory(f"{VIDEO_MEM_2_ADDR:04X}", f"{value & 0xFF:02X}")
                bus.write_memory(f"{VIDEO_MEM_1_VAL:04X}", f"{DMA_FILL_VMEM:02X}")
                return _wait_for_dma(bus)
            finally:
                self._release()

    def load_vram(self, dest: int, data: bytes, staged_at: int) -> bool:
        """Put `data` in video memory at `dest` by way of C64 RAM at
        `staged_at`, which must lie within one VIC bank. Only while a hires
        picture shows, since the copy selects that bank. False when the C64
        RAM does not read back as `data` or the copy did not finish."""
        bus = self._bus
        with self._lock:
            bus.write_memory(f"{staged_at:04X}", data.hex())
            bus.flush()
            if bus.read_memory(staged_at, len(data)) != data:
                return False
            for address, value in dram_copy_spans(staged_at, dest, len(data)):
                bus.write_memory(f"{address:04X}", value.hex())
            return _wait_for_dma(bus)

    def read_vram(self, address: int) -> int | None:
        """One byte of video memory, or None when the read went unanswered."""
        bus = self._bus
        with self._lock:
            if not _activate(bus):
                return None
            try:
                _write_flags(bus, 0)
                # Port A's index, as in `stage_palette`.
                _write_word(bus, DMA_COUNT, 0)
                _write_word(bus, VIDEO_MEM_1_ADDR, address)
                bus.flush()
                data = bus.read_memory(VIDEO_MEM_1_VAL, 1)
            finally:
                self._release()
        return data[0] if data else None

    def start_coprocessor(self, address: int) -> bool:
        """Run the 6502 co-processor from video memory `address`, from its
        reset. False when the Kawari would not activate."""
        return self._set_coprocessor(
            (OVERLAY_COPROCESSOR_CONTROL, COPROCESSOR_IN_RESET),
            (OVERLAY_COPROCESSOR_START, address & 0xFF),
            (OVERLAY_COPROCESSOR_START + 1, address >> 8),
            (OVERLAY_COPROCESSOR_SPEED, COPROCESSOR_FULL_SPEED),
            (OVERLAY_COPROCESSOR_CONTROL, COPROCESSOR_RUNNING),
        )

    def stop_coprocessor(self) -> bool:
        """Hold the co-processor in reset, which a C64 reset does not do."""
        return self._set_coprocessor((OVERLAY_COPROCESSOR_CONTROL, COPROCESSOR_IN_RESET))

    def _set_coprocessor(self, *registers: tuple[int, int]) -> bool:
        bus = self._bus
        with self._lock:
            if not _activate(bus):
                return False
            try:
                _write_flags(bus, FLAGS_OVERLAY)
                for offset, value in registers:
                    _write_overlay(bus, offset, value)
            finally:
                self._release()
        return True

    def _release(self) -> None:
        if self._hires:
            _write_flags(self._bus, FLAGS_BOTH_PORTS_DMA)
            self._bus.flush()
        else:
            _deactivate(self._bus)


def _palette_writes(
    channels: Sequence[int], composite: Sequence[int] | None
) -> list[tuple[int, int]]:
    writes = [
        (offset, value & CHANNEL_MAX)
        for offset, value in zip(_PALETTE_OFFSETS, channels, strict=True)
    ]
    if composite is not None:
        writes += [
            (offset, value & mask)
            for offset, value, mask in zip(
                _COMPOSITE_OFFSETS, composite, _COMPOSITE_MASKS, strict=True
            )
        ]
    return writes


def _read_palette(bus: MemoryBus, writes: Sequence[tuple[int, int]]) -> tuple[int, ...] | None:
    masks = [CHANNEL_MAX] * PALETTE_CHANNELS + list(_COMPOSITE_MASKS)
    read = []
    for (offset, _value), mask in zip(writes, masks, strict=False):
        value = _overlay_byte(bus, offset)
        if value is None:
            return None
        read.append(value & mask)
    return tuple(read)


def _write_word(bus: MemoryBus, address: int, value: int) -> None:
    bus.write_memory(f"{address:04X}", f"{value & 0xFF:02X}{value >> 8:02X}")


def _write_flags(bus: MemoryBus, flags: int) -> None:
    bus.write_memory(f"{VIDEO_MEM_FLAGS:04X}", f"{flags:02X}")


def _deactivate(bus: MemoryBus) -> None:
    _write_flags(bus, FLAGS_DEACTIVATE)
    bus.flush()


def _wait_for_dma(bus: MemoryBus) -> bool:
    """Whether the copy or fill just started has finished: its count
    registers read zero once it has."""
    bus.flush()
    deadline = time.monotonic() + DMA_WAIT_S
    while True:
        left = bus.read_memory(DMA_COUNT, 2)
        if left == b"\0\0":
            return True
        if time.monotonic() >= deadline:
            log.debug("Kawari: a DMA still had %r to go", left)
            return False


def _overlay_byte(bus: MemoryBus, offset: int) -> int | None:
    bus.write_memory(f"{VIDEO_MEM_1_ADDR:04X}", f"{offset:02X}00")
    # On an Ultimate the write rides the DMA socket and the read is REST, so
    # the read could otherwise overtake it.
    bus.flush()
    data = bus.read_memory(VIDEO_MEM_1_VAL, 1)
    return data[0] if data else None


def _activate(bus: MemoryBus) -> bool:
    """Make the extra registers answer: True for a Kawari, False for a stock
    VIC-II or no answer.

    The registers keep their state through a C64 reset, so a run can find
    them already active. Unlocking them then is not harmless: each unlock byte
    lands as a flags write, and 'V' and 'I' carry the persist bit. Only a
    $D03F that reads $FF gets the sequence. On hardware the first sequence
    after a deactivate does not take, while the second always has; a stock
    VIC-II reads $FF through both. One unanswered read is asked again."""
    sequences_left = 2
    for _read in range(sequences_left + 2):
        flags = bus.read_memory(VIDEO_MEM_FLAGS, 1)
        if not flags:
            continue
        if flags[0] != LOCKED:
            return True
        if not sequences_left:
            return False
        sequences_left -= 1
        for ch in UNLOCK:
            bus.write_memory(f"{VIDEO_MEM_FLAGS:04X}", f"{ch:02X}")
        bus.flush()
    return False


def probe(bus: KawariBus) -> Kawari | None:
    """The run's `Kawari` when the C64's VIC is one that answers, else None.

    A hires mode an earlier run or program left on survives a C64 reset, and
    nothing c64cast draws shows through one, so it is turned off here. So does
    a co-processor program, which could go on writing to video memory. The
    extra registers are locked again before returning, and nothing is written
    with the persist flag, so the Kawari's saved settings are untouched.
    """
    if not _activate(bus):
        log.debug("Kawari: $D03F stayed locked, not a Kawari")
        return None
    try:
        info = _read_info(bus)
        if info is not None:
            if info.has_coprocessor:
                _write_overlay(bus, OVERLAY_COPROCESSOR_CONTROL, COPROCESSOR_IN_RESET)
            _clear_hires(bus)
    finally:
        _deactivate(bus)
    return None if info is None else Kawari(bus, info)


def _read_info(bus: MemoryBus) -> KawariInfo | None:
    _write_flags(bus, FLAGS_OVERLAY)
    model = _overlay_byte(bus, OVERLAY_CHIP_MODEL)
    if model is None or model >= len(CHIP_MODELS):
        log.debug("Kawari: chip-model register read %r, not a Kawari", model)
        return None
    channels = [_overlay_byte(bus, offset) for offset in _PALETTE_OFFSETS]
    spare = [_overlay_byte(bus, offset) for offset in _SPARE_OFFSETS]
    version = [_overlay_byte(bus, OVERLAY_VERSION + i) for i in range(2)]
    cap_lo = _overlay_byte(bus, OVERLAY_CAP_LO)
    cap_hi = _overlay_byte(bus, OVERLAY_CAP_HI)
    variant = [_overlay_byte(bus, OVERLAY_VARIANT + i) for i in range(VARIANT_BYTES)]
    answers = [*channels, *spare, *version, cap_lo, cap_hi, *variant]
    if any(v is None for v in answers):
        log.debug("Kawari: an overlay byte went unanswered")
        return None
    scaled = [to_8bit(c) for c in channels if c is not None]
    name = bytes(v for v in variant if v is not None).split(b"\0")[0]
    composite = _read_composite(bus) if (cap_lo or 0) & CAP_COMPOSITE else None
    return KawariInfo(
        model=CHIP_MODELS[model],
        version=(version[0] or 0, version[1] or 0),
        variant=name.decode("latin-1"),
        cap_lo=cap_lo or 0,
        palette_rgb=tuple(
            (scaled[i], scaled[i + 1], scaled[i + 2]) for i in range(0, len(scaled), 3)
        ),
        palette_spare=tuple(v for v in spare if v is not None),
        composite=None if composite is None else composite[0],
        between=() if composite is None else composite[1],
        cap_hi=cap_hi or 0,
    )


def _read_composite(bus: MemoryBus) -> tuple[tuple[int, ...], tuple[int, ...]] | None:
    """The composite values and the bytes between the two tables, where the
    composite output takes its colors from registers a write reaches; None
    elsewhere.

    CAP_LO's configurable-luma bit ($10) cannot say: through firmware 1.20 it
    reads 0 on every build (vicii-kawari #36), and a write lands only while
    the EEPROM bank names the running chip model. So one register is written
    and read back: the phase of the color with the least amplitude, a gray's
    on every stock table, where a change shows nothing. A build without the
    registers answers a read of one with whatever it last put on the bus, so
    the register itself is read just before."""
    values = [_overlay_byte(bus, offset) for offset in _COMPOSITE_OFFSETS]
    between = [_overlay_byte(bus, offset) for offset in _BETWEEN_OFFSETS]
    if any(v is None for v in (*values, *between)):
        return None
    composite = tuple(
        v & mask for v, mask in zip(values, _COMPOSITE_MASKS, strict=True) if v is not None
    )
    amplitudes = composite[2 * PALETTE_COLORS :]
    offset = OVERLAY_PHASE + amplitudes.index(min(amplitudes))
    original = _overlay_byte(bus, offset)
    if original is None:
        return None
    _write_overlay(bus, offset, original ^ 0x80)
    taken = _overlay_byte(bus, offset) == original ^ 0x80
    _write_overlay(bus, offset, original)
    if not taken:
        log.debug("Kawari: its composite registers did not take a write")
        return None
    return composite, tuple(v for v in between if v is not None)


def _write_overlay(bus: MemoryBus, offset: int, value: int) -> None:
    bus.write_memory(f"{VIDEO_MEM_1_ADDR:04X}", f"{offset:02X}00{value:02X}")


def _turn_hires_off(bus: MemoryBus) -> bool:
    for _attempt in range(HIRES_OFF_TRIES):
        if not _activate(bus):
            return False
        bus.write_memory(f"{HIRES_MODE:04X}", "0000")
        bus.flush()
        if bus.read_memory(HIRES_MODE, 1) == b"\0":
            return True
    return False


def _clear_hires(bus: MemoryBus) -> None:
    mode = bus.read_memory(HIRES_MODE, 1)
    if mode and mode[0] != 0:
        log.info("Kawari: hires mode $%02X was left on; turning it off", mode[0])
        bus.write_memory(f"{HIRES_MODE:04X}", "00")
