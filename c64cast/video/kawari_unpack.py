"""A frame as copies from the one on screen, and the co-processor program
that unpacks it inside a VIC-II Kawari.

`pack` finds the copies with LZ4, whose dictionary is the frame on screen, and
rewrites them for the 6502 program `Unpacker.program` builds. The two frames
sit 32 KiB apart in video memory, so an offset from one to the other means the
same whichever of them is the target.

A payload is a run of sequences, each:

- a token: the literal count in the high nibble, the match length less
  `MIN_MATCH` in the low one, either 15 when more length bytes follow;
- the literal count's further bytes, each added until one is not 255;
- the literals;
- 0 when the target already holds the match, else the distance back to it
  subtracted from 64 KiB, high byte first;
- the match length's further bytes.

The frame's own length ends it, so the last sequence stops at its literals.

See docs/architecture/video-color.md#kawari_unpackpy--frames-the-co-processor-unpacks.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import NamedTuple

import lz4.block
import numpy as np

from c64cast.hw.asm6502 import assemble

# How far apart in video memory the frame on screen and its target start.
FRAME_DISTANCE = 0x8000
MIN_MATCH = 4
_NIBBLE_MAX = 15
_COMPRESSION_LEVEL = 9
# Shorter than this, a stretch the target already holds costs the
# co-processor less as part of the copy around it than as a sequence of its own.
_MIN_KEPT = 8
_PAD_TRIES = 4
# How far past the frame's end a payload unpacked over its own target ends. The
# payload still unread is longer than the picture still unwritten by no more
# than its length bytes, one in 255 of a frame, so the program never overwrites
# what it has yet to read.
IN_PLACE_MARGIN = 160
# What each step of the program takes, page crossings included.
_FRAME_CYCLES = 500
_SEQUENCE_CYCLES = 95
_LENGTH_CYCLES = 60
_LITERAL_CYCLES = 26
_COPIED_CYCLES = 19
_PAYLOAD_BYTE_CYCLES = 0.5
JOB_BYTES = 4  # payload address lo and hi, target address hi, frame number


class _Sequence(NamedTuple):
    literals: bytes
    distance: int
    length: int  # 0 for the last, which has no match


class _Kept:
    """The stretches of a frame its target already holds, up to `limit`."""

    def __init__(self, new: bytes, target: bytes, limit: int):
        same = np.frombuffer(new, np.uint8) == np.frombuffer(target, np.uint8)
        same[limit:] = False
        self._next_different = _next_index(~same)
        self._next_same = _next_index(same)

    def pieces(self, start: int, end: int) -> list[tuple[bool, int]]:
        """The match over `start`-`end` as (kept, length) pieces, none
        shorter than MIN_MATCH."""
        pieces = []
        done = at = start
        while at < end:
            at = self._next_same[at]
            stop = min(self._next_different[at], end)
            first = at if at == done else max(at, done + MIN_MATCH)
            last = stop if stop == end else min(stop, end - MIN_MATCH)
            if last - first >= _MIN_KEPT:
                if first > done:
                    pieces.append((False, first - done))
                pieces.append((True, last - first))
                done = last
            at = max(stop, at)
        if done < end:
            pieces.append((False, end - done))
        return pieces


def _next_index(flags: np.ndarray) -> list[int]:
    """For each index, and one past the last, the first at or after it that
    is set, or the length."""
    size = len(flags)
    found = np.full(size + 1, size)
    hits = np.flatnonzero(flags)
    found[hits] = hits
    return np.minimum.accumulate(found[::-1])[::-1].tolist()


def pack(shown: bytes | None, new: bytes, target: bytes | None, *, in_place: bool) -> bytes:
    """The payload that unpacks to `new`, given the frame on screen and the
    one its target holds, either None when that is not known. `in_place` is
    for a payload that ends `IN_PLACE_MARGIN` past its own target's end."""
    size = len(new)
    sequences = list(_sequences(_compress(shown, new)))
    if target is not None:
        if not in_place:
            return _encode(sequences, _Kept(new, target, size))
        room = len(_encode(sequences, None))
        while room < size:
            # What the payload covers of its target is not there to be kept.
            payload = _encode(sequences, _Kept(new, target, size + IN_PLACE_MARGIN - room))
            if len(payload) <= room:
                return payload
            room = len(payload)
    return _encode(sequences, None)


