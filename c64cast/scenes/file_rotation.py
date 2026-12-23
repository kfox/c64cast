"""The order a multi-file scene plays its files in: random, with none repeated
until every one has had its turn."""

from __future__ import annotations

import random
from collections.abc import Iterable


class FileRotation:
    def __init__(self) -> None:
        self._taken: set[str] = set()
        self._last: str | None = None

    def order(self, candidates: Iterable[str]) -> list[str]:
        """`candidates` in the order to try them: those not taken this round,
        then the rest as fallbacks. Once all have been taken a new round
        starts. The last one taken always comes last."""
        pool = list(candidates)
        if self._taken.issuperset(pool):
            self._taken.difference_update(pool)
        random.shuffle(pool)
        pool.sort(key=lambda path: (path == self._last, path in self._taken))
        return pool

    def take(self, path: str) -> None:
        """Count `path` as having had its turn, whether it played or was
        refused."""
        self._taken.add(path)
        self._last = path

    def forget(self) -> None:
        self._taken.clear()
        self._last = None
