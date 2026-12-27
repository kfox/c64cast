"""Tests for the REU audio pump: its 6502 code, executed on py65, and the
bring-up, unwind and teardown of the soundtrack stream's pump
(AudioStreamer.start_for_reu_stream) against the FakeAPI's write log.
tests/test_reu_stream.py covers what the stream plays."""

from __future__ import annotations

import threading
import unittest
from typing import cast
from unittest import mock

from _fakes import (
    IRQ_ENTRY_A,
    RTI_RETURN_ADDR,
    FakeAPI,
    lose_writes_to,
    new_streamer,
    nmi_routine_at,
    run_irq_handler,
    written_addresses,
)

from c64cast.audio import audio as audio_mod
from c64cast.audio.audio import AudioStreamer, PumpInstallError
from c64cast.audio.audio_handlers import (
    NMI_ROUTINE,
    NMI_ROUTINE_ADDR,
    NMI_ROUTINE_STATE_ADDRS,
    NMI_STORE_ADDR,
    READ_PTR_HI_ADDR,
    READ_PTR_LO_ADDR,
    REU_AUDIO_SRC_TRACKER_ADDR,
    REU_GOVERNOR_GAP_THRESHOLD_HI,
    REU_GOVERNOR_OVERTAKE_GAP_HI,
    REU_GOVERNOR_PUMP_OVERDRIVE,
    REU_MIC_BASE,
    REU_MIC_END,
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_CHUNK_SIZE,
    REU_PUMP_CHUNK_SIZE_HEAVY_BUS,
    REU_PUMP_CIA1_LATCH_8KHZ,
    REU_PUMP_HANDLER_ADDR,
    REU_PUMP_HANDLER_STUB,
    REU_PUMP_INITIAL_MARGIN,
    REU_STREAM_PUMP_BODY_SUBROUTINE_CHUNK_OFFSETS,
    REU_UPLOAD_SLICE,
    RING_BUFFER_ADDR,
    RING_BUFFER_END,
    RING_BUFFER_END_HI,
    RING_BUFFER_HI,
    RING_BUFFER_SIZE,
    RING_LEAD_EMA_ALPHA,
    patch_chunk_size,
)
from c64cast.audio.audio_servo import (
    HOST_DMA_SERVO_INTEG_CLAMP,
    HOST_DMA_SERVO_PERIOD_MAX_FRAC,
    HOST_DMA_SERVO_PERIOD_MIN_FRAC,
    HOST_DMA_SERVO_TARGET_GAP,
    servo_hold_period,
    servo_period,
)
from c64cast.audio.reu_stream import ReuStream
from c64cast.hw.c64 import CIA1, CIA_TIMER_LATCH_MAX, KERNAL, REU, VECTORS, kernal_cia1_latch
from c64cast.hw.socket_dma import SocketDMAError

# The matched pump latch at the fixture's rate, spelled out rather than
# derived: at 12 kHz NTSC (the shipped [audio].sample_rate default) the NMI
# latch is round(1022727/12000) - 1 = 84, so the NMI period is 85 cycles and a
# 128-byte chunk needs 128 x 85 - 1 = 10879. Independent arithmetic, so a
# change to the production derivation has to face a number rather than itself.
MATCHED_LATCH_12KHZ = 10879


def _packed_latch(latch: int) -> str:
    """The CIA #1 Timer A latch as write_memory records it (LO then HI)."""
    return f"{latch & 0xFF:02X}{(latch >> 8) & 0xFF:02X}"


def _new_streamer(use_reu_pump: bool = True, **overrides) -> AudioStreamer:
    """This file's defaults over the shared builder: dither OFF."""
    return new_streamer(dither=False, use_reu_pump=use_reu_pump, **overrides)


def _start_pump(
    s: AudioStreamer, *, chunk_size: int | None = None, skip_irq_vector_hook: bool = False
) -> None:
    """Bring the soundtrack stream's pump up and arm it, with no producer
    thread. Raises PumpInstallError when the arm fails, as the install does."""
    with mock.patch.object(ReuStream, "run", lambda self: None):
        s.start_for_reu_stream(chunk_size=chunk_size, skip_irq_vector_hook=skip_irq_vector_hook)
    if not s._arm_reu_stream(bytes([s._neutral_byte]) * REU_PUMP_INITIAL_MARGIN):
        raise PumpInstallError("the pump did not arm")


class RingBufferRelocationTest(unittest.TestCase):
    """The audio ring lives at $4000 (not $8000) so it stays out of VIC
    bank 2, which the REU-staged display modes use as the off-screen swap
    target. The REU IRQ handler embeds the ring bounds as immediates;
    NmiRoutineTest runs the NMI routine across the same bounds."""

    def test_ring_is_in_vic_bank_1(self):
        # VIC banks: 0=$0000-$3FFF, 1=$4000-$7FFF, 2=$8000-$BFFF, 3=$C000-$FFFF.
        # Bank 1 is the only one c64cast never selects in PETSCII / blank
        # mode (banks 0 + 2 have kernal char-ROM mapped at $1000/$9000).
        # If the ring address drifts into bank 0 or 2, REU-staged display
        # mode would race against VIC and draw audio samples as garbage.
        self.assertGreaterEqual(
            RING_BUFFER_ADDR, 0x4000, "ring must not overlap VIC bank 0 ($0000-$3FFF)"
        )
        self.assertLess(
            RING_BUFFER_ADDR + RING_BUFFER_SIZE,
            0x8000,
            "ring must not extend into VIC bank 2 ($8000+)",
        )


class NmiRoutineTest(unittest.TestCase):
    """NMI_ROUTINE, uploaded by the bring-up and EXECUTED on py65 from an
    interrupt frame until its RTI. It runs once per sample (~12000 times a
    second), so a branch that misses its PLA leaves the pushed A on the
    stack and the RTI returns to a garbage address: the C64 crashes on the
    first sample that does not cross a page."""

    def _run(self, r: int, sample: int = 0x0B):
        return run_irq_handler(nmi_routine_at(r), addr=NMI_ROUTINE_ADDR, seed={r: sample}, rti=True)

    def _r(self, run) -> int:
        ram = run.memory.ram
        return ram[READ_PTR_LO_ADDR] | (ram[READ_PTR_HI_ADDR] << 8)

    def _assert_clean_return(self, run, *, copied_to: int | None = None) -> None:
        from c64cast.hw.c64 import CIA2

        self.assertEqual(
            run.exit_pc, RTI_RETURN_ADDR, "the RTI must return to the interrupted code"
        )
        self.assertEqual(run.mpu.sp, 0xFF, "PHA/PLA and the RTI must balance the stack")
        self.assertEqual(run.mpu.a, IRQ_ENTRY_A, "A must be restored")
        assert run.memory.access is not None
        self.assertTrue(run.memory.access[CIA2.ICR], "the NMI must be acked at $DD0D")
        self.assertLessEqual(
            written_addresses(run),
            {0xD418, 0x01FC, *NMI_ROUTINE_STATE_ADDRS}
            | (set() if copied_to is None else {copied_to, copied_to + 1}),
            "the routine stores only the sample, its own state, its PHA and the page-start copies",
        )

    def test_the_routine_as_uploaded_copies_the_second_pages_first_samples(self):
        second = RING_BUFFER_ADDR + 0x100
        run = run_irq_handler(
            NMI_ROUTINE,
            addr=NMI_ROUTINE_ADDR,
            seed={READ_PTR_LO_ADDR: 0x7F, second: 0x05, second + 1: 0x09},
            rti=True,
        )
        ram = run.memory.ram
        self.assertEqual(ram[RING_BUFFER_ADDR : RING_BUFFER_ADDR + 2], bytearray([0x05, 0x09]))

    def test_bring_up_uploads_the_routine_these_tests_run(self):
        s = _new_streamer()
        _start_pump(s)
        self.assertEqual(cast(FakeAPI, s.api).mem_files[f"{NMI_ROUTINE_ADDR:04X}"], NMI_ROUTINE)

    def test_plays_the_sample_at_r_and_advances_r(self):
        r = RING_BUFFER_ADDR + 0x123
        run = self._run(r, sample=0x0B)
        self.assertEqual(run.memory.ram[0xD418], 0x0B)
        self.assertEqual(self._r(run), r + 1)
        self._assert_clean_return(run)

    def test_r_carries_into_the_next_page(self):
        r = RING_BUFFER_ADDR + 0x1FF
        run = self._run(r)
        self.assertEqual(self._r(run), r + 1)
        self._assert_clean_return(run)

    def test_halfway_through_a_page_it_copies_the_next_pages_first_samples(self):
        for page, following in (
            (RING_BUFFER_HI + 3, RING_BUFFER_HI + 4),
            (RING_BUFFER_END_HI - 1, RING_BUFFER_HI),
        ):
            with self.subTest(page=f"${page:02X}"):
                run = run_irq_handler(
                    nmi_routine_at((page << 8) | 0x7F),
                    addr=NMI_ROUTINE_ADDR,
                    seed={following << 8: 0x05, (following << 8) + 1: 0x09},
                    rti=True,
                )
                self.assertEqual(self._r(run), (page << 8) | 0x80)
                ram = run.memory.ram
                self.assertEqual([ram[page << 8], ram[(page << 8) + 1]], [0x05, 0x09])
                self._assert_clean_return(run, copied_to=page << 8)

    def test_r_wraps_from_the_last_ring_byte_to_the_first(self):
        run = self._run(RING_BUFFER_END - 1, sample=0x0E)
        self.assertEqual(run.memory.ram[0xD418], 0x0E)
        self.assertEqual(self._r(run), RING_BUFFER_ADDR)
        self._assert_clean_return(run)


