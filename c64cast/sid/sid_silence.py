"""Register values that keep a SID running without letting it be heard.

A pause of a live scene (MIDI, ASID) has nothing to hold still: the player or
the host carries on. So the chip carries on too, gates and envelopes included,
with every register write passed through here first, and the resume only has to
write the true values back.

See docs/architecture/sid.md#sid_silencepy--a-sid-that-runs-unheard.
"""

from __future__ import annotations

from collections.abc import Sequence

from c64cast.hw.c64 import SID

_WAVEFORM_BITS = SID.WAVE_TRIANGLE | SID.WAVE_SAWTOOTH | SID.WAVE_PULSE | SID.WAVE_NOISE
_CONTROL_OFFSETS = frozenset(
    voice * SID.BYTES_PER_VOICE + SID.OFF_CONTROL for voice in range(SID.N_VOICES)
)
_MODE_VOL_OFFSET = SID.MODE_VOL - SID.BASE


def silenced(offset: int, value: int) -> int:
    """What to write to the register at `offset` from the chip's base in place
    of `value`."""
    if offset == _MODE_VOL_OFFSET:
        return 0
    if offset in _CONTROL_OFFSETS:
        # A 6581 leaks its voices at volume 0, so the waveforms go as well.
        return value & ~_WAVEFORM_BITS & 0xFF
    return value


def silenced_run(offset: int, values: Sequence[int]) -> bytes:
    """`silenced` for consecutive registers starting at `offset`."""
    return bytes(silenced(offset + i, value) for i, value in enumerate(values))