def _compress(shown: bytes | None, new: bytes) -> bytes:
    """`new` as an LZ4 block over `shown`. What lies between the two frames in
    video memory is not known here, so a block that copied from there comes
    out different when that changes, and is not used."""
    if shown is not None:
        rng = np.random.default_rng(0)
        for _attempt in range(_PAD_TRIES):
            between = rng.integers(0, 256, FRAME_DISTANCE - len(shown), dtype=np.uint8)
            block = _lz4(new, shown + between.tobytes())
            changed = shown + (~between).tobytes()
            if lz4.block.decompress(block, uncompressed_size=len(new), dict=changed) == new:
                return block
    return _lz4(new, b"")


def _lz4(new: bytes, dictionary: bytes) -> bytes:
    return lz4.block.compress(
        new,
        mode="high_compression",
        compression=_COMPRESSION_LEVEL,
        store_size=False,
        dict=dictionary,
    )


def _sequences(block: bytes) -> Iterator[_Sequence]:
    at = 0
    while True:
        token = block[at]
        count, at = _length(block, at + 1, token >> 4)
        literals = block[at : at + count]
        at += count
        if at == len(block):
            yield _Sequence(literals, 0, 0)
            return
        distance = block[at] | block[at + 1] << 8
        extra, at = _length(block, at + 2, token & _NIBBLE_MAX)
        yield _Sequence(literals, distance, extra + MIN_MATCH)


def _encode(sequences: list[_Sequence], kept: _Kept | None) -> bytes:
    out = bytearray()
    written = 0
    for literals, distance, length in sequences:
        start = written + len(literals)
        written = start + length
        pieces = kept.pieces(start, written) if kept is not None else [(False, length)]
        back = (0x10000 - distance).to_bytes(2, "big") if length else b""
        for in_target, count in pieces if length else [(False, 0)]:
            extra = max(count - MIN_MATCH, 0)
            out.append(min(len(literals), _NIBBLE_MAX) << 4 | min(extra, _NIBBLE_MAX))
            out += _further(len(literals)) + literals
            literals = b""
            out += b"\0" if in_target else back
            out += _further(extra)
    return bytes(out)


def _further(count: int) -> bytes:
    if count < _NIBBLE_MAX:
        return b""
    whole, rest = divmod(count - _NIBBLE_MAX, 255)
    return b"\xff" * whole + bytes([rest])


def unpack_cycles(payload: bytes, frame_bytes: int) -> float:
    """The co-processor cycles, or a few percent more, that `payload` takes."""
    cycles = _FRAME_CYCLES + len(payload) * _PAYLOAD_BYTE_CYCLES
    at = written = 0
    while True:
        token = payload[at]
        start = at + 1
        literals, at = _length(payload, start, token >> 4)
        cycles += (at - start) * _LENGTH_CYCLES + literals * _LITERAL_CYCLES
        at += literals
        written += literals
        if written >= frame_bytes:
            return cycles
        kept = payload[at] == 0
        start = at + (1 if kept else 2)
        extra, at = _length(payload, start, token & _NIBBLE_MAX)
        length = extra + MIN_MATCH
        written += length
        cycles += _SEQUENCE_CYCLES + (at - start) * _LENGTH_CYCLES
        if not kept:
            cycles += length * _COPIED_CYCLES
        if written >= frame_bytes:
            return cycles