class NestedNmiTest(unittest.TestCase):
    """The CPU takes a second audio NMI between any two instructions of the
    first, and a host DMA halt inside the routine makes that common. Every
    sample must still play in stream order, whichever instruction the nested
    NMIs land on.

    Each ring byte carries the position in the stream it holds, followed
    through the routine's own page-start copies."""

    #: A nested NMI that lands before the outer one has advanced R replays its
    #: sample, so each level of nesting may leave the order off by one.
    DEPTH = 2
    #: NMIs run after the nested ones return, enough to cross the next page.
    FOLLOWING = 4

    def _stream_from(self, r: int) -> dict[int, int]:
        start = r - RING_BUFFER_ADDR
        stream = {
            RING_BUFFER_ADDR + i: (i - start) % RING_BUFFER_SIZE for i in range(RING_BUFFER_SIZE)
        }
        if r & 0xFF >= 0x80:
            following = RING_BUFFER_ADDR + ((start | 0xFF) + 1) % RING_BUFFER_SIZE
            for i in range(2):
                stream[(r & 0xFF00) + i] = stream[following + i]
        return stream

    def _play(self, r: int, nest_at: tuple[int, ...]) -> tuple[list[int], list[int], bytes]:
        """Run NMIs from R = ``r``, with one nested ``nest_at[0]`` instructions
        into the first, one ``nest_at[1]`` instructions into that, and so on.
        Returns the stream positions played, the instruction count of the
        first NMI at each depth, and the routine afterwards."""
        from py65.devices.mpu6502 import MPU

        routine = nmi_routine_at(r)
        ram = [0] * 0x10000
        ram[NMI_ROUTINE_ADDR : NMI_ROUTINE_ADDR + len(routine)] = routine
        mpu = MPU(memory=ram)
        mpu.p |= mpu.DECIMAL  # as an interrupted SED would leave it
        stream = self._stream_from(r)
        played: list[int] = []
        lengths: list[int] = []

        def nmi(depth: int) -> None:
            back = mpu.pc
            for b in (back >> 8, back & 0xFF, mpu.p):
                mpu.stPush(b)
            mpu.pc = NMI_ROUTINE_ADDR
            loaded = -1
            count = 0
            while True:
                if depth < len(nest_at) and count == nest_at[depth]:
                    nmi(depth + 1)
                op = ram[mpu.pc]
                target = ram[mpu.pc + 1] | (ram[mpu.pc + 2] << 8)
                if op == 0xAD:
                    loaded = stream.get(target, -1)
                elif op == 0x8D and target == NMI_STORE_ADDR:
                    played.append(loaded)
                elif op == 0x8D and target in stream:
                    stream[target] = loaded
                mpu.step()
                count += 1
                if op == 0x40:
                    break
            if len(lengths) <= len(nest_at):
                lengths.append(count)

        nmi(0)
        for _ in range(self.FOLLOWING):
            nmi(len(nest_at))
        return played, lengths, bytes(ram[NMI_ROUTINE_ADDR : NMI_ROUTINE_ADDR + len(routine)])

    def _instructions(self, r: int) -> int:
        return self._play(r, ())[1][0]

    def _assert_in_order(self, r: int, nest_at: tuple[int, ...]) -> None:
        played, _, routine = self._play(r, nest_at)
        where = f"R=${r:04X}, nested after instructions {nest_at}"
        for i, position in enumerate(played):
            self.assertLessEqual(abs(position - i), self.DEPTH, f"{where}: played {played}")
        end = RING_BUFFER_ADDR + (r - RING_BUFFER_ADDR + len(played)) % RING_BUFFER_SIZE
        self.assertEqual(routine, nmi_routine_at(end), f"{where}: the routine's state afterwards")

    def _starts(self) -> list[int]:
        pages = range(RING_BUFFER_END_HI - 3, RING_BUFFER_END_HI)
        return [(p << 8) | lo for p in pages for lo in (0x10, 0x7D, 0x7E, 0x7F, 0xFD, 0xFE, 0xFF)]

    def test_one_nested_nmi_at_any_instruction(self):
        for r in self._starts():
            for first in range(1, self._instructions(r)):
                self._assert_in_order(r, (first,))

    def test_two_nested_nmis_at_any_instructions(self):
        for r in self._starts():
            for first in range(1, self._instructions(r)):
                nested = self._play(r, (first,))[1][0]
                for second in range(1, nested):
                    self._assert_in_order(r, (first, second))


class ReuPumpChunkSizeOverrideTest(unittest.TestCase):
    """When the caller passes chunk_size, both the handler bytes and the
    CIA #1 latch must reflect the override — otherwise the pump rate and
    the per-IRQ DMA size are mismatched and the ring oscillates."""

    def test_custom_chunk_patches_body_and_latch(self):
        for chunk in (REU_PUMP_CHUNK_SIZE_HEAVY_BUS, 64):
            with self.subTest(chunk=chunk):
                s = _new_streamer()
                fake = cast(FakeAPI, s.api)
                _start_pump(s, chunk_size=chunk)
                body = fake.mem_files[f"{REU_PUMP_BODY_SUBROUTINE_ADDR:04X}"]
                offsets = REU_STREAM_PUMP_BODY_SUBROUTINE_CHUNK_OFFSETS
                self.assertEqual(
                    [body[off] for off in offsets],
                    [chunk if i % 2 == 0 else 0 for i in range(len(offsets))],
                )
                latch = round(chunk * 85 / REU_GOVERNOR_PUMP_OVERDRIVE) - 1
                self.assertEqual(fake.memories["DC04"], _packed_latch(latch))


