"""Changing a running scene's display mode under the sound it plays
(scenes/display_move.py)."""

from __future__ import annotations

import itertools
import unittest
from collections.abc import Callable, Iterator
from typing import Any, cast
from unittest import mock

from _fakes import FakeAPI, FrozenClock, lose_writes_to, new_streamer, quiet_logging

from c64cast.audio import audio as audio_mod
from c64cast.audio import reu_stream
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_handlers import (
    NMI_ROUTINE_ADDR,
    REU_AUDIO_SRC_TRACKER_ADDR,
    REU_IRQ_HANDLER_TRACKED,
    REU_MIC_PUMP_BODY_SUBROUTINE,
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_CHUNK_SIZE,
    REU_PUMP_CHUNK_SIZE_HEAVY_BUS,
    REU_PUMP_HANDLER_ADDR,
    REU_PUMP_HANDLER_STUB,
    REU_PUMP_TICK_COUNTER_ADDR,
    RING_BUFFER_ADDR,
    RING_BUFFER_SIZE,
    RTS_OPCODE,
)
from c64cast.audio.reu_stream import LEAD_BYTES, WRITE_BYTES, ReuStream
from c64cast.hw.backend import LinkError
from c64cast.hw.c64 import CIA1, CIA2, KERNAL, REU, VECTORS
from c64cast.scenes.display_move import move_display
from c64cast.video import modes_irq
from c64cast.video.modes import (
    DisplayMode,
    DMCMDisplayMode,
    HiresDisplayMode,
    MCMDisplayMode,
    MultiHiresDisplayMode,
    PETSCIIDisplayMode,
)
from c64cast.video.modes_irq import BANK_SWAP_IRQ_HANDLER_ADDR, reu_pump_skips_irq_hook

MODES: dict[str, Callable[[], DisplayMode]] = {
    "petscii": PETSCIIDisplayMode,
    "mcm": MCMDisplayMode,
    "dmcm": DMCMDisplayMode,
    "hires": HiresDisplayMode,
    "mhires": MultiHiresDisplayMode,
    "hires staged": lambda: HiresDisplayMode(use_reu_staged=True, audio_reu_pump_active=True),
    "mhires staged": lambda: MultiHiresDisplayMode(use_reu_staged=True, audio_reu_pump_active=True),
}
VIC_IRQ_ENABLE = 0xD01A
# What a write lost at each of these leaves half done.
PUMP_WRITES = (
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_HANDLER_ADDR,
    REU.ADDR_CONTROL,
    CIA1.TIMER_A_LO,
    CIA1.ICR,
    VECTORS.IRQ,
    BANK_SWAP_IRQ_HANDLER_ADDR,
)


def writes(api: FakeAPI, since: int = 0) -> list[tuple[int, bytes]]:
    """Every write that reached C64 memory, in order."""
    out = []
    for op, *rest in api.ops[since:]:
        if op == "write_memory":
            out.append((int(rest[0], 16), bytes.fromhex(rest[1])))
        elif op == "write_regs":
            out.append((int(rest[0], 16), bytes(rest[1])))
        elif op in ("write_memory_file", "write_region"):
            addr = rest[0] if isinstance(rest[0], int) else int(rest[0], 16)
            out.append((addr, rest[1]))
    return out


def lose_writes_between(api: FakeAPI, first: int, end: int) -> Iterator[int]:
    """Lose the writes to C64 memory numbered ``first`` up to ``end`` from
    here, whatever their address. The iterator's next value is how many have
    been sent."""
    sent = itertools.count()

    def losing(write: Callable[..., None]) -> Callable[..., None]:
        def lossy(*args: Any) -> None:
            if first <= next(sent) < end:
                api.delivery_epoch += 1
            else:
                write(*args)

        return lossy

    for name in ("write_memory", "write_memory_file", "write_regs"):
        setattr(api, name, losing(getattr(api, name)))
    return sent


