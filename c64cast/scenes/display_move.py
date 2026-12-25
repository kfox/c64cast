"""Changing the display mode of a scene that is running.

See docs/architecture/scenes.md#display_movepy--changing-a-running-scenes-display-mode.
"""

from __future__ import annotations

import logging

from c64cast._teardown import run_teardown_steps
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_handlers import REU_PUMP_CHUNK_SIZE_HEAVY_BUS
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.hw.delivery import write_confirmed
from c64cast.hw.irq_unhook import release_leaked_raster_irq
from c64cast.video.modes import BitmapDisplayMode, DisplayMode
from c64cast.video.modes_irq import reu_pump_skips_irq_hook

log = logging.getLogger(__name__)

SETUP_TRIES = 2


def pump_chunk_size(mode: DisplayMode | None) -> int | None:
    """Bitmap modes already halt the bus in long bursts that cost the NMI
    ticks, so their pump DMAs stay short; char modes keep the default. The
    CIA #1 latch scales with the chunk, so the byte rate does not change."""
    return REU_PUMP_CHUNK_SIZE_HEAVY_BUS if isinstance(mode, BitmapDisplayMode) else None


class _Pump:
    """The REU audio pump, when one carries the scene's sound, across a move:
    parked before a mode is torn down, put back once one is up. A pump that
    fails either way is taken off the machine and the scene plays on silent."""

    def __init__(self, audio: AudioStreamer | None) -> None:
        self._audio = audio if audio is not None and audio.pump_running else None
        self._was_paused = self._audio is not None and self._audio.output_paused

    def park(self, mode: DisplayMode) -> bool:
        if self._audio is None:
            return True
        try:
            self._audio.pause_output()
        except Exception as e:
            self._silence(e, dispatcher_owns_irq=reu_pump_skips_irq_hook(mode))
            return False
        return True

    def carry_on_over(self, mode: DisplayMode) -> Exception | None:
        """Play on, as far as a pause already in force lets it. An error
        leaves the pump parked or half hooked, for `drop`."""
        if self._audio is None:
            return None
        try:
            self._audio.rehook_reu_pump(
                chunk_size=pump_chunk_size(mode),
                dispatcher_owns_irq=reu_pump_skips_irq_hook(mode),
            )
            if not self._was_paused:
                self._audio.resume_output()
        except Exception as e:
            return e
        return None

    def drop(self, err: Exception, *, dispatcher_owns_irq: bool) -> None:
        if self._audio is not None:
            self._silence(err, dispatcher_owns_irq=dispatcher_owns_irq)

    def _silence(self, err: Exception, *, dispatcher_owns_irq: bool) -> None:
        audio, self._audio = self._audio, None
        assert audio is not None
        audio.silence_pump(err, dispatcher_owns_irq=dispatcher_owns_irq)
        if not self._was_paused:
            audio.resume_output()


def _take_down(api: C64Backend, mode: DisplayMode) -> bool:
    """False when a dispatcher the mode hooked may still own $0314. One that
    hooked none is not asked about: a SID player may own the vector."""
    hooked = mode.hooks_irq
    run_teardown_steps(log, type(mode).__name__, [("display change", lambda: mode.teardown(api))])
    return not hooked or release_leaked_raster_irq(api, log, "display change")


def _bring_up(api: C64Backend, mode: DisplayMode) -> bool:
    for _ in range(SETUP_TRIES):
        try:
            if write_confirmed(api, lambda: mode.setup(api), tries=1):
                return True
            log.warning("display %s: the link lost part of its setup", mode.name)
        except Exception as e:
            log.warning("display %s: setup failed: %s", mode.name, e)
        _take_down(api, mode)
    return False


def move_display(
    api: C64Backend, audio: AudioStreamer | None, old: DisplayMode, new: DisplayMode
) -> bool:
    """Take ``old`` down and set ``new`` up on a machine whose sound goes on.
    ``audio`` is the $D418 streamer playing it, if one is. Only a REU pump
    stops meanwhile: it shares its code and $0314 with the modes' dispatchers.

    False when ``new`` could not be shown, with ``old`` back on screen.
    Raises LinkError when neither came up."""
    pump = _Pump(audio)
    if not pump.park(old):
        return False
    if _take_down(api, old) and _bring_up(api, new):
        err = pump.carry_on_over(new)
        if err is None:
            if audio is not None:
                audio.note_display(new.name)
            return True
        _take_down(api, new)
        pump.drop(err, dispatcher_owns_irq=False)
    log.warning("display: could not change to %s; going back to %s", new.name, old.name)
    if not _bring_up(api, old):
        failed = LinkError(f"neither {new.name} nor {old.name} could be set up")
        pump.drop(failed, dispatcher_owns_irq=False)
        raise failed
    err = pump.carry_on_over(old)
    if err is not None:
        pump.drop(err, dispatcher_owns_irq=reu_pump_skips_irq_hook(old))
    return False