class ReuPumpInitialMarginTest(unittest.TestCase):
    """The pump's write pointer must start half a ring BEHIND the reader
    (REU_PUMP_INITIAL_MARGIN) so timing jitter has ~0.5 s of headroom before
    read/write cross and produce the stale-data echo. The $C200 tracker seeds
    src and dst at the same half-ring offset, and src offset ≡ dst position (mod ring) so the sample→position mapping holds."""

    def test_margin_is_half_ring(self):
        self.assertEqual(REU_PUMP_INITIAL_MARGIN, RING_BUFFER_SIZE // 2)

    def test_src_offset_congruent_to_dst_position(self):
        # Data continuity invariant: REU sample N must land at ring position
        # (N mod ring). That holds iff initial src offset ≡ (dst − ring base)
        # (mod ring) — both equal REU_PUMP_INITIAL_MARGIN here.
        src = REU_MIC_BASE + REU_PUMP_INITIAL_MARGIN
        dst_pos = (RING_BUFFER_ADDR + REU_PUMP_INITIAL_MARGIN) - RING_BUFFER_ADDR
        self.assertEqual(src % RING_BUFFER_SIZE, dst_pos % RING_BUFFER_SIZE)

    def test_tracked_path_seeds_half_ring_in_tracker(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        # Tracker at $C200 = src LO/MI/HI then dst LO/HI, all at half-ring.
        src = REU_MIC_BASE + REU_PUMP_INITIAL_MARGIN
        dst = RING_BUFFER_ADDR + REU_PUMP_INITIAL_MARGIN
        expected = (
            f"{src & 0xFF:02X}{(src >> 8) & 0xFF:02X}{(src >> 16) & 0xFF:02X}"
            f"{dst & 0xFF:02X}{(dst >> 8) & 0xFF:02X}"
        )
        self.assertEqual(fake.memories[f"{REU_AUDIO_SRC_TRACKER_ADDR:04X}"], expected)


class ReuStopTeardownTest(unittest.TestCase):
    def test_stop_restores_irq_vector_when_pump_armed(self):
        """After stop(), $0314 must point back at the kernal handler ($EA31)
        so the next scene's kernal IRQ continues to work cleanly."""
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s)
        self.assertEqual(
            fake.regs["0314"], (REU_PUMP_HANDLER_ADDR & 0xFF, (REU_PUMP_HANDLER_ADDR >> 8) & 0xFF)
        )
        s.stop()
        # After stop: $0314 points at $EA31 (kernal IRQ handler).
        self.assertEqual(fake.regs["0314"], (0x31, 0xEA))
        self.assertFalse(s._reu_pump_armed)

    def test_stop_is_idempotent_in_reu_mode(self):
        s = _new_streamer()
        _start_pump(s)
        s.stop()
        # The REU pump state has already been torn down.
        s.stop()
        self.assertFalse(s._reu_pump_armed)

    def test_stop_without_reu_pump_is_safe(self):
        """If REU pump was never armed, _disarm_reu_pump should be a no-op
        and stop() should not write to the IRQ vector at all (we don't
        want to clobber whatever the host-DMA path may have set)."""
        s = _new_streamer(use_reu_pump=False)
        fake = cast(FakeAPI, s.api)
        # Never started. Just call stop().
        s.stop()
        self.assertNotIn("0314", fake.regs)


class SkipVectorHookTest(unittest.TestCase):
    """When the display mode's bank-swap dispatcher already owns $0314 and
    JMPs to $C100 on non-raster IRQs, the audio install must NOT re-hook
    $0314 (that would clobber the dispatcher). Everything else — handler
    bytes at $C100, CIA #1 latch, REU regs, NMI bring-up — must still
    happen."""

    def test_default_hook_is_set(self):
        # Sanity: without the override, $0314 IS patched (existing
        # behavior preserved).
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s)
        self.assertIn("0314", fake.regs)

    def test_skip_hook_leaves_vector_alone(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        self.assertNotIn("0314", fake.regs)

    def test_skip_hook_uploads_tracked_handler(self):
        # skip_irq_vector_hook implies the bank-swap dispatcher owns
        # $0314 and stomps REC between audio IRQs. The audio handler at
        # $C100 must be the TRACKED variant that reloads $DF04-$DF06 from
        # the main-RAM tracker every IRQ.
        from c64cast.audio.audio_handlers import REU_AUDIO_SRC_TRACKER_ADDR, REU_IRQ_HANDLER_TRACKED

        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        self.assertIn(f"{REU_PUMP_HANDLER_ADDR:04X}", fake.mem_files)
        uploaded = fake.mem_files[f"{REU_PUMP_HANDLER_ADDR:04X}"]
        # Same length as the tracked variant; only chunk-size patches differ.
        self.assertEqual(len(uploaded), len(REU_IRQ_HANDLER_TRACKED))
        self.assertIn(f"{REU_AUDIO_SRC_TRACKER_ADDR:04X}", fake.memories)

    def test_skip_hook_uploads_pump_body_subroutine(self):
        # The chunked bank-swap dispatchers JSR to $C180 between
        # families (audio.REU_PUMP_BODY_SUBROUTINE_ADDR). Without the
        # body bytes there, the JSR returns from uninitialized RAM.
        # Verify both the body bytes and the address are uploaded.
        from c64cast.audio.audio_handlers import (
            REU_PUMP_BODY_SUBROUTINE_ADDR,
            REU_STREAM_PUMP_BODY_SUBROUTINE,
        )

        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        key = f"{REU_PUMP_BODY_SUBROUTINE_ADDR:04X}"
        self.assertIn(key, fake.mem_files)
        self.assertEqual(fake.mem_files[key], REU_STREAM_PUMP_BODY_SUBROUTINE)

    def test_skip_hook_uploads_body_before_entry(self):
        # The pump body must be in place BEFORE the $C100 entry replaces the
        # JMP $EA31 stub the bank-swap installer left there: a CIA #1 IRQ firing
        # between the entry write and the body write would JSR into
        # uninitialized RAM.
        from c64cast.audio.audio_handlers import REU_PUMP_BODY_SUBROUTINE_ADDR

        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        body_key = f"{REU_PUMP_BODY_SUBROUTINE_ADDR:04X}"
        entry_key = f"{REU_PUMP_HANDLER_ADDR:04X}"
        body_idx = next(
            i
            for i, op in enumerate(fake.ops)
            if op[0] == "write_memory_file" and op[1].upper() == body_key
        )
        entry_idx = next(
            i
            for i, op in enumerate(fake.ops)
            if op[0] == "write_memory_file" and op[1].upper() == entry_key
        )
        self.assertLess(body_idx, entry_idx)


def _tracker_seed(src: int, dst: int) -> dict[int, int]:
    """The $C200 tracker bytes for a 24-bit REU ``src`` and a ring ``dst``."""
    t = REU_AUDIO_SRC_TRACKER_ADDR
    return {
        t + 0: src & 0xFF,
        t + 1: (src >> 8) & 0xFF,
        t + 2: (src >> 16) & 0xFF,
        t + 3: dst & 0xFF,
        t + 4: (dst >> 8) & 0xFF,
    }


def _jsr_tracked_governor(test: unittest.TestCase, seed: dict[int, int], body: bytes | None = None):
    """Run REU_STREAM_PUMP_BODY_SUBROUTINE (or ``body``, a chunk-patched
    copy of it) through a JSR / JMP $EA31 caller, the way both of its callers
    reach it, and check it returned balanced."""
    from c64cast.audio.audio_handlers import (
        REU_PUMP_BODY_SUBROUTINE_ADDR,
        REU_STREAM_PUMP_BODY_SUBROUTINE,
    )

    caller = bytes(
        [
            0x20,
            REU_PUMP_BODY_SUBROUTINE_ADDR & 0xFF,
            REU_PUMP_BODY_SUBROUTINE_ADDR >> 8,  # JSR $C180
            0x4C,
            0x31,
            0xEA,  # JMP $EA31
        ]
    )
    run = run_irq_handler(
        caller,
        addr=0xC000,
        seed=seed,
        images={
            REU_PUMP_BODY_SUBROUTINE_ADDR: REU_STREAM_PUMP_BODY_SUBROUTINE if body is None else body
        },
    )
    test.assertEqual(run.exit_pc, 0xEA31, "the subroutine must RTS to its caller")
    test.assertEqual(run.mpu.sp, 0xFF)
    return run


class ReuTrackedHandlerTest(unittest.TestCase):
    """REU_IRQ_HANDLER_TRACKED, EXECUTED on the repo's own 6502 (see
    _fakes.run_irq_handler) instead of pinning instruction offsets: the
    old tests carried the offset in the test NAME (test_pla_at_offset_105),
    so inserting one instruction broke all six and required renames —
    while the constraint they guard (a wrong branch displacement JAMs the
    CPU) is exactly what actually running the handler proves.

    Covers the tick-divider / lean-exit pattern (borrowed from the SID
    player: chain to $EA31 every Nth CIA #1 tick, ack + JMP $EA81 for a
    lean RTI the other N-1), the tracker-driven REC pump the entry JSRs at
    $C180, and the dst ring wrap. Each run is one chunk short of the
    governor's skip window; the governor has its own class below."""

    def _run(self, *, counter: int, dst: int | None = None, src: int = REU_MIC_BASE + 0x2211):
        from c64cast.audio.audio_handlers import (
            REU_IRQ_HANDLER_TRACKED,
            REU_PUMP_BODY_SUBROUTINE_ADDR,
            REU_PUMP_TICK_COUNTER_ADDR,
            REU_STREAM_PUMP_BODY_SUBROUTINE,
        )

        # The chunk that ends on a page boundary is the one the governor stops after.
        dst = RING_BUFFER_ADDR + 0x100 - REU_PUMP_CHUNK_SIZE if dst is None else dst
        seed = _tracker_seed(src, dst)
        seed[REU_PUMP_TICK_COUNTER_ADDR] = counter
        after = dst + REU_PUMP_CHUNK_SIZE - RING_BUFFER_ADDR
        r = RING_BUFFER_ADDR + (after - REU_PUMP_INITIAL_MARGIN) % RING_BUFFER_SIZE
        seed[READ_PTR_HI_ADDR] = r >> 8
        run = run_irq_handler(
            REU_IRQ_HANDLER_TRACKED,
            addr=REU_PUMP_HANDLER_ADDR,
            seed=seed,
            images={REU_PUMP_BODY_SUBROUTINE_ADDR: REU_STREAM_PUMP_BODY_SUBROUTINE},
        )
        run.src, run.dst = src, dst
        return run

    def test_on_cycle_tick_chains_and_reloads_the_divider(self):
        from c64cast.audio.audio_handlers import (
            REU_PUMP_TICK_COUNTER_ADDR,
            REU_PUMP_TICK_DIVIDER,
        )

        run = self._run(counter=1)
        self.assertEqual(run.exit_pc, 0xEA31, "Nth tick must chain the full kernal tail")
        self.assertEqual(run.memory.ram[REU_PUMP_TICK_COUNTER_ADDR], REU_PUMP_TICK_DIVIDER)
        self.assertEqual(run.mpu.sp, 0xFF, "handler must balance its own PHA/PLA")

    def test_off_cycle_tick_takes_the_lean_exit_and_acks_cia(self):
        from c64cast.audio.audio_handlers import (
            REU_PUMP_TICK_COUNTER_ADDR,
            REU_PUMP_TICK_DIVIDER,
        )
        from c64cast.hw.c64 import CIA1

        run = self._run(counter=REU_PUMP_TICK_DIVIDER)
        self.assertEqual(run.exit_pc, 0xEA81, "off-cycle ticks must take the lean exit")
        self.assertEqual(run.memory.ram[REU_PUMP_TICK_COUNTER_ADDR], REU_PUMP_TICK_DIVIDER - 1)
        assert run.memory.access is not None
        self.assertTrue(run.memory.access[CIA1.ICR], "lean exit must still ack CIA #1")
        self.assertEqual(run.mpu.sp, 0xFF)

    def test_every_tick_pumps_one_chunk_from_the_trackers(self):
        from c64cast.audio.audio_handlers import REU_CMD_FETCH_EXEC

        run = self._run(counter=2)  # off-cycle — the pump body runs on EVERY tick
        ram = run.memory.ram
        # REC programmed from the main-RAM trackers (never from register
        # read-back) and triggered:
        self.assertEqual(ram[0xDF07], REU_PUMP_CHUNK_SIZE & 0xFF)
        self.assertEqual(ram[0xDF08], (REU_PUMP_CHUNK_SIZE >> 8) & 0xFF)
        self.assertEqual(
            [ram[0xDF04], ram[0xDF05], ram[0xDF06]],
            [run.src & 0xFF, (run.src >> 8) & 0xFF, (run.src >> 16) & 0xFF],
        )
        self.assertEqual([ram[0xDF02], ram[0xDF03]], [run.dst & 0xFF, run.dst >> 8])
        self.assertEqual(ram[0xDF01], REU_CMD_FETCH_EXEC)
        # Both trackers advanced one chunk for the next tick.
        t = REU_AUDIO_SRC_TRACKER_ADDR
        src_after = ram[t] | (ram[t + 1] << 8) | (ram[t + 2] << 16)
        self.assertEqual(src_after, run.src + REU_PUMP_CHUNK_SIZE)
        dst_after = ram[t + 3] | (ram[t + 4] << 8)
        self.assertEqual(dst_after, run.dst + REU_PUMP_CHUNK_SIZE)

    def test_stores_only_to_the_rec_the_trackers_the_counter_and_the_stack(self):
        from c64cast.audio.audio_handlers import REU_PUMP_TICK_COUNTER_ADDR

        t = REU_AUDIO_SRC_TRACKER_ADDR
        allowed = (
            set(range(0xDF01, 0xDF09))
            | set(range(t, t + 5))
            | {REU_PUMP_TICK_COUNTER_ADDR}
            | set(range(0x0100, 0x0200))
        )
        for counter in (1, 2):
            for dst in (RING_BUFFER_ADDR, RING_BUFFER_END - REU_PUMP_CHUNK_SIZE):
                with self.subTest(counter=counter, dst=dst):
                    run = self._run(counter=counter, dst=dst, src=0x01FF80)
                    self.assertLessEqual(written_addresses(run), allowed)

    def test_dst_tracker_wraps_at_ring_end(self):
        # The last chunk before the ring end must wrap the dst tracker back
        # to the ring start (not $DF03 — that register goes stale whenever
        # the bank-swap pipeline ran between IRQs).
        last_chunk_dst = (RING_BUFFER_END_HI << 8) - REU_PUMP_CHUNK_SIZE
        run = self._run(counter=2, dst=last_chunk_dst)
        t = REU_AUDIO_SRC_TRACKER_ADDR
        self.assertEqual(run.memory.ram[t + 3], 0x00)
        self.assertEqual(run.memory.ram[t + 4], RING_BUFFER_HI)

    def test_skip_hook_seeds_tick_counter_to_one(self):
        # First IRQ must DEC the counter to 0, trigger reload+chain, then
        # N-1 lean exits follow. Seeding to 1 guarantees that on-cycle
        # right from the start regardless of what byte was at $C205.
        from c64cast.audio.audio_handlers import REU_PUMP_TICK_COUNTER_ADDR

        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        self.assertIn(f"{REU_PUMP_TICK_COUNTER_ADDR:04X}", fake.memories)
        self.assertEqual(fake.memories[f"{REU_PUMP_TICK_COUNTER_ADDR:04X}"], "01")


class ReuTrackedGovernorTest(unittest.TestCase):
    """REU_STREAM_PUMP_BODY_SUBROUTINE, executed through a JSR the way both
    of its callers reach it (the $C100 entry and the chunked bank-swap
    dispatcher). Under the bank-swap video DMAs the open-loop tracked pump
    lapped the NMI reader every 10.5-12 s (#544); the governed one must skip
    a chunk while its write head is half a ring ahead of R, pump otherwise
    (GovernorSkipWindowTest sweeps every gap), and return to its caller on
    both paths. One call pumps until the write head is in the skip window:
    the bank-swap dispatchers hold CIA #1 off for most of each frame, and one
    chunk per call left the pump short of the reader (#661)."""

    SRC = REU_MIC_BASE + 0x2211

    def _call(self, *, dst: int, r: int, df03: int | None = None):
        seed = _tracker_seed(self.SRC, dst)
        seed[READ_PTR_HI_ADDR] = r >> 8
        if df03 is not None:
            seed[0xDF03] = df03
        self._dst, self._r = dst, r
        return _jsr_tracked_governor(self, seed)

    def _pumped(self, run) -> bool:
        from c64cast.audio.audio_handlers import REU_CMD_FETCH_EXEC

        t = REU_AUDIO_SRC_TRACKER_ADDR
        ram = run.memory.ram
        src_after = ram[t] | (ram[t + 1] << 8) | (ram[t + 2] << 16)
        dst_after = ram[t + 3] | (ram[t + 4] << 8)
        chunks, rest = divmod(src_after - self.SRC, REU_PUMP_CHUNK_SIZE)
        triggered = ram[0xDF01] == REU_CMD_FETCH_EXEC
        self.assertEqual(rest, 0)
        self.assertEqual(triggered, chunks > 0, "a trigger and a tracker advance must go together")
        self.assertEqual(
            (dst_after - self._dst) % RING_BUFFER_SIZE,
            chunks * REU_PUMP_CHUNK_SIZE % RING_BUFFER_SIZE,
            "src and dst must advance together",
        )
        gap_hi = ((dst_after >> 8) - (self._r >> 8)) & 0x1F
        self.assertIn(gap_hi, (16, 17), "the call must leave the write head in the skip window")
        return triggered

    def test_skips_when_write_head_is_half_a_ring_ahead(self):
        r = RING_BUFFER_ADDR
        run = self._call(dst=r + REU_PUMP_INITIAL_MARGIN, r=r)
        self.assertFalse(self._pumped(run))
        t = REU_AUDIO_SRC_TRACKER_ADDR
        dst_after = run.memory.ram[t + 3] | (run.memory.ram[t + 4] << 8)
        self.assertEqual(dst_after, r + REU_PUMP_INITIAL_MARGIN, "a skip must not advance dst")

    def test_pumps_once_the_reader_has_overtaken_the_write_head(self):
        # W one page behind R reads as 31 pages ahead mod the ring, but no
        # pump can carry W past 16 pages ahead: only R overtaking W reaches
        # it. Skipping there would stall W for half a ring of lap-old audio
        # and leave the source behind the picture (#544).
        r = RING_BUFFER_ADDR + 0x1000
        self.assertTrue(self._pumped(self._call(dst=r - 0x100, r=r)))

    def test_pumps_when_write_head_is_less_than_half_a_ring_ahead(self):
        r = RING_BUFFER_ADDR
        run = self._call(dst=r + REU_PUMP_INITIAL_MARGIN - 0x100, r=r)
        self.assertTrue(self._pumped(run))

    def test_pumps_across_the_ring_wrap(self):
        # W near the ring's start, R near its end: W is a few pages ahead
        # once the wrap is accounted for, so it must pump.
        r = RING_BUFFER_END - 0x100
        self.assertTrue(self._pumped(self._call(dst=RING_BUFFER_ADDR + 0x200, r=r)))

    def test_reads_the_write_head_from_the_tracker_not_the_reu_register(self):
        # The bank-swap DMAs leave $DF03 pointing into video memory, so a
        # governor that read it would decide on garbage. Seed $DF03 with a
        # value that says "far ahead" while the tracker says "close behind".
        r = RING_BUFFER_ADDR
        run = self._call(dst=r + 0x100, r=r, df03=(r + REU_PUMP_INITIAL_MARGIN) >> 8)
        self.assertTrue(self._pumped(run))

    def test_one_call_catches_up_from_the_deepest_overtake(self):
        # The longest catch-up: the reader fourteen pages past the write head
        # (gap 18, the first that reads as an overtake), so the write head
        # has to travel 30 pages to reach the skip window.
        r = RING_BUFFER_ADDR + 0x1000
        dst = r - 0xE00
        self.assertEqual(((dst >> 8) - (r >> 8)) & 0x1F, REU_GOVERNOR_OVERTAKE_GAP_HI)
        self.assertTrue(self._pumped(self._call(dst=dst, r=r)))

    def test_the_heavy_bus_chunk_also_stops_at_the_skip_window(self):
        # The bitmap scenes patch REU_PUMP_CHUNK_SIZE_HEAVY_BUS into the
        # governed body, and only those scenes run it behind a dispatcher.
        from c64cast.audio.audio_handlers import (
            REU_STREAM_PUMP_BODY_SUBROUTINE,
            REU_STREAM_PUMP_BODY_SUBROUTINE_CHUNK_OFFSETS,
        )

        chunk = REU_PUMP_CHUNK_SIZE_HEAVY_BUS
        body = patch_chunk_size(
            REU_STREAM_PUMP_BODY_SUBROUTINE,
            REU_STREAM_PUMP_BODY_SUBROUTINE_CHUNK_OFFSETS,
            chunk,
        )
        r = RING_BUFFER_ADDR
        dst = r + REU_PUMP_INITIAL_MARGIN - 0x100
        seed = _tracker_seed(self.SRC, dst)
        seed[READ_PTR_HI_ADDR] = r >> 8
        run = _jsr_tracked_governor(self, seed, body)
        t = REU_AUDIO_SRC_TRACKER_ADDR
        ram = run.memory.ram
        src_after = ram[t] | (ram[t + 1] << 8) | (ram[t + 2] << 16)
        dst_after = ram[t + 3] | (ram[t + 4] << 8)
        self.assertEqual(src_after - self.SRC, 0x100, "one page of heavy-bus chunks")
        self.assertEqual(dst_after, r + REU_PUMP_INITIAL_MARGIN)


class ReuPositionSecondsTest(unittest.TestCase):
    """The mic's pump has no host queue to count, so its clock is the wall's."""

    def test_zero_before_arm(self):
        s = _new_streamer()
        # Not yet armed — falls through to host-DMA formula which is 0
        # for a fresh streamer (pushed_count=0, queued_samples=0).
        self.assertEqual(s.position_seconds(), 0.0)

    def test_the_microphones_pump_runs_on_the_wall_clock(self):
        import time as time_mod

        s = _new_streamer()
        s._reu_pump_armed = True
        s._reu_pump_start_time = time_mod.monotonic() - 5.0
        self.assertAlmostEqual(s.position_seconds(), 5.0, places=2)


class GovernorSkipWindowTest(unittest.TestCase):
    """The governed pump, EXECUTED on py65 at every ring gap: skip only for
    gap_hi in [REU_GOVERNOR_GAP_THRESHOLD_HI, REU_GOVERNOR_OVERTAKE_GAP_HI)
    (16-17), pump below it (0-15) and at or past it (18-31), where only the
    reader overtaking the write head can put the gap (#544)."""

    R = RING_BUFFER_ADDR + 0x0A40  # arbitrary, off a page boundary

    def _w(self, gap_hi: int) -> int:
        return RING_BUFFER_ADDR + ((self.R - RING_BUFFER_ADDR + (gap_hi << 8)) % RING_BUFFER_SIZE)

    def _tracked_pumped(self, gap_hi: int) -> bool:
        from c64cast.audio.audio_handlers import REU_CMD_FETCH_EXEC

        seed = _tracker_seed(REU_MIC_BASE + 0x2211, self._w(gap_hi))
        seed[READ_PTR_HI_ADDR] = self.R >> 8
        run = _jsr_tracked_governor(self, seed)
        return run.memory.ram[0xDF01] == REU_CMD_FETCH_EXEC

    def test_window_is_two_pages_above_half_a_ring(self):
        self.assertEqual((REU_GOVERNOR_GAP_THRESHOLD_HI, REU_GOVERNOR_OVERTAKE_GAP_HI), (16, 18))

    def test_the_governor_skips_only_inside_the_window(self):
        expected = {gap: not (16 <= gap < 18) for gap in range(32)}
        self.assertEqual({gap: self._tracked_pumped(gap) for gap in range(32)}, expected)

    def test_a_pump_cannot_carry_the_write_head_out_of_the_window(self):
        # The last gap that pumps below the window, plus one chunk of the
        # largest size the governor accepts, must still land below the
        # overtake bound — else the next tick reads an overtake and pumps on.
        from c64cast.audio.audio_handlers import REU_GOVERNOR_MAX_CHUNK

        last_pumping_gap_bytes = REU_GOVERNOR_GAP_THRESHOLD_HI << 8  # exclusive
        self.assertLess(
            (last_pumping_gap_bytes - 1 + REU_GOVERNOR_MAX_CHUNK) >> 8,
            REU_GOVERNOR_OVERTAKE_GAP_HI,
        )


class HostDmaServoTest(unittest.TestCase):
    """The host-DMA pacing servo (servo_period PI controller + the
    _next_pace_increment read/guard wrapper). Pure math + a stubbed read, no
    threads or hardware — the controller was factored out specifically so this
    is testable without a U64."""

    CHUNK_PERIOD = 1024 / 8000.0  # 0.128 s, matches the worker default

    def test_at_target_gap_is_nominal(self):
        # Gap exactly at target, no accumulated history → no correction.
        period, integ = servo_period(HOST_DMA_SERVO_TARGET_GAP, 0.0, chunk_period=self.CHUNK_PERIOD)
        self.assertAlmostEqual(period, self.CHUNK_PERIOD)
        self.assertEqual(integ, 0.0)

    def test_ahead_lengthens_behind_shortens(self):
        # W too far ahead (gap > target) → slow down (longer period).
        ahead, _ = servo_period(
            HOST_DMA_SERVO_TARGET_GAP + 1000, 0.0, chunk_period=self.CHUNK_PERIOD
        )
        self.assertGreater(ahead, self.CHUNK_PERIOD)
        # W too close behind (gap < target) → speed up (shorter period).
        behind, _ = servo_period(
            HOST_DMA_SERVO_TARGET_GAP - 1000, 0.0, chunk_period=self.CHUNK_PERIOD
        )
        self.assertLess(behind, self.CHUNK_PERIOD)
        self.assertGreaterEqual(behind, HOST_DMA_SERVO_PERIOD_MIN_FRAC * self.CHUNK_PERIOD)

    def test_period_is_clamped(self):
        # Extreme errors saturate at [MIN, MAX]·chunk_period.
        hi, _ = servo_period(RING_BUFFER_SIZE - 1, 1e9, chunk_period=self.CHUNK_PERIOD)
        self.assertAlmostEqual(hi, HOST_DMA_SERVO_PERIOD_MAX_FRAC * self.CHUNK_PERIOD)
        lo, _ = servo_period(0, -1e9, chunk_period=self.CHUNK_PERIOD)
        self.assertAlmostEqual(lo, HOST_DMA_SERVO_PERIOD_MIN_FRAC * self.CHUNK_PERIOD)

    def test_integrator_anti_windup(self):
        # A large constant error for many iters must not let the integral's
        # contribution exceed INTEG_CLAMP·chunk_period.
        integ = 0.0
        for _ in range(10_000):
            _, integ = servo_period(RING_BUFFER_SIZE - 1, integ, chunk_period=self.CHUNK_PERIOD)
        from c64cast.audio.audio_servo import HOST_DMA_SERVO_KI

        self.assertLessEqual(
            abs(HOST_DMA_SERVO_KI * integ), HOST_DMA_SERVO_INTEG_CLAMP * self.CHUNK_PERIOD + 1e-12
        )

    def test_constant_drift_converges(self):
        # Closed-loop sim: R consumes at the measured ~7690 B/s while W advances
        # one chunk per returned period. Feed gap=(W-R)%ring back in and assert
        # the gap converges to ~target, the period settles to the rate-match
        # value, and the gap never laps (0) or underruns (ring).
        r_rate = 7690.0
        chunk = 1024
        ring = RING_BUFFER_SIZE
        # Start where the prebuffer leaves W: ~6 chunks (6144 B) ahead of R=0.
        w = 6144.0
        r = 0.0
        integ = 0.0
        period = self.CHUNK_PERIOD
        gaps = []
        for _ in range(400):
            gap = int(w - r) % ring
            gaps.append(gap)
            self.assertGreater(gap, 0)  # never lapped
            self.assertLess(gap, ring)  # never underran
            period, integ = servo_period(gap, integ, chunk_period=self.CHUNK_PERIOD)
            # Advance the model one chunk: W by chunk_size, R by its rate × the
            # (servo-chosen) elapsed period.
            w += chunk
            r += r_rate * period
        settled = gaps[-100:]
        mean_gap = sum(settled) / len(settled)
        self.assertLess(abs(mean_gap - HOST_DMA_SERVO_TARGET_GAP), 250)
        # Steady period should track chunk_size / r_rate (the rate match).
        self.assertAlmostEqual(period, chunk / r_rate, delta=0.002)

    def test_next_pace_increment_guards_bad_reads(self):
        # _next_pace_increment falls back to open-loop chunk_period when the
        # servo is off; holds the integral term (the bare chunk_period at
        # integ 0) when the read fails/short or R is out of the ring; and runs
        # the controller for an in-ring read.
        s = _new_streamer(use_reu_pump=False)
        write_addr = RING_BUFFER_ADDR + HOST_DMA_SERVO_TARGET_GAP + 1500

        # Servo off → always open-loop regardless of what R reads.
        s.host_dma_servo = False
        self.assertEqual(
            s.servo.next_pace_increment(write_addr, self.CHUNK_PERIOD), self.CHUNK_PERIOD
        )

        s.host_dma_servo = True
        cases = {
            None: self.CHUNK_PERIOD,  # read failed
            b"\x00": self.CHUNK_PERIOD,  # short read (len 1)
            bytes([0x00, 0x00]): self.CHUNK_PERIOD,  # $0000 out of ring
            bytes([0x00, 0x70]): self.CHUNK_PERIOD,  # $7000 out of ring
        }
        for ret, expect in cases.items():
            s.servo.integ = 0.0
            s.api.read_memory = lambda a, n, timeout=1.0, _r=ret: _r  # type: ignore[method-assign]
            self.assertEqual(s.servo.next_pace_increment(write_addr, self.CHUNK_PERIOD), expect)

        # A failed read keeps the learned bus-halt correction rather than
        # dropping to the bare period, which would hand that drift back.
        s.servo.integ = 20000.0
        s.api.read_memory = lambda a, n, timeout=1.0: None  # type: ignore[method-assign]
        held = servo_hold_period(20000.0, chunk_period=self.CHUNK_PERIOD)
        self.assertGreater(held, self.CHUNK_PERIOD)
        self.assertEqual(s.servo.next_pace_increment(write_addr, self.CHUNK_PERIOD), held)
        self.assertEqual(s.servo.integ, 20000.0)

        # In-ring read: R=$4200, W=$4000+6000 → gap=(22384-16896)%8192=5488,
        # well above target, so the controller lengthens the period. Telemetry
        # records the gap.
        s.servo.integ = 0.0
        ahead_addr = RING_BUFFER_ADDR + 6000
        s.api.read_memory = lambda a, n, timeout=1.0: bytes([0x00, 0x42])  # type: ignore[method-assign]
        period = s.servo.next_pace_increment(ahead_addr, self.CHUNK_PERIOD)
        self.assertGreater(period, self.CHUNK_PERIOD)
        self.assertEqual(s.servo.gap_last, (ahead_addr - 0x4200) % RING_BUFFER_SIZE)

    def test_the_integral_term_carries_from_one_chunk_to_the_next(self):
        # The integrator is the standing bus-halt correction: each chunk's
        # controller output has to start from the last one's, or the servo is
        # proportional-only and parks the gap off target by the steady drift.
        s = _new_streamer(use_reu_pump=False)
        s.host_dma_servo = True
        s.servo.integ = 0.0
        s.api.read_memory = lambda a, n, timeout=1.0: bytes([0x00, 0x42])  # type: ignore[method-assign]
        write_addr = RING_BUFFER_ADDR + 6000
        gap = (write_addr - 0x4200) % RING_BUFFER_SIZE
        _, after_one = servo_period(gap, 0.0, chunk_period=self.CHUNK_PERIOD)
        _, after_two = servo_period(gap, after_one, chunk_period=self.CHUNK_PERIOD)
        s.servo.next_pace_increment(write_addr, self.CHUNK_PERIOD)
        self.assertNotEqual(after_one, 0.0)
        self.assertEqual(s.servo.integ, after_one)
        s.servo.next_pace_increment(write_addr, self.CHUNK_PERIOD)
        self.assertEqual(s.servo.integ, after_two)

    def test_ring_lead_smooths_the_gap(self):
        # One reading moves the lead a step toward the gap, never onto it, so
        # a torn R read cannot jump the A/V clock by a whole ring.
        s = _new_streamer(use_reu_pump=False)
        s.host_dma_servo = True
        s.servo.reset_for_consumer_start(4096)
        s.api.read_memory = lambda a, n, timeout=1.0: bytes([0x00, 0x40])  # type: ignore[method-assign]
        s.servo.next_pace_increment(RING_BUFFER_ADDR + 8000, self.CHUNK_PERIOD)
        self.assertAlmostEqual(s.servo.ring_lead, 4096 + RING_LEAD_EMA_ALPHA * (8000 - 4096))
        # R keeps moving, as a live consumer's does, at the same gap.
        for i in range(200):
            r_hi = 0x40 + (i % 2)
            s.api.read_memory = lambda a, n, timeout=1.0, _h=r_hi: bytes([0x00, _h])  # type: ignore[method-assign]
            w = RING_BUFFER_ADDR + 8000 + (r_hi - 0x40) * 0x100
            s.servo.next_pace_increment(w, self.CHUNK_PERIOD)
        self.assertAlmostEqual(s.servo.ring_lead, 8000, delta=1)

    def test_ring_lead_stays_unseeded_before_the_consumer_starts(self):
        # A worker that outlived stop()'s join can still read R once; that
        # reading must not turn the "no consumer" sentinel into a lead.
        s = _new_streamer(use_reu_pump=False)
        s.host_dma_servo = True
        s.servo.reset_after_stop()
        s.api.read_memory = lambda a, n, timeout=1.0: bytes([0x00, 0x40])  # type: ignore[method-assign]
        s.servo.next_pace_increment(RING_BUFFER_ADDR + 8000, self.CHUNK_PERIOD)
        self.assertEqual(s.servo.ring_lead, -1.0)
        self.assertEqual(s.position_seconds(), 0.0)


class ReuPumpLatchDerivationTest(unittest.TestCase):
    """The pump latch is derived, never a constant: pump period = chunk x the
    NMI period, and the NMI period tracks [audio].sample_rate. One derivation
    serves both the video and mic bring-ups (_program_reu_pump_rate)."""

    def test_8khz_reproduces_the_historical_constant(self):
        s = _new_streamer(sample_rate=8000)
        self.assertEqual(s._program_reu_pump_rate(REU_PUMP_CHUNK_SIZE), REU_PUMP_CIA1_LATCH_8KHZ)

    def test_12khz_default_is_not_the_8khz_constant(self):
        s = _new_streamer()
        latch = s._program_reu_pump_rate(REU_PUMP_CHUNK_SIZE)
        self.assertEqual(latch, MATCHED_LATCH_12KHZ)
        self.assertLess(latch, REU_PUMP_CIA1_LATCH_8KHZ)

    def test_latch_is_recorded_and_written(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        latch = s._program_reu_pump_rate(80)
        self.assertEqual(latch, 80 * 85 - 1)
        self.assertEqual(s._reu_cia1_latch_nominal, latch)
        self.assertEqual(fake.memories["DC04"], _packed_latch(latch))

    def test_period_past_16_bits_is_clamped_with_a_warning(self):
        """A CIA latch is two 8-bit registers, so the write would silently
        reduce the period modulo 65536 — landing anywhere, including a latch
        that fires the pump hundreds of times faster than matched. Reachable
        from config: c64.nmi_rate_safety bounds only the fast end of
        sample_rate, so a low rate passes validation."""
        s = _new_streamer(sample_rate=1000)
        with self.assertLogs("c64cast.audio.audio", level="WARNING") as cm:
            latch = s._program_reu_pump_rate(REU_PUMP_CHUNK_SIZE)
        self.assertEqual(latch, CIA_TIMER_LATCH_MAX)
        self.assertTrue(any("16-bit maximum" in m for m in cm.output), cm.output)


class GovernedPumpOverdriveTest(unittest.TestCase):
    """A governor can only skip, so a governed pump has to out-produce the
    reader by itself; a matched one does not once bus halts cost it CIA #1
    ticks (#544: the tracked pump fell ~1.6 kB/s short under mhires bank-swap
    video)."""

    def test_the_streams_pump_runs_faster_than_matched(self):
        for skip_hook in (False, True):
            with self.subTest(skip_hook=skip_hook):
                s = _new_streamer()
                _start_pump(s, chunk_size=64, skip_irq_vector_hook=skip_hook)
                latch = s._reu_cia1_latch_nominal
                self.assertEqual(latch, round(64 * 85 / REU_GOVERNOR_PUMP_OVERDRIVE) - 1)
                self.assertLess(latch, 64 * 85 - 1)

    def test_overdrive_outruns_the_measured_tick_loss(self):
        # 10.0 kB/s read against 8.4 kB/s matched delivery (#544): the factor
        # must at least cover that ratio, or the reader still laps the writer.
        self.assertGreater(REU_GOVERNOR_PUMP_OVERDRIVE, 10.0 / 8.4)


class ReuAudioRegionBoundTest(unittest.TestCase):
    def test_region_ends_at_or_below_the_video_staging_base(self):
        """The layout binding audio_handlers deliberately does not import (the
        audio layer keeps no dependency on the video layer). Asserted here so
        the two cannot drift apart silently."""
        from c64cast.video.modes_irq import REU_VIDEO_SCREEN_BASE

        self.assertLessEqual(REU_MIC_END, REU_VIDEO_SCREEN_BASE)


class StreamPumpArmDeliveryTest(unittest.TestCase):
    """The writes that arm the stream's pump, its $0314 patch above all, are
    confirmed, and what an arm that failed left behind is undone or stays
    owed to stop(). The install ahead of the arm is the mic pump's too
    (test_reu_mic.TrackedPumpDeliveryTest)."""

    TRIES = audio_mod.TRACKED_PUMP_INSTALL_TRIES
    KERNAL_IRQ = (KERNAL.IRQ_HANDLER & 0xFF, KERNAL.IRQ_HANDLER >> 8)
    PUMP_IRQ = (REU_PUMP_HANDLER_ADDR & 0xFF, REU_PUMP_HANDLER_ADDR >> 8)

    def _start(self, lose: int, times: int | None):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, lose, times)
        _start_pump(s)
        return s, fake

    @staticmethod
    def _vector_writes(fake: FakeAPI) -> list[tuple]:
        return [o[2] for o in fake.ops if o[:2] == ("write_regs", "0314")]

    def test_the_latch_and_the_vector_patch_are_flushed(self):
        _s, fake = self._start(0x0000, 0)
        ops = fake.ops
        latch = next(i for i, o in enumerate(ops) if o[:2] == ("write_memory", "DC04"))
        vector = next(i for i, o in enumerate(ops) if o[:2] == ("write_regs", "0314"))
        self.assertIn(("flush",), ops[latch:vector])
        self.assertIn(("flush",), ops[vector:])

    def test_lost_rec_or_latch_writes_abort_before_the_vector_patch(self):
        kernal_latch = _packed_latch(kernal_cia1_latch("NTSC"))
        for lost in (REU.ADDR_CONTROL, CIA1.TIMER_A_LO):
            with self.subTest(lost=f"${lost:04X}"):
                s = _new_streamer()
                fake = cast(FakeAPI, s.api)
                lose_writes_to(fake, lost, self.TRIES)
                with (
                    self.assertLogs("c64cast.audio.audio", level="ERROR"),
                    self.assertRaises(PumpInstallError),
                ):
                    _start_pump(s)
                self.assertNotIn(self.PUMP_IRQ, self._vector_writes(fake))
                # The pump rate the install may have landed goes back to the kernal's.
                self.assertEqual(fake.memories["DC04"], kernal_latch)

    def test_a_vector_patch_that_never_confirms_is_restored_to_the_kernal(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertEqual(self._vector_writes(fake)[-1], self.KERNAL_IRQ)
        self.assertEqual(fake.regs["DD0D"][0], 0x7F)

    def test_a_lost_vector_restore_is_resent(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES + 1)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertEqual(self._vector_writes(fake), [self.KERNAL_IRQ])
        self.assertFalse(s._irq_vector_restore_owed)

    def test_a_vector_restore_that_never_confirms_is_owed_to_stop(self):
        # Each patch lands but a redial moves the epoch behind it, so the pump
        # is live on $0314; then every restore is lost. So only
        # the owed restore puts the kernal back when the scene stops.
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        real_regs = fake.write_regs
        vector_writes = [0]

        def write_regs(base, *vals):
            if base.upper() == f"{VECTORS.IRQ:04X}" and vector_writes[0] < 2 * self.TRIES:
                vector_writes[0] += 1
                fake.delivery_epoch += 1
                if vector_writes[0] > self.TRIES:
                    return
            real_regs(base, *vals)

        fake.write_regs = write_regs  # type: ignore[method-assign]
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertEqual(fake.regs["0314"], self.PUMP_IRQ)
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)

    def _assert_entry_stubbed(self, fake: FakeAPI) -> None:
        # $0314 still names $C100, so every CIA #1 tick runs it: the stub
        # chains the kernal on each one, where the pump entry's divider did so
        # on every third (a slow jiffy clock, keyboard and cursor).
        self.assertEqual(fake.regs["0314"], self.PUMP_IRQ)
        self.assertEqual(fake.mem_files["C100"], REU_PUMP_HANDLER_STUB)
        self.assertEqual(fake.memories[f"{CIA1.ICR:04X}"], f"{CIA1.ICR_ENABLE_TIMER_A:02X}")
        # Under a mask: an IRQ may be fetching the entry the stub replaces.
        stub = max(
            i
            for i, o in enumerate(fake.ops)
            if o == ("write_memory_file", "C100", REU_PUMP_HANDLER_STUB)
        )
        icr = [o[2] for o in fake.ops[:stub] if o[:2] == ("write_memory", f"{CIA1.ICR:04X}")]
        self.assertEqual(icr[-1], f"{CIA1.ICR_DISABLE_ALL:02X}")

    def test_an_unwind_whose_vector_restore_never_lands_stubs_the_entry(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        real_regs = fake.write_regs
        vector_writes = [0]

        def write_regs(base, *vals):
            # Every patch lands behind a moved epoch; every restore is lost.
            if base.upper() == f"{VECTORS.IRQ:04X}":
                vector_writes[0] += 1
                fake.delivery_epoch += 1
                if vector_writes[0] > self.TRIES:
                    return
            real_regs(base, *vals)

        fake.write_regs = write_regs  # type: ignore[method-assign]
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertTrue(s._irq_vector_restore_owed)
        self._assert_entry_stubbed(fake)

    def test_a_stop_whose_vector_restore_never_lands_stubs_the_entry(self):
        s, fake = self._start(0x0000, 0)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        with self.assertLogs("c64cast.audio.audio", level="ERROR"):
            s.stop()
        self.assertTrue(s._irq_vector_restore_owed)
        self._assert_entry_stubbed(fake)

    def test_an_unmask_lost_after_the_entry_stub_is_owed_to_stop(self):
        # The stub's mask lands and every unmask after it is lost, so CIA #1
        # is left masked: no kernal jiffy IRQ at all. The next stop() lands
        # the vector restore, which alone would not unmask, so the unmask is
        # owed beside it.
        s, fake = self._start(0x0000, 0)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        real_memory = fake.write_memory
        lost_unmasks = [2 * self.TRIES]

        def write_memory(addr, data_hex):
            if str(addr).upper() == icr and data_hex == unmask and lost_unmasks[0]:
                lost_unmasks[0] -= 1
                fake.delivery_epoch += 1
                return
            real_memory(addr, data_hex)

        fake.write_memory = write_memory  # type: ignore[method-assign]
        with self.assertLogs("c64cast.audio.audio", level="ERROR"):
            s.stop()
        self.assertEqual(fake.memories[icr], f"{CIA1.ICR_DISABLE_ALL:02X}")
        self.assertTrue(s._cia1_unmask_owed)
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)
        self.assertEqual(fake.memories[icr], unmask)
        self.assertFalse(s._cia1_unmask_owed)

    @staticmethod
    def _drop_unmasks(fake: FakeAPI) -> list[bool]:
        """Lose every CIA #1 unmask while the returned flag holds True."""
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        real_memory = fake.write_memory
        dropping = [True]

        def write_memory(addr, data_hex):
            if dropping[0] and str(addr).upper() == icr and data_hex == unmask:
                fake.delivery_epoch += 1
                return
            real_memory(addr, data_hex)

        fake.write_memory = write_memory  # type: ignore[method-assign]
        return dropping

    def test_an_owed_unmask_at_stop_waits_behind_a_vector_restore(self):
        # A dispatcher install whose entry and every unmask after it are lost
        # leaves CIA #1 masked with nothing armed. The dispatcher's uninstall
        # keeps its own mask when its $0314 restore is lost, so stop() unmasks
        # only once $0314 is back at the kernal.
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        s = new_streamer(dither=False, use_reu_pump=True)
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, REU_PUMP_HANDLER_ADDR, self.TRIES)
        dropping = self._drop_unmasks(fake)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s, skip_irq_vector_hook=True)
        self.assertTrue(s._cia1_unmask_owed)
        self.assertEqual(fake.memories[icr], f"{CIA1.ICR_DISABLE_ALL:02X}")
        fake.regs["0314"] = (0x00, 0xC5)
        dropping[0] = False
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)
        self.assertEqual(fake.memories[icr], unmask)
        self.assertFalse(s._cia1_unmask_owed)
        restore = max(
            i for i, o in enumerate(fake.ops) if o == ("write_regs", "0314", self.KERNAL_IRQ)
        )
        unmasks = [i for i, o in enumerate(fake.ops) if o == ("write_memory", icr, unmask)]
        self.assertLess(restore, unmasks[-1])

    def test_an_owed_unmask_stays_owed_when_the_stop_restore_is_lost(self):
        # The failed restore stubs $C100, but $0314 may still name the stale
        # dispatcher rather than $C100, so the stub's own unmask must not lift
        # a mask the restore did not place.
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        s = new_streamer(dither=False, use_reu_pump=True)
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, REU_PUMP_HANDLER_ADDR, self.TRIES)
        dropping = self._drop_unmasks(fake)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s, skip_irq_vector_hook=True)
        self.assertTrue(s._cia1_unmask_owed)
        fake.regs["0314"] = (0x00, 0xC5)
        dropping[0] = False
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        with self.assertLogs("c64cast.audio.audio", level="ERROR"):
            s.stop()
        self.assertEqual(fake.regs["0314"], (0x00, 0xC5))
        self.assertNotEqual(fake.memories[icr], unmask)
        self.assertTrue(s._cia1_unmask_owed)
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)
        self.assertEqual(fake.memories[icr], unmask)
        self.assertFalse(s._cia1_unmask_owed)

    def test_a_pump_armed_under_an_owed_unmask_unmasks_cia1(self):
        # Masked, CIA #1 raises no IRQ at all, so a pump armed on $0314
        # without the unmask never runs.
        s, fake = self._start(0x0000, 0)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        dropping = self._drop_unmasks(fake)
        with self.assertLogs("c64cast.audio.audio", level="ERROR"):
            s.stop()
        self.assertTrue(s._cia1_unmask_owed)
        dropping[0] = False
        _start_pump(s)
        self.assertTrue(s._reu_pump_armed)
        self.assertEqual(fake.regs["0314"], self.PUMP_IRQ)
        self.assertEqual(fake.memories[f"{CIA1.ICR:04X}"], f"{CIA1.ICR_ENABLE_TIMER_A:02X}")
        self.assertFalse(s._cia1_unmask_owed)

    def test_an_arm_whose_owed_unmask_never_confirms_unwinds(self):
        # The pump would sit on $0314 under a mask that keeps it from running;
        # the unwind takes it off, and the unmask stays owed to stop().
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        s = new_streamer(dither=False, use_reu_pump=True)
        fake = cast(FakeAPI, s.api)
        s._cia1_unmask_owed = True
        dropping = self._drop_unmasks(fake)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)
        self.assertTrue(s._cia1_unmask_owed)
        dropping[0] = False
        s.stop()
        self.assertEqual(fake.memories[icr], unmask)
        self.assertFalse(s._cia1_unmask_owed)

    def test_a_dispatcher_entry_upload_pays_an_owed_unmask(self):
        # The confirmed entry stage already unmasked CIA #1, so a second unmask
        # at arm is one more write a lossy link could fail the install on.
        icr, unmask = f"{CIA1.ICR:04X}", f"{CIA1.ICR_ENABLE_TIMER_A:02X}"
        s = new_streamer(dither=False, use_reu_pump=True)
        fake = cast(FakeAPI, s.api)
        s._cia1_unmask_owed = True
        _start_pump(s, skip_irq_vector_hook=True)
        self.assertTrue(s._reu_pump_armed)
        self.assertFalse(s._cia1_unmask_owed)
        self.assertEqual(fake.ops.count(("write_memory", icr, unmask)), 1)

    def test_a_lost_vector_restore_at_stop_is_resent(self):
        # stop()'s restore is the last write that can take an armed pump off
        # $0314; one lost on the link would leave it running past the scene.
        s, fake = self._start(0x0000, 0)
        self.assertTrue(s._reu_pump_armed)
        lose_writes_to(fake, VECTORS.IRQ, 1)
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)

    def test_a_stop_restore_that_never_confirms_stays_owed(self):
        # The streamer is shared across scenes: a restore stop() could not
        # land is written again by the next stop(), whatever that scene armed.
        s, fake = self._start(0x0000, 0)
        lose_writes_to(fake, VECTORS.IRQ, self.TRIES)
        with self.assertLogs("c64cast.audio.audio", level="ERROR"):
            s.stop()
        self.assertEqual(fake.regs["0314"], self.PUMP_IRQ)
        self.assertTrue(s._irq_vector_restore_owed)
        s.stop()
        self.assertEqual(fake.regs["0314"], self.KERNAL_IRQ)
        self.assertFalse(s._irq_vector_restore_owed)

    def test_a_tracked_install_whose_latch_never_lands_parks_the_body(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, CIA1.TIMER_A_LO, self.TRIES)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s, skip_irq_vector_hook=True)
        self.assertEqual(fake.memories["C180"], "60")
        # The dispatcher owns $0314, so the unwind leaves it alone.
        self.assertEqual(self._vector_writes(fake), [])

    def test_a_failed_dispatcher_arm_puts_the_entry_stub_back_before_the_latch(self):
        # The dispatcher keeps JMPing to $C100 after the abort. Left in place,
        # the tracked entry's tick divider would chain the kernal on every
        # third tick once CIA #1 is back at the kernal latch.
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        lose_writes_to(fake, CIA1.TIMER_A_LO, self.TRIES)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR"),
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s, skip_irq_vector_hook=True)
        self.assertEqual(fake.mem_files["C100"], REU_PUMP_HANDLER_STUB)
        stub = max(
            i
            for i, o in enumerate(fake.ops)
            if o == ("write_memory_file", "C100", REU_PUMP_HANDLER_STUB)
        )
        icr = [o[2] for o in fake.ops[:stub] if o[:2] == ("write_memory", "DC0D")]
        self.assertEqual(icr[-1], "7F")
        latch = max(i for i, o in enumerate(fake.ops) if o[:2] == ("write_memory", "DC04"))
        self.assertLess(stub, latch)
        self.assertEqual(fake.memories["DC0D"], "81")


