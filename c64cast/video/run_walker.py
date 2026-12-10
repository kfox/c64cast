"""Applying a `frame_delta` payload on the C64, a run at a time, from the REU.

A 6502 source builder. The walker fetches each run's header and then its bytes
from the REU into one of two staging areas in turn, and hands the run to a
sink, which applies it however its target needs. It knows nothing of the
target: a sink is two pieces of source that read the run the walker staged.
Fetching run n+1 into the other area while the sink still applies run n is
what overlaps the REU with whatever the sink starts.

The walk is resumable. Its state lives in C64 RAM, and it stops after a
budget of bytes per call, so a frame can take several raster IRQs.

See docs/architecture/video-color.md#run_walkerpy--applying-runs-on-the-c64.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from c64cast.hw.c64 import REU
from c64cast.video import frame_delta

# The walker's own bytes, from the address it is given.
RUNS_LEFT = 0  # u16: the caller fetches the payload header's RUN_COUNT here
REU_POINTER = 2  # u16: the next payload byte to fetch, within its bank
REU_BANK = 4  # the payload's REU bank, which the caller stores
RUN = 5  # the run being applied: its frame_delta run header
STAGED = RUN + frame_delta.RUN_HEADER_BYTES  # u16: where its bytes were staged
PENDING = STAGED + 2  # nonzero while a staged run waits for the sink
STATE_BYTES = PENDING + 1

# Zero page the walk uses within one call.
_REMAINING_ZP = 0xFB  # u16: bytes of the run still to fetch
_BUDGET_ZP = 0xFD  # s16: bytes this call may still fetch


def store_held(register: str, label: str, *, verify: bool, index: str = "") -> str:
    """`STA register`, and on a link whose REU register writes can be lost,
    the read-back that repeats it until the register holds A."""
    if not verify:
        return f"STA {register}{index}"
    return f"""
        {label}:
            STA {register}{index}
            CMP {register}{index}
            BNE {label}
    """


@dataclass(frozen=True)
class RunSink:
    """What a walked run is applied to.

    `enter` is source run once at the start of each call, ahead of any
    run. `wait(busy)` is source that falls through once the sink can take a
    run and jumps to label `busy` when it cannot yet; the walk then stops and
    takes the run on its next call. `take` is source that applies the run at
    `RunWalker.run_offset`/`run_length`, staged at `RunWalker.staged`."""

    enter: str
    wait: Callable[[str], str]
    take: str


@dataclass(frozen=True)
class RunWalker:
    """A walk whose state is the `STATE_BYTES` bytes at `state`, staging runs
    of up to `max_run_bytes` in `areas`, and fetching them from the REU in
    `chunk_bytes` pieces. A call stops once it has fetched `budget_bytes`,
    each run counting `run_cost_bytes` more than its length for the work
    around it.

    A payload lies within one 64 KiB REU bank, whose number the caller
    stores at `bank` before `begin`: an Ultimate's REU reads $DF06 back as
    `(bank & 7) | $F8`, so the walk never takes its bank from the REU."""

    state: int
    areas: tuple[int, int]
    max_run_bytes: int
    chunk_bytes: int
    budget_bytes: int
    run_cost_bytes: int
    verify: bool = False

    def __post_init__(self) -> None:
        low, high = sorted(self.areas)
        assert low & 0xFF == high & 0xFF == 0, "the areas differ in their high byte only"
        assert low + self.max_run_bytes <= high, "a run fits its area"
        assert 0 < self.chunk_bytes <= 0xFF
        assert 0 < self.budget_bytes + self.max_run_bytes + self.run_cost_bytes < 0x8000

    @property
    def runs_left(self) -> int:
        return self.state + RUNS_LEFT

    @property
    def run_offset(self) -> int:
        return self.state + RUN + frame_delta.RUN_OFFSET

    @property
    def run_length(self) -> int:
        return self.state + RUN + frame_delta.RUN_LENGTH

    @property
    def staged(self) -> int:
        return self.state + STAGED

    @property
    def bank(self) -> int:
        return self.state + REU_BANK

    def begin(self) -> str:
        """Source that starts a walk at the run the REU's address register
        names within `bank`, with `runs_left` and `bank` already set."""
        s = self.state
        return f"""
            LDA ${REU.REU_ADDR_LO:04X}
            STA ${s + REU_POINTER:04X}
            LDA ${REU.REU_ADDR_MI:04X}
            STA ${s + REU_POINTER + 1:04X}
            LDA #$00
            STA ${s + PENDING:04X}
            STA ${s + STAGED:04X}
            LDA #${self.areas[1] >> 8:02X}
            STA ${s + STAGED + 1:04X}
        """

    def source(self, name: str, sink: RunSink, *, done: str, out: str) -> str:
        """Source, entered at label `name`, that walks on from where the last
        call stopped and jumps to `done` once every run has been taken, or to
        `out` when this call has spent its budget or the sink is busy."""
        s = self.state
        verify = self.verify
        flip = (self.areas[0] ^ self.areas[1]) >> 8
        budget = self.budget_bytes

        def held(register: int, label: str) -> str:
            return store_held(f"${register:04X}", f"{name}_{label}", verify=verify)

        return f"""
        {name}:
            LDA ${s + REU_POINTER:04X}
            {held(REU.REU_ADDR_LO, "ptr_lo")}
            LDA ${s + REU_POINTER + 1:04X}
            {held(REU.REU_ADDR_MI, "ptr_mi")}
            LDA ${self.bank:04X}
            {held(REU.REU_ADDR_HI, "bank")}
            LDA #$00
            {held(REU.LENGTH_HI, "len_hi")}
            LDA #${budget & 0xFF:02X}
            STA ${_BUDGET_ZP:02X}
            LDA #${budget >> 8:02X}
            STA ${_BUDGET_ZP + 1:02X}
            {sink.enter}
        {name}_next:
            LDA ${s + PENDING:04X}
            BEQ {name}_fetch
            {sink.wait(f"{name}_out")}
            {sink.take}
            LDA #$00
            STA ${s + PENDING:04X}
            LDA ${_BUDGET_ZP + 1:02X}
            BPL {name}_fetch
            JMP {name}_out
        {name}_fetch:
            LDA ${s + RUNS_LEFT:04X}
            BNE {name}_count
            LDA ${s + RUNS_LEFT + 1:04X}
            BNE {name}_borrow
            JMP {done}
        {name}_borrow:
            DEC ${s + RUNS_LEFT + 1:04X}
        {name}_count:
            DEC ${s + RUNS_LEFT:04X}
            LDA #${(s + RUN) & 0xFF:02X}
            {held(REU.C64_ADDR_LO, "head_lo")}
            LDA #${(s + RUN) >> 8:02X}
            {held(REU.C64_ADDR_HI, "head_hi")}
            LDA #${frame_delta.RUN_HEADER_BYTES:02X}
            {held(REU.LENGTH_LO, "head_len")}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
            LDA #$00
            {held(REU.C64_ADDR_LO, "area_lo")}
            LDA ${s + STAGED + 1:04X}
            EOR #${flip:02X}
            STA ${s + STAGED + 1:04X}
            {held(REU.C64_ADDR_HI, "area_hi")}
            LDA ${self.run_length:04X}
            STA ${_REMAINING_ZP:02X}
            LDA ${self.run_length + 1:04X}
            STA ${_REMAINING_ZP + 1:02X}
        {name}_chunk:
            LDA ${_REMAINING_ZP:02X}
            SEC
            SBC #${self.chunk_bytes:02X}
            TAX
            LDA ${_REMAINING_ZP + 1:02X}
            SBC #$00
            BCC {name}_tail
            STX ${_REMAINING_ZP:02X}
            STA ${_REMAINING_ZP + 1:02X}
            LDA #${self.chunk_bytes:02X}
            {held(REU.LENGTH_LO, "chunk_len")}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
            JMP {name}_chunk
        {name}_tail:
            LDA ${_REMAINING_ZP:02X}
            BEQ {name}_fetched
            {held(REU.LENGTH_LO, "tail_len")}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
        {name}_fetched:
            SEC
            LDA ${_BUDGET_ZP:02X}
            SBC ${self.run_length:04X}
            TAX
            LDA ${_BUDGET_ZP + 1:02X}
            SBC ${self.run_length + 1:04X}
            STA ${_BUDGET_ZP + 1:02X}
            TXA
            SEC
            SBC #${self.run_cost_bytes & 0xFF:02X}
            STA ${_BUDGET_ZP:02X}
            LDA ${_BUDGET_ZP + 1:02X}
            SBC #${self.run_cost_bytes >> 8:02X}
            STA ${_BUDGET_ZP + 1:02X}
            LDA #$01
            STA ${s + PENDING:04X}
            JMP {name}_next
        {name}_out:
            LDA ${REU.REU_ADDR_LO:04X}
            STA ${s + REU_POINTER:04X}
            LDA ${REU.REU_ADDR_MI:04X}
            STA ${s + REU_POINTER + 1:04X}
            JMP {out}
        """
