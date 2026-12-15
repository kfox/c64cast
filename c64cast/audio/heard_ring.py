"""What the 4-bit DAC is playing, read back for the FFT overlays.

The C64's ring cannot be read back fast enough to draw from, so the host keeps
the bytes it sent. `AudioStreamer` knows how far behind the newest of them the
NMI reads, and asks for the window that ends there. See
docs/architecture/audio.md#get_recent_samples--what-is-being-heard.
"""

from __future__ import annotations

import numpy as np


class HeardRing:
    """The newest ``capacity`` DAC bytes sent, in playing order. Not locked:
    the caller holds the lock its read position is measured under."""

    def __init__(self, capacity: int, neutral: int, levels: np.ndarray) -> None:
        self._neutral = neutral
        self._levels = levels
        self._bytes = np.full(capacity, neutral, dtype=np.uint8)
        self._end = 0

    def clear(self) -> None:
        self._bytes[:] = self._neutral
        self._end = 0

    def append(self, data: bytes) -> None:
        n = len(data)
        self._bytes[self._slots(self._end, n)] = np.frombuffer(data, dtype=np.uint8)
        self._end += n

    def silence_newest(self, n: int) -> None:
        self._bytes[self._slots(self._end - n, n)] = self._neutral

    def window(self, behind: int, n: int) -> np.ndarray:
        """The ``n`` samples ending ``behind`` bytes before the newest, oldest
        first. ``behind + n`` must fit the capacity."""
        played: np.ndarray = self._levels[self._bytes[self._slots(self._end - behind - n, n)]]
        return played

    def _slots(self, start: int, n: int) -> np.ndarray:
        return np.arange(start, start + n) % self._bytes.size