def _length(payload: bytes, at: int, nibble: int) -> tuple[int, int]:
    """The count a token's `nibble` starts, with its further bytes from
    `at`, and where they end."""
    total = nibble
    more = nibble == _NIBBLE_MAX
    while more:
        total += payload[at]
        more = payload[at] == 255
        at += 1
    return total, at


@dataclass(frozen=True)
class Unpacker:
    """The program that unpacks each payload whose job reaches one of `jobs`.

    A job is `JOB_BYTES` long, its number last. The program takes the job
    numbered one more than the byte at `done`, and stores that number there
    once the frame is whole. While it waits it keeps reading `done`, so
    whoever skips a number can store the one before the next. It runs from
    the byte after `done`.

    It uses no zero page and no stack, which are the first lines of the
    picture in one of a 320x200 mode's two blocks, so its variables are the
    operands of its own instructions."""

    frame_bytes: int
    jobs: tuple[int, ...]
    done: int

    @property
    def start(self) -> int:
        return self.done + 1

    def image(self, number: int) -> bytes:
        """What to load at `done` for the next job to be `number` + 1."""
        return bytes([number]) + self.program()

    def program(self) -> bytes:
        return assemble(_source(self.frame_bytes, self.jobs, self.done), self.start)


# Every instruction that reads the payload, each through its own operand.
_READERS = (
    "read_token",
    "read_literal",
    "read_literal_count",
    "read_high",
    "read_low",
    "read_match_length",
    "read_kept_length",
)
# Where the program goes on after the payload crosses a page.
_RESUMES = (
    "have_token",
    "have_literal",
    "have_literal_count",
    "have_high",
    "have_low",
    "have_match_length",
    "keep",
    "have_kept_length",
)


