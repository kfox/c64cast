"""A frame as the runs of bytes that changed since an earlier frame.

Pure functions over byte buffers: nothing here knows what the bytes draw or
which machine applies them. A payload is a header, then each run as its
offset, its length and its bytes, and then the frame's number again, so a
reader can tell that the end of it arrived and walk it front to back. That layout is the contract with the 6502 applier in `run_walker.py`,
which reads it through the offsets named here.

See docs/architecture/video-color.md#frame_deltapy--a-frame-as-the-runs-that-changed.
"""

from __future__ import annotations

from collections.abc import Buffer, Callable, Iterator
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

NUMBER = 0
BASE = 1
FLAGS = 2
RUN_COUNT = 3  # u16, little-endian
END = 5  # u16, little-endian: where the number is again
HEADER_BYTES = 7
END_BYTES = 1
KEYFRAME = 0x01

RUN_OFFSET = 0  # u16, little-endian
RUN_LENGTH = 2  # u16, little-endian
RUN_HEADER_BYTES = 4


@dataclass(frozen=True)
class Header:
    number: int
    base: int
    keyframe: bool
    runs: int


def keyframe_bytes(frame_bytes: int, max_run_bytes: int) -> int:
    """The size of a keyframe of a `frame_bytes` frame: the most any payload
    for it takes."""
    runs = -(-frame_bytes // max_run_bytes)
    return _size(frame_bytes, runs)


def encode(
    base: Buffer | None,
    new: Buffer,
    *,
    number: int,
    base_number: int = 0,
    max_runs: int,
    max_run_bytes: int,
    cost: Callable[[int, int], float] | None = None,
) -> bytes:
    """The payload that turns frame `base_number`, `base`, into frame
    `number`, `new`.

    The changed bytes are covered by runs merged across the smallest gaps,
    and then any run longer than `max_run_bytes` is split. A gap no longer
    than a run's header is always merged, since crossing it costs no more
    than starting another run. Past that, as many more of the smallest gaps
    are merged as make `cost` (the price of a payload of so many bytes and
    runs, after the split) lowest, and then as many as leave at most
    `max_runs`. With no `base`, or where the runs would take as much as the
    whole frame, the payload is a keyframe, which applies whatever the
    reader holds."""
    frame = _array(new)
    if base is not None:
        runs = _changed_runs(_array(base), frame, max_runs, max_run_bytes, cost)
        delta = _payload(number, base_number, 0, frame, runs, max_run_bytes)
        if len(delta) < keyframe_bytes(len(frame), max_run_bytes):
            return delta
    return _payload(number, 0, KEYFRAME, frame, [(0, len(frame))], max_run_bytes)


def place(
    data: Buffer, at: int, *, number: int, base_number: int | None, max_run_bytes: int
) -> bytes:
    """The payload for frame `number` that writes `data` from offset `at`
    on, over whatever is there. It counts as a keyframe unless it needs
    frame `base_number`."""
    flags = KEYFRAME if base_number is None else 0
    whole = _array(data)
    return _payload(
        number, base_number or 0, flags, whole, [(0, len(whole))], max_run_bytes, first_offset=at
    )


def header(payload: bytes) -> Header:
    return Header(
        number=payload[NUMBER],
        base=payload[BASE],
        keyframe=bool(payload[FLAGS] & KEYFRAME),
        runs=_u16(payload, RUN_COUNT),
    )


def runs(payload: bytes) -> Iterator[tuple[int, bytes]]:
    """Each run's offset and bytes, in payload order."""
    at = HEADER_BYTES
    for _ in range(header(payload).runs):
        offset, length = _u16(payload, at + RUN_OFFSET), _u16(payload, at + RUN_LENGTH)
        at += RUN_HEADER_BYTES
        yield offset, payload[at : at + length]
        at += length


def apply(base: Buffer, payload: bytes) -> bytes:
    """`base` with every run of `payload` written over it: the reference the
    6502 applier is held to."""
    frame = bytearray(base)
    for offset, data in runs(payload):
        frame[offset : offset + len(data)] = data
    return bytes(frame)


def _size(covered: int, runs: int) -> int:
    """The bytes a payload of `runs` runs that carry `covered` takes."""
    return HEADER_BYTES + covered + runs * RUN_HEADER_BYTES + END_BYTES


def _array(frame: Buffer) -> NDArray[np.uint8]:
    return np.frombuffer(frame, dtype=np.uint8)


def _u16(payload: bytes, at: int) -> int:
    return payload[at] | payload[at + 1] << 8


def _changed_runs(
    base: NDArray[np.uint8],
    new: NDArray[np.uint8],
    max_runs: int,
    max_run_bytes: int,
    cost: Callable[[int, int], float] | None,
) -> list[tuple[int, int]]:
    """(start, end) of each run, before any is split."""
    changed = np.flatnonzero(base != new)
    if not changed.size:
        return []
    breaks = np.flatnonzero(np.diff(changed) > 1)
    starts = np.concatenate((changed[:1], changed[breaks + 1]))
    ends = np.concatenate((changed[breaks] + 1, changed[-1:] + 1))
    gaps = starts[1:] - ends[:-1]
    narrowest_first = np.argsort(gaps, kind="stable")
    always = int(np.searchsorted(gaps[narrowest_first], RUN_HEADER_BYTES, side="right"))
    merged = max(always, len(starts) - max_runs)
    if cost is not None:
        prices = _prices(starts, ends, narrowest_first, merged, max_run_bytes, cost)
        merged += int(np.argmin(prices))
    run_starts, run_ends = _spans(starts, ends, np.sort(narrowest_first[merged:]))
    return [(int(s), int(e)) for s, e in zip(run_starts, run_ends, strict=True)]


def _spans(
    starts: NDArray[np.intp], ends: NDArray[np.intp], kept: NDArray[np.intp]
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    """The starts and ends of the runs left when only the `kept` gaps,
    ascending, are not merged."""
    return (
        np.concatenate((starts[:1], starts[kept + 1])),
        np.concatenate((ends[kept], ends[-1:])),
    )


def _prices(
    starts: NDArray[np.intp],
    ends: NDArray[np.intp],
    narrowest_first: NDArray[np.intp],
    least: int,
    max_run_bytes: int,
    cost: Callable[[int, int], float],
) -> list[float]:
    """The `cost` of the payload, after the split, with `least` of the gaps
    merged narrowest first, and then with each further one merged."""

    def pieces(length: int) -> int:
        return -(-length // max_run_bytes)

    last = len(starts) - 1
    kept = np.sort(narrowest_first[least:])
    run_starts, run_ends = _spans(starts, ends, kept)
    lengths = run_ends - run_starts
    covered = int(lengths.sum())
    count = int((-(-lengths // max_run_bytes)).sum())
    gap_list = [int(g) for g in kept]
    before = dict(zip(gap_list, [-1, *gap_list], strict=False))
    after = dict(zip(gap_list, [*gap_list[1:], last], strict=False))
    prices = [cost(_size(covered, count), count)]
    for gap in narrowest_first[least:]:
        g = int(gap)
        first, final = before[g] + 1, after[g]
        left = int(ends[g] - starts[first])
        right = int(ends[final] - starts[g + 1])
        whole = int(ends[final] - starts[first])
        covered += whole - left - right
        count += pieces(whole) - pieces(left) - pieces(right)
        if before[g] >= 0:
            after[before[g]] = final
        if final < last:
            before[final] = before[g]
        prices.append(cost(_size(covered, count), count))
    return prices


def _payload(
    number: int,
    base_number: int,
    flags: int,
    frame: NDArray[np.uint8],
    spans: list[tuple[int, int]],
    max_run_bytes: int,
    first_offset: int = 0,
) -> bytes:
    pieces = [
        (offset, min(offset + max_run_bytes, end))
        for start, end in spans
        for offset in range(start, end, max_run_bytes)
    ]
    out = bytearray([number & 0xFF, base_number & 0xFF, flags])
    size = _size(sum(end - start for start, end in pieces), len(pieces))
    out += len(pieces).to_bytes(2, "little") + (size - END_BYTES).to_bytes(2, "little")
    for start, end in pieces:
        out += (first_offset + start).to_bytes(2, "little") + (end - start).to_bytes(2, "little")
        out += frame[start:end].tobytes()
    out.append(number & 0xFF)
    return bytes(out)