def ram(api: FakeAPI) -> dict[int, int]:
    memory = {CIA1.ICR: CIA1.ICR_ENABLE_TIMER_A}  # as the kernal leaves it
    for addr, data in writes(api):
        for i, value in enumerate(data):
            memory[addr + i] = value
    return memory


def peek(memory: dict[int, int], addr: int, length: int) -> bytes:
    return bytes(memory.get(addr + i, 0) for i in range(length))


class PumpMoveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FrozenClock(100.0, "monotonic", sleep=lambda _s: None)
        for module in (audio_mod, reu_stream):
            self.enterContext(mock.patch.object(module, "time", self.clock))
        self.enterContext(mock.patch.object(modes_irq, "time", self.clock))
        self.enterContext(mock.patch.object(ReuStream, "run", lambda self: None))

    def _on_screen(self, name: str) -> tuple[AudioStreamer, FakeAPI, DisplayMode]:
        st = new_streamer(use_reu_pump=True)
        api = cast(FakeAPI, st.api)
        mode = MODES[name]()
        with quiet_logging():
            mode.setup(cast(Any, api))
        self.addCleanup(self._stop, st)
        return st, api, mode

    @staticmethod
    def _stop(st: AudioStreamer) -> None:
        with quiet_logging():
            st.stop()

    def _with_mic(self, name: str) -> tuple[AudioStreamer, FakeAPI, DisplayMode]:
        st, api, mode = self._on_screen(name)
        with (
            quiet_logging(),
            mock.patch.object(st, "_open_input_stream"),
            mock.patch.object(st, "_start_mic_lead_servo"),
        ):
            st._start_mic_for_reu_pump(
                device=-1, skip_irq_vector_hook=reu_pump_skips_irq_hook(mode)
            )
        return st, api, mode

    def _with_stream(
        self, name: str, *, armed: bool = True
    ) -> tuple[AudioStreamer, FakeAPI, DisplayMode]:
        st, api, mode = self._on_screen(name)
        bitmap = "hires" in name
        with quiet_logging():
            st.start_for_reu_stream(
                chunk_size=REU_PUMP_CHUNK_SIZE_HEAVY_BUS if bitmap else None,
                skip_irq_vector_hook=reu_pump_skips_irq_hook(mode),
            )
            stream = st._reu_stream
            assert stream is not None
            st._queued_samples = LEAD_BYTES
            st.q.put((st._flush_epoch, bytes(LEAD_BYTES)))
            while stream._head + WRITE_BYTES <= LEAD_BYTES:
                stream._feed()
            if armed:
                stream._arm()
        return st, api, mode

    def _move(
        self, st: AudioStreamer, api: FakeAPI, old: DisplayMode, new: str | DisplayMode
    ) -> tuple[DisplayMode, bool]:
        mode = MODES[new]() if isinstance(new, str) else new
        with quiet_logging():
            return mode, move_display(cast(Any, api), st, old, mode)

    def _assert_pump_runs(self, api: FakeAPI, mode: DisplayMode, body: bytes) -> None:
        memory = ram(api)
        entry = (
            BANK_SWAP_IRQ_HANDLER_ADDR if reu_pump_skips_irq_hook(mode) else REU_PUMP_HANDLER_ADDR
        )
        self.assertEqual(peek(memory, VECTORS.IRQ, 2), entry.to_bytes(2, "little"))
        self.assertEqual(
            peek(memory, REU_PUMP_HANDLER_ADDR, len(REU_IRQ_HANDLER_TRACKED)),
            REU_IRQ_HANDLER_TRACKED,
        )
        self.assertEqual(peek(memory, REU_PUMP_BODY_SUBROUTINE_ADDR, len(body)), body)
        self.assertEqual(memory[REU.ADDR_CONTROL], 0)
        self.assertEqual(memory[CIA1.ICR], CIA1.ICR_ENABLE_TIMER_A)
        self.assertNotEqual(memory[CIA2.ICR], 0x7F)

    def _assert_no_pump(
        self, api: FakeAPI, mode: DisplayMode, *, unparked: bytes = b"", unrestored: bool = False
    ) -> None:
        """A CIA #1 tick gets to the kernal and nowhere else. The exceptions
        are what a link that lost every try of one write leaves: ``unparked``
        is the pump body that may then still stand whole at $C180, and
        ``unrestored`` allows $0314 on the pump's entry, stubbed."""
        memory = ram(api)
        staged = reu_pump_skips_irq_hook(mode)
        # The kernal's handler never acks a raster IRQ, so one left on hangs it.
        self.assertEqual(memory.get(VIC_IRQ_ENABLE, 0), int(staged))
        entry = BANK_SWAP_IRQ_HANDLER_ADDR if staged else KERNAL.IRQ_HANDLER
        vector = int.from_bytes(peek(memory, VECTORS.IRQ, 2), "little")
        if unrestored and vector != entry:
            self.assertEqual(vector, REU_PUMP_HANDLER_ADDR)
            staged = True
        else:
            self.assertEqual(vector, entry)
        if peek(memory, REU_PUMP_BODY_SUBROUTINE_ADDR, len(unparked)) != unparked or not unparked:
            self.assertEqual(memory[REU_PUMP_BODY_SUBROUTINE_ADDR], RTS_OPCODE)
        if staged:
            self.assertEqual(peek(memory, REU_PUMP_HANDLER_ADDR, 3), REU_PUMP_HANDLER_STUB)
        self.assertEqual(memory[CIA1.ICR], CIA1.ICR_ENABLE_TIMER_A)
        self.assertEqual(memory[CIA2.ICR], 0x7F)

    def test_the_microphones_pump_carries_on_between_any_two_modes(self):
        for old_name, new_name in itertools.permutations(MODES, 2):
            with self.subTest(old=old_name, new=new_name):
                st, api, old = self._with_mic(old_name)
                latch = ram(api)[CIA1.TIMER_A_LO]
                new, moved = self._move(st, api, old, new_name)
                self.assertTrue(moved)
                self.assertTrue(st.running)
                self.assertFalse(st.output_paused)
                self._assert_pump_runs(api, new, REU_MIC_PUMP_BODY_SUBROUTINE)
                self.assertEqual(ram(api)[CIA1.TIMER_A_LO], latch)

    def test_a_soundtracks_pump_carries_on_between_any_two_modes(self):
        for old_name, new_name in itertools.permutations(MODES, 2):
            with self.subTest(old=old_name, new=new_name):
                st, api, old = self._with_stream(old_name)
                chunk = st._pump_chunk
                new, moved = self._move(st, api, old, new_name)
                self.assertTrue(moved)
                self.assertTrue(st.running)
                self.assertFalse(st.output_paused)
                self.assertLessEqual(st._pump_chunk, chunk)
                self._assert_pump_runs(api, new, st._stream_pump_body())
                latch = st._reu_cia1_latch_nominal
                self.assertEqual(
                    peek(ram(api), CIA1.TIMER_A_LO, 2), (latch or 0).to_bytes(2, "little")
                )

    def test_a_move_writes_over_nothing_the_sound_keeps(self):
        kept = {
            *range(RING_BUFFER_ADDR, RING_BUFFER_ADDR + RING_BUFFER_SIZE),
            *range(NMI_ROUTINE_ADDR, REU_PUMP_HANDLER_ADDR),
            *range(REU_AUDIO_SRC_TRACKER_ADDR, REU_PUMP_TICK_COUNTER_ADDR + 1),
        }
        for old_name, new_name in itertools.permutations(MODES, 2):
            with self.subTest(old=old_name, new=new_name):
                st, api, old = self._with_stream(old_name)
                since = len(api.ops)
                self._move(st, api, old, new_name)
                touched = {addr + i for addr, data in writes(api, since) for i in range(len(data))}
                self.assertFalse(kept & touched)

    def test_no_tick_finds_the_pump_half_written(self):
        for new_name in ("petscii", "mhires staged"):
            with self.subTest(new=new_name):
                st, api, old = self._with_stream("mhires")
                since = len(api.ops)
                self._move(st, api, old, new_name)
                body = st._stream_pump_body()
                parked = bytes([RTS_OPCODE]) + body[1:]
                done = writes(api, since)
                order = [
                    done.index((REU_PUMP_BODY_SUBROUTINE_ADDR, parked)),
                    done.index((REU_PUMP_HANDLER_ADDR, REU_IRQ_HANDLER_TRACKED)),
                    done.index((REU_PUMP_BODY_SUBROUTINE_ADDR, body[:1])),
                ]
                self.assertEqual(order, sorted(order))
                entry_at = order[1]
                self.assertEqual(done[entry_at - 1], (CIA1.ICR, bytes([CIA1.ICR_DISABLE_ALL])))
                hook = (VECTORS.IRQ, REU_PUMP_HANDLER_ADDR.to_bytes(2, "little"))
                if new_name == "petscii":
                    self.assertTrue(entry_at < done.index(hook) < order[2])
                else:
                    self.assertNotIn(hook, done)

    def test_the_clock_leaves_the_move_out(self):
        for start in (self._with_mic, self._with_stream):
            with self.subTest(start=start.__name__):
                st, api, old = start("petscii")
                self.clock.advance(1.0)
                at = st.position_seconds()
                self.assertGreater(at, 0.0)
                new = MODES["mhires staged"]()
                setup = new.setup

                def slow_setup(api: Any, setup: Callable[[Any], None] = setup) -> None:
                    self.clock.advance(3.0)
                    setup(api)

                new.setup = slow_setup  # type: ignore[method-assign]
                self._move(st, api, old, new)
                self.assertAlmostEqual(st.position_seconds(), at, places=6)
                self.clock.advance(0.25)
                self.assertAlmostEqual(st.position_seconds(), at + 0.25, places=6)

    def test_a_chunk_goes_down_and_never_back_up(self):
        st, api, mode = self._with_stream("petscii")
        self.assertEqual(st._pump_chunk, REU_PUMP_CHUNK_SIZE)
        _, short, _ = self._with_stream("mhires")
        short_latch = peek(ram(short), CIA1.TIMER_A_LO, 2)
        self.assertNotEqual(peek(ram(api), CIA1.TIMER_A_LO, 2), short_latch)
        mode, _ = self._move(st, api, mode, "mhires")
        self.assertEqual(st._pump_chunk, REU_PUMP_CHUNK_SIZE_HEAVY_BUS)
        self.assertEqual(peek(ram(api), CIA1.TIMER_A_LO, 2), short_latch)
        self._move(st, api, mode, "petscii")
        self.assertEqual(st._pump_chunk, REU_PUMP_CHUNK_SIZE_HEAVY_BUS)
        self.assertEqual(peek(ram(api), CIA1.TIMER_A_LO, 2), short_latch)

    def test_the_drain_is_measured_afresh(self):
        st, api, old = self._with_stream("petscii")
        assert st._reu_stream is not None
        st._reu_stream._played.rate *= 0.9
        st._reu_stream._played.measured = True
        self._move(st, api, old, "mhires")
        self.assertIsNone(st.measured_drain)

    def test_a_soundtrack_not_started_yet_starts_over_the_new_mode(self):
        for old_name, new_name in (("petscii", "mhires staged"), ("mhires staged", "petscii")):
            with self.subTest(old=old_name, new=new_name):
                st, api, old = self._with_stream(old_name, armed=False)
                new, moved = self._move(st, api, old, new_name)
                self.assertTrue(moved)
                self.assertNotEqual(
                    peek(ram(api), VECTORS.IRQ, 2), REU_PUMP_HANDLER_ADDR.to_bytes(2, "little")
                )
                assert st._reu_stream is not None
                with quiet_logging():
                    st._reu_stream._arm()
                self._assert_pump_runs(api, new, st._stream_pump_body())

    def test_a_paused_sound_stays_paused(self):
        for start, body in (
            (self._with_mic, lambda st: REU_MIC_PUMP_BODY_SUBROUTINE),
            (self._with_stream, AudioStreamer._stream_pump_body),
        ):
            with self.subTest(start=start.__name__):
                st, api, old = start("petscii")
                self.clock.advance(1.0)
                st.pause_output()
                at = st.position_seconds()
                new, moved = self._move(st, api, old, "mhires staged")
                self.assertTrue(moved)
                self.assertTrue(st.output_paused)
                self.assertEqual(ram(api)[REU_PUMP_BODY_SUBROUTINE_ADDR], RTS_OPCODE)
                self.assertEqual(ram(api)[CIA2.ICR], 0x7F)
                new, _ = self._move(st, api, new, "hires")
                self.clock.advance(5.0)
                self.assertEqual(st.position_seconds(), at)
                st.resume_output()
                self._assert_pump_runs(api, new, body(st))
                self.assertAlmostEqual(st.position_seconds(), at, places=6)

    def test_lost_writes_leave_a_whole_pump_or_none(self):
        pairs = (
            ("petscii", "mhires staged"),
            ("mhires staged", "petscii"),
            ("petscii", "mcm"),
            ("hires staged", "mhires staged"),
        )
        silenced = 0
        for start, body in (
            (self._with_mic, lambda st: REU_MIC_PUMP_BODY_SUBROUTINE),
            (self._with_stream, AudioStreamer._stream_pump_body),
        ):
            for (old_name, new_name), addr, lost in itertools.product(
                pairs, PUMP_WRITES, range(1, 13)
            ):
                with self.subTest(
                    start=start.__name__,
                    old=old_name,
                    new=new_name,
                    addr=f"{addr:04X}",
                    lost=lost,
                ):
                    st, api, old = start(old_name)
                    lose_writes_to(api, addr, lost)
                    try:
                        new, moved = self._move(st, api, old, new_name)
                    except LinkError:
                        self.assertFalse(st.running)
                        self.assertEqual(ram(api)[CIA2.ICR], 0x7F)
                        continue
                    shown = new if moved else old
                    if st.running:
                        self._assert_pump_runs(api, shown, body(st))
                    else:
                        silenced += 1
                        self._assert_no_pump(
                            api,
                            shown,
                            unparked=body(st) if addr == REU_PUMP_BODY_SUBROUTINE_ADDR else b"",
                            unrestored=addr == VECTORS.IRQ,
                        )
        self.assertGreater(silenced, 0)

    def test_a_link_that_drops_briefly_never_costs_the_keyboard(self):
        """Lost writes in a row, which can take the pump entry and the CIA #1
        unmask behind it while the mask ahead of them landed."""
        silenced = 0
        for start, lost in itertools.product((self._with_mic, self._with_stream), (3, 6)):
            for first in itertools.count():
                st, api, old = start("petscii")
                sent = lose_writes_between(api, first, first + lost)
                with self.subTest(start=start.__name__, lost=lost, first=first):
                    self._move(st, api, old, "mcm")
                    self.assertEqual(ram(api)[CIA1.ICR], CIA1.ICR_ENABLE_TIMER_A)
                    silenced += not st.running
                if next(sent) <= first + lost:
                    break
        self.assertGreater(silenced, 0)

    def test_a_soundtrack_that_falls_silent_keeps_its_clock(self):
        st, api, old = self._with_stream("petscii")
        self.clock.advance(2.0)
        at = st.position_seconds()
        self.assertGreater(at, 0.0)
        with mock.patch.object(st, "rehook_reu_pump", side_effect=OSError("down")):
            _, moved = self._move(st, api, old, "mhires staged")
        self.assertFalse(moved)
        self.assertFalse(st.running)
        self.assertFalse(st.output_paused)
        self.assertAlmostEqual(st.position_seconds(), at, places=6)
        self.clock.advance(1.0)
        self.assertAlmostEqual(st.position_seconds(), at + 1.0, places=6)
        self.assertEqual(st.measured_drain, 1.0)
        self._assert_no_pump(api, old)

    def test_a_paused_soundtrack_that_falls_silent_stays_paused(self):
        st, api, old = self._with_stream("petscii")
        self.clock.advance(2.0)
        st.pause_output()
        at = st.position_seconds()
        self.assertGreater(at, 0.0)
        self.clock.advance(5.0)
        with mock.patch.object(st, "rehook_reu_pump", side_effect=OSError("down")):
            self._move(st, api, old, "mhires staged")
        self.clock.advance(5.0)
        self.assertAlmostEqual(st.position_seconds(), at, places=6)
        st.resume_output()
        self.clock.advance(1.0)
        self.assertAlmostEqual(st.position_seconds(), at + 1.0, places=6)

    def test_a_pump_that_cannot_be_parked_is_taken_off(self):
        for name in ("petscii", "mhires staged"):
            with self.subTest(old=name):
                st, api, old = self._with_mic(name)
                with mock.patch.object(st, "pause_output", side_effect=OSError("down")):
                    _, moved = self._move(st, api, old, "mcm")
                self.assertFalse(moved)
                self.assertFalse(st.running)
                self._assert_no_pump(api, old)