class StreamPumpEntryMaskTest(unittest.TestCase):
    """Under a bank-swap dispatcher the video pump's $C100 entry goes up the
    way the mic pump's does: CIA #1 masked first, unmasked after, since the
    dispatcher reaches $C100 on its own IRQs whatever $0314 holds."""

    def test_the_dispatcher_entry_upload_is_bracketed_by_a_cia1_mask(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        _start_pump(s, skip_irq_vector_hook=True)
        self.addCleanup(s.stop)
        self.assertTrue(s._reu_pump_armed)
        ops = fake.ops
        entry = next(
            i
            for i, o in enumerate(ops)
            if o[:2] == ("write_memory_file", "C100") and o[2] != REU_PUMP_HANDLER_STUB
        )
        icr = [(i, o[2]) for i, o in enumerate(ops) if o[:2] == ("write_memory", "DC0D")]
        self.assertEqual([v for i, v in icr if i < entry][-1:], ["7F"])
        self.assertEqual([v for i, v in icr if i > entry][:1], ["81"])

    def test_another_threads_loss_at_the_mask_flush_does_not_hold_back_the_entry(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        real_flush = fake.flush
        foreign_losses = [0]

        def lose_on_another_thread() -> None:
            fake.delivery_epoch += 1

        def flush(timeout=5.0):
            after_mask = fake.ops[-1:] == [("write_memory", "DC0D", "7F")]
            real_flush()
            if after_mask:
                foreign_losses[0] += 1
                render = threading.Thread(target=lose_on_another_thread)
                render.start()
                render.join()

        fake.flush = flush  # type: ignore[method-assign]
        _start_pump(s, skip_irq_vector_hook=True)
        self.addCleanup(s.stop)
        self.assertTrue(s._reu_pump_armed)
        self.assertEqual(foreign_losses[0], 1)
        entries = [
            o
            for o in fake.ops
            if o[:2] == ("write_memory_file", "C100") and o[2] != REU_PUMP_HANDLER_STUB
        ]
        self.assertEqual(len(entries), 1)


class StreamPrefillWriteFailureTest(unittest.TestCase):
    """A prefill slice whose write raises is resent as one the link lost is
    (test_reu_mic.MicRingPrefillDeliveryTest)."""

    LOST = REU_MIC_BASE + REU_UPLOAD_SLICE

    def _refuse_reu_writes_to(self, fake: FakeAPI, reu_offset: int, times: int | None) -> None:
        """Each of the first ``times`` REU writes at ``reu_offset`` raises, as
        socket DMA's reuwrite does when a redial fails or is refused under
        backoff. Unlike a lossy redial it leaves ``delivery_epoch`` alone."""
        real = fake.reu_write
        remaining = [times]

        def reu_write(offset, data):
            if offset == reu_offset and remaining[0] != 0:
                if remaining[0] is not None:
                    remaining[0] -= 1
                raise SocketDMAError("socket dma: did not answer the last redial")
            real(offset, data)

        fake.reu_write = reu_write  # type: ignore[method-assign]

    def test_a_slice_whose_write_raises_is_resent(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        self._refuse_reu_writes_to(fake, self.LOST, 1)
        _start_pump(s)
        self.assertEqual(
            dict(fake.socket_dma.reuwrites)[self.LOST],
            bytes([s._neutral_byte]) * REU_UPLOAD_SLICE,
        )

    def test_a_slice_whose_write_always_raises_aborts_before_the_nmi_bring_up(self):
        s = _new_streamer()
        fake = cast(FakeAPI, s.api)
        self._refuse_reu_writes_to(fake, self.LOST, None)
        with (
            self.assertLogs("c64cast.audio.audio", level="ERROR") as cm,
            self.assertRaises(PumpInstallError),
        ):
            _start_pump(s)
        self.assertTrue(any("plays without audio" in m for m in cm.output), cm.output)
        self.assertFalse(s._reu_pump_armed)
        self.assertNotIn(f"{NMI_ROUTINE_ADDR:04X}", fake.mem_files)


if __name__ == "__main__":
    unittest.main()
