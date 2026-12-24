"""Holding a tune in place on the machine, for a pause.

Shared by the two scenes that run the C64-side SID player: `WaveformScene` and
`SidFileAudioSource`.

See docs/architecture/sid.md#sid_holdpy--pausing-a-tune-in-place.
"""

from __future__ import annotations

import time

from c64cast._pollthread import PollThread
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.hw.c64 import SID

from .sid_host_emu import SidHostEmu

_MODE_VOL_OFFSET = SID.MODE_VOL - SID.BASE
_FILTER_MODE_BITS = 0xF0

# A PLAY already running when its call is taken out writes registers until it
# returns, and one that sets the volume would undo the mute. A PLAY that
# outlasts a video frame cannot keep up with its own rate.
PLAY_RETURN_S = 0.02


class SidHold:
    """One tune, stopped between two PLAY calls and silent, and let go again."""

    def __init__(self, api: C64Backend) -> None:
        self._api = api
        self._held_at = 0.0
        self._volumes: tuple[tuple[int, int], ...] = ()

    def freeze(self, emu: SidHostEmu, poll: PollThread) -> bool:
        """Stop the tune, and `poll`, which runs `emu` in step with it. False,
        having changed nothing, for a tune that would play on."""
        if not emu.silent_without_play:
            return False
        poll.stop()
        self._volumes = tuple(
            (base + _MODE_VOL_OFFSET, emu.regs(bank)[_MODE_VOL_OFFSET])
            for bank, base in enumerate(emu.sid_bases)
        )
        mark = self._api.write_loss_mark()
        self._api.set_sid_play_enabled(False)
        self._api.flush()
        self._held_at = time.time()
        time.sleep(PLAY_RETURN_S)
        for address, value in self._volumes:
            self._api.write_regs(f"{address:04X}", value & _FILTER_MODE_BITS)
        self._flush_or_raise(mark)
        return True

    def unfreeze(self) -> float:
        """Let the tune play on. Returns how long PLAY stood still, which is
        what the clock of a host emulator following it has to be moved by."""
        mark = self._api.write_loss_mark()
        for address, value in self._volumes:
            self._api.write_regs(f"{address:04X}", value)
        self._api.set_sid_play_enabled(True)
        self._flush_or_raise(mark)
        return time.time() - self._held_at

    def _flush_or_raise(self, mark: int) -> None:
        self._api.flush()
        if self._api.writes_lost_since(mark):
            raise LinkError("the link lost a write that holds or releases the SID tune")