class ModeMoveTest(unittest.TestCase):
    """Which mode is up afterward, with no pump in the way."""

    def setUp(self) -> None:
        self.enterContext(
            mock.patch.object(modes_irq, "time", FrozenClock(0.0, sleep=lambda _s: None))
        )
        self.api = FakeAPI()
        self.old = PETSCIIDisplayMode()
        self.old.setup(cast(Any, self.api))

    def _move(self, new: DisplayMode, audio: AudioStreamer | None = None) -> bool:
        with quiet_logging():
            return move_display(cast(Any, self.api), audio, self.old, new)

    def test_a_setup_that_fails_once_is_tried_again(self):
        new = MCMDisplayMode()
        with mock.patch.object(new, "setup", side_effect=[RuntimeError("no"), None]) as tried:
            self.assertTrue(self._move(new))
        self.assertEqual(tried.call_count, 2)

    def test_a_mode_that_never_comes_up_gives_the_screen_back(self):
        new = MCMDisplayMode()
        shown = []
        with (
            mock.patch.object(new, "setup", side_effect=RuntimeError("no")),
            mock.patch.object(self.old, "setup", side_effect=lambda api: shown.append("old")),
        ):
            self.assertFalse(self._move(new))
        self.assertEqual(shown, ["old"])

    def test_no_mode_at_all_is_an_error(self):
        new = MCMDisplayMode()
        with (
            mock.patch.object(new, "setup", side_effect=RuntimeError("no")),
            mock.patch.object(self.old, "setup", side_effect=RuntimeError("no")),
            self.assertRaises(LinkError),
        ):
            self._move(new)

    def test_a_sid_players_vector_is_left_alone(self):
        since = len(self.api.ops)
        self.assertTrue(self._move(MCMDisplayMode()))
        self.assertNotIn(VECTORS.IRQ, [addr for addr, _ in writes(self.api, since)])

    def test_a_streamer_without_a_pump_plays_on_untouched(self):
        st = new_streamer()
        st.running = True
        with (
            mock.patch.object(st, "pause_output") as pause,
            mock.patch.object(st, "rehook_reu_pump") as rehook,
        ):
            self.assertTrue(self._move(HiresDisplayMode(), st))
        pause.assert_not_called()
        rehook.assert_not_called()
        self.assertTrue(st.bitmap_scene)
        st.running = False


if __name__ == "__main__":
    unittest.main()