def _source(frame_bytes: int, jobs: tuple[int, ...], done: int) -> str:
    first, last = jobs[0], jobs[-1]
    assert first & 0xFF == last & 0xFF, "the jobs differ in their high byte only"

    def crossed(resume: str) -> str:
        return f"""
            LDY #${_RESUMES.index(resume):02X}
            JMP next_page"""

    last_page_bytes = frame_bytes & 0xFF
    end_test = maybe_end = ""
    if last_page_bytes:
        end_test = f"""
            CPX #${last_page_bytes:02X}
            BEQ maybe_end"""
        maybe_end = """
        maybe_end:
            LDA write_literal+$02
            CLC
            ADC #$01
            CMP end_page+$01
            BNE read_high
            JMP finish"""
    set_pages = "".join(f"\n            STA {reader}+$02" for reader in _READERS)
    next_pages = "".join(f"\n            INC {reader}+$02" for reader in _READERS)
    return f"""
        idle:
            LDX ${done:04X}
            INX
            CPX ${first + 3:04X}
            BEQ at_first
            CPX ${last + 3:04X}
            BNE idle
            LDA #${last >> 8:02X}
            BNE take
        at_first:
            LDA #${first >> 8:02X}
        take:
            STA job_low+$02
            STA job_high+$02
            STA job_target+$02
            STX number+$01
        job_low:
            LDY ${first:04X}
        job_high:
            LDA ${first + 1:04X}{set_pages}
        job_target:
            LDA ${first + 2:04X}
            STA write_literal+$02
            STA write_match+$02
            CLC
            ADC #${-(-frame_bytes // 0x100):02X}
            STA end_page+$01
            LDX #$00
            JMP read_token

        literal_page:
            INC write_literal+$02
            INC write_match+$02
            LDA write_literal+$02
        end_page:
            CMP #$00
            BNE literal_written
        finish:
            LDA #$00
            STA left_high+$01
            STA more+$01
        number:
            LDA #$00
            STA ${done:04X}
            JMP idle

        read_token:
            LDA $FF00,Y
            INY
            BEQ token_crossed
        have_token:
            STA token+$01
            LSR A
            LSR A
            LSR A
            LSR A
            BEQ literals_done
            STA left
            CMP #${_NIBBLE_MAX:02X}
            BEQ read_literal_count
        read_literal:
            LDA $FF00,Y
        write_literal:
            STA $FF00,X
            INY
            BEQ literal_crossed
        have_literal:
            INX
            BEQ literal_page
        literal_written:
            DEC left
            BNE read_literal
        left_high:
            LDA #$00
            BEQ literals_done
            DEC left_high+$01
            JMP read_literal

        token_crossed:{crossed("have_token")}
        literal_crossed:{crossed("have_literal")}

        read_literal_count:
            LDA $FF00,Y
            INY
            BNE have_literal_count{crossed("have_literal_count")}
        have_literal_count:
            STA further+$01
            CLC
            ADC left
            STA left
            BCC further
            INC left_high+$01
        further:
            LDA #$00
            CMP #$FF
            BEQ read_literal_count
            LDA left
            BNE counted
            DEC left_high+$01
        counted:
            JMP read_literal

{maybe_end}
        high_crossed:{crossed("have_high")}
        low_crossed:{crossed("have_low")}
        to_keep:
            INY
            BNE keep{crossed("keep")}

        literals_done:{end_test}
        read_high:
            LDA $FF00,Y
            BEQ to_keep
            INY
            BEQ high_crossed
        have_high:
            CLC
            ADC write_match+$02
            STA read_match+$02
        read_low:
            LDA $FF00,Y
            STA read_match+$01
            INY
            BEQ low_crossed
        have_low:
        token:
            LDA #$00
            AND #$0F
            CMP #${_NIBBLE_MAX:02X}
            BEQ long_match
            ADC #${MIN_MATCH:02X}
        copy:
            STY payload+$01
            TAY
        read_match:
            LDA $FF00,X
        write_match:
            STA $FF00,X
            INX
            BEQ match_page
        match_written:
            DEY
            BNE read_match
        payload:
            LDY #$00
        more:
            LDA #$00
            BNE read_match_length
            JMP read_token

        long_match:
            STA more+$01
            LDA #${_NIBBLE_MAX + MIN_MATCH:02X}
            BNE copy
        match_page:
            INC read_match+$02
            INC write_literal+$02
            INC write_match+$02
            LDA write_match+$02
            CMP end_page+$01
            BNE match_written
            JMP finish
        read_match_length:
            LDA $FF00,Y
            INY
            BNE have_match_length{crossed("have_match_length")}
        have_match_length:
            CMP #$FF
            BEQ copy
            STA left
            LDA #$00
            STA more+$01
            LDA left
            BNE copy
            JMP read_token

        keep:
            LDA token+$01
            AND #$0F
            CMP #${_NIBBLE_MAX:02X}
            BEQ long_keep
            ADC #${MIN_MATCH:02X}
            BNE keep_some
        long_keep:
            STA more+$01
            LDA #${_NIBBLE_MAX + MIN_MATCH:02X}
        keep_some:
            STA left
            TXA
            CLC
            ADC left
            TAX
            BCC kept
            INC write_literal+$02
            INC write_match+$02
            LDA write_match+$02
            CMP end_page+$01
            BNE kept
            JMP finish
        kept:
            LDA more+$01
            BNE read_kept_length
            JMP read_token
        read_kept_length:
            LDA $FF00,Y
            INY
            BNE have_kept_length{crossed("have_kept_length")}
        have_kept_length:
            CMP #$FF
            BEQ keep_some
            STA left
            LDA #$00
            STA more+$01
            LDA left
            JMP keep_some

        next_page:{next_pages}
            STA in_a+$01
            LDA resume_low,Y
            STA resume+$01
            LDA resume_high,Y
            STA resume+$02
            LDY #$00
        in_a:
            LDA #$00
        resume:
            JMP $FFFF
        resume_low:
            .byte {", ".join(f"<{label}" for label in _RESUMES)}
        resume_high:
            .byte {", ".join(f">{label}" for label in _RESUMES)}
        left:
            .byte $00
    """
