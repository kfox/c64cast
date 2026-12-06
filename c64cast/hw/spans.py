"""Which bytes of a buffer have to cross the link again.

A packed-pixel frame changes in scattered bytes, so neither one write over the
whole dirty range nor one per changed byte is cheap. `changed_spans` covers the
changes with as few windows as their size allows, for a backend's
`write_spans`.
"""

from __future__ import annotations

import numpy as np

Span = tuple[int, bytes]


def changed_spans(old: np.ndarray, new: np.ndarray, base: int, window: int) -> list[Span]:
    """The (address, bytes) writes that turn `old`, stored at `base`, into
    `new`. Each starts and ends on a changed byte and, cut into `window`-byte
    pieces, takes as few pieces as any cover of the changes."""
    changed = np.flatnonzero(new != old)
    runs: list[list[int]] = []
    i = 0
    while i < len(changed):
        start = int(changed[i])
        i = int(np.searchsorted(changed, start + window))
        end = int(changed[i - 1]) + 1
        if runs and runs[-1][1] == start and (start - runs[-1][0]) % window == 0:
            runs[-1][1] = end
        else:
            runs.append([start, end])
    return [(base + start, new[start:end].tobytes()) for start, end in runs]
