"""A frame as the runs of bytes that changed since an earlier frame.

Pure functions over byte buffers: nothing here knows what the bytes draw or
which machine applies them. A payload is a header and then each run as its
offset, its length and its bytes, so a reader walking it front to back never
seeks. That layout is the contract with the 6502 applier in `run_walker.py`,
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
HEADER_BYTES = 5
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
    return HEADER_BYTES + runs * RUN_HEADER_BYTES + frame_bytes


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
    runs, before the split) lowest, and then as many as leave at most
    `max_runs`. With no `base`, or where the runs would take as much as the
    whole frame, the payload is a keyframe, which applies whatever the
    reader holds."""
    frame = _array(new)
    if base is not None:
        runs = _changed_runs(_array(base), frame, max_runs, cost)
        delta = _payload(number, base_number, 0, frame, runs, max_run_bytes)
        if len(delta) < keyframe_bytes(len(frame), max_run_bytes):
            return delta
    return _payload(number, 0, KEYFRAME, frame, [(0, len(frame))], max_run_bytes)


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


def _array(frame: Buffer) -> NDArray[np.uint8]:
    return np.frombuffer(frame, dtype=np.uint8)


def _u16(payload: bytes, at: int) -> int:
    return payload[at] | payload[at + 1] << 8


def _changed_runs(
    base: NDArray[np.uint8],
    new: NDArray[np.uint8],
    max_runs: int,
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
    merged = _gaps_to_merge(gaps[narrowest_first], changed.size, max_runs, cost)
    kept = np.sort(narrowest_first[merged:])
    starts = np.concatenate((starts[:1], starts[kept + 1]))
    ends = np.concatenate((ends[kept], ends[-1:]))
    return [(int(s), int(e)) for s, e in zip(starts, ends, strict=True)]


def _gaps_to_merge(
    gaps: NDArray[np.intp],
    changed_bytes: int,
    max_runs: int,
    cost: Callable[[int, int], float] | None,
) -> int:
    """How many of the `gaps`, narrowest first, to merge."""
    runs = len(gaps) + 1
    always = int(np.searchsorted(gaps, RUN_HEADER_BYTES, side="right"))
    least = max(always, runs - max_runs)
    if cost is None:
        return least
    merged = np.arange(least, runs)
    crossed = np.concatenate(([0], np.cumsum(gaps)))[merged]
    sizes = HEADER_BYTES + changed_bytes + crossed + (runs - merged) * RUN_HEADER_BYTES
    prices = [cost(int(size), runs - int(m)) for size, m in zip(sizes, merged, strict=True)]
    return least + int(np.argmin(prices))


def _payload(
    number: int,
    base_number: int,
    flags: int,
    frame: NDArray[np.uint8],
    spans: list[tuple[int, int]],
    max_run_bytes: int,
) -> bytes:
    pieces = [
        (offset, min(offset + max_run_bytes, end))
        for start, end in spans
        for offset in range(start, end, max_run_bytes)
    ]
    out = bytearray([number & 0xFF, base_number & 0xFF, flags])
    out += len(pieces).to_bytes(2, "little")
    for start, end in pieces:
        out += start.to_bytes(2, "little") + (end - start).to_bytes(2, "little")
        out += frame[start:end].tobytes()
    return bytes(out)
