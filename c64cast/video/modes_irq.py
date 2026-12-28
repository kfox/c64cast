"""The C64-side IRQ-handler layer for tear-free double-buffered video.

The 6502 machine code the bitmap modes in `modes/` upload and drive per frame:
the $C500 bank-swap raster IRQ handlers (hires, mhires, their chunked
REU-audio merged dispatchers, and the host-DMA page-flip sibling
for scenes not staged in an REU), the $C700 frame-tracker layouts each handler reads
at vblank, the REU staging addresses near 14 MB, and the bring-up /
teardown plus per-frame push helpers that stage a frame and arm the
tracker. Pure Python over C64Backend — no numpy, no cv2 — so the whole
module runs under mypy --strict.

Nothing here decides WHEN a pipeline engages: that is scene_factory's
resolve_use_reu_staged / resolve_double_buffer, and the DisplayMode classes
own the per-frame compose + call order.

See docs/architecture/video-color.md#modes_irqpy--c64-side-irq-handlers--reu-push-helpers.
"""

from __future__ import annotations

import itertools
import logging
import math
import time
from functools import cache
from typing import NamedTuple

from c64cast.audio.audio_handlers import (
    REU_PUMP_BODY_SUBROUTINE_ADDR,
    REU_PUMP_HANDLER_ADDR,
    REU_PUMP_HANDLER_STUB,
)
from c64cast.hw.asm6502 import assemble, labels_of
from c64cast.hw.backend import C64Backend, HardwareProfile
from c64cast.hw.c64 import (
    CIA1,
    CIA2,
    CYCLES_PER_FRAME_NTSC,
    CYCLES_PER_FRAME_PAL,
    D018_HIRES_PAGE_A,
    D018_HIRES_PAGE_B,
    KERNAL,
    NMI_SAFE_MIN_PERIOD_CYCLES,
    RASTER_COMMIT_LAST_SAFE_LINE,
    RASTER_VBLANK_LINE,
    REU,
    SCREEN,
    VECTORS,
    VIC,
    VIC_BANK_0,
    VIC_BANK_2,
    halt_quantum_bytes,
)
from c64cast.hw.irq_unhook import confirm, unhook_raster_irq
from c64cast.hw.kawari import (
    COPY_HIRES_PALETTE_ASM,
    COPY_STAGED_PALETTE_ASM,
    DMA_COPY_DRAM,
    DMA_COUNT,
    FLAGS_BOTH_PORTS_DMA,
    HIRES_BLOCK,
    VIDEO_MEM_1_ADDR,
    VIDEO_MEM_1_VAL,
    VIDEO_MEM_2_ADDR,
    VIDEO_MEM_FLAGS,
)
from c64cast.hw.spans import Span
from c64cast.hw.uci import (
    CONTROL_NEXT_DATA,
    HANDSHAKE_MASK,
    PUSH_LOADED_COMMAND_ASM,
    STATE_BUSY,
    STATE_MASK,
    UCI_CONTROL,
)
from c64cast.video import frame_delta
from c64cast.video.run_walker import REU_BANK as RUN_WALKER_REU_BANK
from c64cast.video.run_walker import STATE_BYTES as RUN_WALKER_STATE_BYTES
from c64cast.video.run_walker import RunSink, RunWalker, store_held

log = logging.getLogger(__name__)


# The char-mode REU-staged screen push: 1000 bytes to REU SRAM via socket DMA
# opcode 0xFF07 (REUWRITE — bus-clean, no SID perturbation), then a REU→main
# DMA drops them into VIC's screen RAM in one shot. Color RAM ($D800) is never
# banked and stays on the regular DMAWRITE path.
#
# Single-buffer: the REU→main write lands in the currently-displayed $0400, so
# the screen is stomped during the transfer — one frame's artifact at most.
#
# This path drives the REU controller's REC registers from the host in four
# separate DMA writes, while the REU audio pump drives them from a CIA #1 IRQ
# on the C64, and that IRQ can run between any two of the writes. The pump
# reloads every register mid-sequence, so the push's trigger fires on a mix of its values and the
# pump's — a dropped frame, or the screen DMAd into the audio ring. So the two
# never run together — see reu_pump_skips_irq_hook.
REU_VIDEO_SCREEN_BASE = 0xE00000  # 14 MB in — way past any REU audio region
REU_VIDEO_SCREEN_LEN = SCREEN.N_CELLS  # 1000 bytes of PETSCII screen codes

# The REU-staged bitmap pipeline (double-buffer, bank-swap). Each frame is
# REUWRITE-staged into REU SRAM (bus-clean), then a pair of REU→main DMAs drop
# the bitmap + screen into the OFF-SCREEN VIC bank's addresses while the
# on-screen bank keeps being rendered (no visible tearing during the transfer).
# A C64-side raster IRQ at line $FB does the copy and, on a later field, writes
# the new $DD00 value to flip which bank VIC fetches from — a 1-cycle swap,
# held to the raster gate. The C64 side picks the bank, not the host: see
# BANK_SWAP_STATE_ADDR.
#
# Memory map (both banks always reserved while this path is active):
#   Bank 0: bitmap $2000-$3F3F, screen $0400-$07E7
#   Bank 2: bitmap $A000-$BF3F, screen $8400-$87E7
#   Bank 1 unchanged: audio ring at $4000-$5FFF
#   Color RAM at $D800 unused by hires (color encoded in screen RAM nibbles).
#
# REU staging layout, one slot per frame (slot k at k * REU_VIDEO_SLOT_STRIDE):
#   $E10000-$E11F3F  bitmap staging (8000 bytes)
#   $E12000-$E123E7  screen staging (1000 bytes)
#   $E123E8-$E127CF  second screen page (1000 bytes, flicker blend only)
#   $E13000-$E133E7  color staging (1000 bytes, mhires only)
#
# The host rotates through REU_VIDEO_SLOTS slots and the tracker names the one
# it just filled. A single slot let the host overwrite a frame while the C64
# was still copying it, and the copy committed with the top rows of one frame
# over the bottom rows of the next.
#
# A slot is in use from the snapshot to the end of its commit, which reads
# color RAM from it: the copy (about 2.4 fields on mhires with audio NMIs),
# then up to two more fields for the raster window, under
# _REU_SLOT_MAX_IN_USE_S. A blended mhires frame on a TeensyROM+ takes longer,
# up to five fields for the copy alone, and is past that figure by its commit
# but inside the rotation. The snapshot can be up to one host frame old, and the
# host refills a slot REU_VIDEO_SLOTS frames after it last filled it, so the
# count has to cover that window at the fastest push rate, 60 fps. Three slots
# covered it only up to about the default bitmap caps, and an explicit
# target_fps above them refilled a slot the C64 was still reading.
_REU_SLOT_MAX_IN_USE_S = 0.1
_REU_SLOT_MAX_PUSH_FPS = 60
#
# Coexistence: shares the REC controller and $0314 with the REU audio pump.
# The merged dispatchers below are what let the two run together — one $0314
# hook servicing both IRQ sources.
REU_VIDEO_BITMAP_BASE = 0xE10000
REU_VIDEO_BITMAP_LEN = SCREEN.BITMAP_BYTES  # 8000 bytes
REU_VIDEO_BITMAP_SCREEN_BASE = 0xE12000  # 1000-byte screen for hires
REU_VIDEO_BITMAP_SCREEN_LEN = SCREEN.N_CELLS
# MultiHires adds per-cell color RAM ($D800) on top of bitmap+screen. $D800 is
# not VIC-banked — one shared SRAM whatever the displayed bank — so the IRQ
# handler copies it right after the bank swap, ahead of the raster (see
# _bank_swap_dispatcher).
REU_VIDEO_BITMAP_COLOR_BASE = 0xE13000  # 1000-byte color RAM staging
REU_VIDEO_BITMAP_COLOR_LEN = SCREEN.N_CELLS
REU_VIDEO_SLOTS = 16
REU_VIDEO_SLOT_STRIDE = 0x4000
# Host frames between a slot's refill and the newest snapshot that can name
# it, at the fastest push rate; twice the in-use window leaves room for pushes
# that bunch up after a host stall.
assert (REU_VIDEO_SLOTS - 1) / _REU_SLOT_MAX_PUSH_FPS >= 2 * _REU_SLOT_MAX_IN_USE_S
assert REU_VIDEO_BITMAP_COLOR_BASE + REU_VIDEO_BITMAP_COLOR_LEN <= (
    REU_VIDEO_BITMAP_BASE + REU_VIDEO_SLOT_STRIDE
)
# The highest REU byte any slot reaches; hw_provision sizes the REU past it.
REU_VIDEO_TOP = (
    REU_VIDEO_BITMAP_COLOR_BASE
    + (REU_VIDEO_SLOTS - 1) * REU_VIDEO_SLOT_STRIDE
    + REU_VIDEO_BITMAP_COLOR_LEN
    - 1
)


def reu_bytes_to_stage_bitmap(profile: HardwareProfile) -> int:
    """The smallest REU the bitmap staging slots work in on `profile`'s link.
    One that holds them holds the char modes' REU_VIDEO_SCREEN_BASE too."""
    return profile.reu_bytes_needed(REU_VIDEO_BITMAP_BASE, REU_VIDEO_TOP + 1)


def reu_stages_bitmap(profile: HardwareProfile) -> bool:
    """Whether `profile`'s REU can hold the bitmap staging slots."""
    return profile.reu_holds(REU_VIDEO_BITMAP_BASE, REU_VIDEO_TOP + 1)


# C64-side bank-swap raster IRQ handler. Lives at $C500 (audio_handlers.py owns
# $C000-$C2FF for NMI DAC + REU pump handlers; api.py uses $C300/$C400
# for the SID player + re-INIT stub; big_text.py uses $C000-$C01F). The frame tracker at
# $C700-$C70F holds everything the IRQ needs per frame, packed
# contiguously so the host can stage a frame in one DMAWRITE.
BANK_SWAP_IRQ_HANDLER_ADDR = 0xC500
FRAME_TRACKER_ADDR = 0xC700

# Frame tracker layout (16 bytes at $C700-$C70F). The host packs this
# in a single 16-byte DMAWRITE per frame — the wire FIFO guarantees
# either all-new or all-old contents on the C64 side, so the IRQ never
# sees half-updated regs paired with a fresh ready flag.
#
#   $C700-$C706 : bitmap REU regs ($DF02-$DF08 pre-staged values, 7 bytes)
#                 c64_lo, c64_hi, reu_lo, reu_mi, reu_hi, len_lo, len_hi
#   $C707-$C70D : screen REU regs (same layout, 7 bytes)
#   $C70E       : border value to write to $D020
#   $C70F       : ready flag (1 = frame staged, 0 = no new frame)
#
# The host sets $C70F = 1 (last byte of the DMAWRITE blob) to arm, and the
# handler clears it when it starts copying that frame. A skipped IRQ (ready=0,
# nothing copied) just chains straight to kernal — costs ~20 cycles.
FRAME_TRACKER_LEN = 16
TRACKER_OFF_BITMAP_REGS = 0  # 7 bytes
TRACKER_OFF_SCREEN_REGS = 7  # 7 bytes
TRACKER_OFF_BORDER = 14  # 1 byte
TRACKER_OFF_READY_FLAG = 15  # 1 byte

# MultiHires tracker (24 bytes at $C700), the hires layout plus a third REC
# family for the 1000-byte color RAM and the bg0 byte for $D021. Same
# single-DMAWRITE packing, same ready flag.
#
#   $C700-$C706 : bitmap REU regs    ($DF02-$DF08 staged values)
#   $C707-$C70D : screen REU regs
#   $C70E-$C714 : color REU regs (dest = $D800, len = 1000)
#   $C715       : bg0 value to write to $D021
#   $C716       : dmcm's $D022 (low nibble) and $D023 (high); 0 on mhires
#   $C717       : ready flag
#
# dmcm uses this layout too, with its character set as the bitmap family.
#
# The hires and mhires dispatchers share BANK_SWAP_IRQ_HANDLER_ADDR ($C500)
# and FRAME_TRACKER_ADDR ($C700) because they're mutually exclusive (a
# scene only has one display mode at a time).
MHIRES_FRAME_TRACKER_LEN = 24
MHIRES_TRACKER_OFF_BITMAP_REGS = 0  # 7 bytes
MHIRES_TRACKER_OFF_SCREEN_REGS = 7  # 7 bytes
MHIRES_TRACKER_OFF_COLOR_REGS = 14  # 7 bytes
MHIRES_TRACKER_OFF_BG0 = 21  # 1 byte
MHIRES_TRACKER_OFF_BG1_BG2 = 22  # 1 byte
MHIRES_TRACKER_OFF_READY_FLAG = 23  # 1 byte

# Handler-owned state, past the longer tracker so no host frame write reaches
# it. The host cannot know which bank is on screen: it alternates its target
# per pushed frame, but the C64 commits a frame only at a vblank after the
# copy, and a host that stages the next frame first would aim it at the bank
# being displayed and repaint the picture in view. So the dispatcher keeps the
# displayed bank's $DD00 value here, copies into the other bank, and flips
# from this byte rather than from the tracker.
#
# Whether a copied frame is waiting for vblank lives here too, not in the
# ready flag. The host re-arms that flag at its own frame rate, and at 20 fps
# that is about every third field, roughly what an mhires copy plus the wait
# for vblank takes: a re-arm that discarded the copied frame restarted the
# copy so often that the picture updated a few times a second.
#
# And the frame being copied is a snapshot of the tracker, not the tracker.
# The commit writes bg0 and copies color RAM a field or more after the copy
# started, by when the host has usually staged a newer frame: reading those
# from the live tracker put the next frame's colors under this frame's bitmap.
#
# The hires commit writes the border only when it differs from the value it
# last wrote, kept here. The host pokes $D020 itself to show a loop is armed,
# and a commit that rewrote the border every frame would erase that at once.
# The host marks the value stale (bit 7 set) whenever it would have rewritten
# $D020 itself, so the next commit writes it.
BANK_SWAP_STATE_ADDR = 0xC718
assert FRAME_TRACKER_ADDR + MHIRES_FRAME_TRACKER_LEN == BANK_SWAP_STATE_ADDR
_DISPLAYED_BANK = BANK_SWAP_STATE_ADDR  # $DD00 value of the bank on screen
_HIDDEN_BANK_HI = BANK_SWAP_STATE_ADDR + 1  # $80 when the hidden bank is bank 2
_COPIED = BANK_SWAP_STATE_ADDR + 2  # nonzero: the hidden bank holds a frame to show
BORDER_SHOWN_ADDR = BANK_SWAP_STATE_ADDR + 3  # the $D020 value the last commit wrote
BORDER_STALE = 0x80  # bit 7 set: never a color, so the next commit writes its border
_SNAPSHOT = BANK_SWAP_STATE_ADDR + 4  # the copied frame's tracker
BANK_SWAP_STATE_INIT = bytes([CIA2.PORT_A_BANK_0, 0x00, 0x00, BORDER_STALE])
assert BANK_SWAP_STATE_ADDR + len(BANK_SWAP_STATE_INIT) == _SNAPSHOT
BANK_SWAP_STATE_LEN = len(BANK_SWAP_STATE_INIT) + MHIRES_FRAME_TRACKER_LEN

# A shot's palette goes on screen with the shot's first frame: the commit that
# flips to that frame starts the change. The host cues it by writing the
# machine's cue byte here in the same DMA as that frame's tracker, starting a
# byte early (`arm_frame`), so the C64 sees the cue and the frame together or
# neither. KAWARI_PALETTE_CUE starts the copy of a table staged in a VIC-II
# Kawari (kawari.COPY_STAGED_PALETTE_ASM). ULTIMATE_PALETTE_CUE pushes the
# command an Ultimate's command interface holds (uci.PUSH_LOADED_COMMAND_ASM):
# the firmware changes the palette as soon as the push arrives, so a push from
# the host lands fields before the frame it was sent behind.
# Every other frame's write starts at the tracker and leaves the cue alone, so
# a cued frame that a newer one replaces before it is shown hands the cue on.
#
# The page flips commit the live tracker and take the cue from here. The REU
# dispatchers commit a snapshot fields after the copy began, by when a newer
# frame may be cued, so each snapshot moves the cue into its own byte below
# and its commit fires that one.
#
# Both cue bytes are zero once the change has started. Until then the Kawari's
# registers have to hold the staging's setup, so the host waits for that
# before it reads the palette back.
#
# An Ultimate's push leaves an answer the interface holds until it is
# accepted, and the C64 accepts it too: a host that sent the accept on a timer
# could send it ahead of a push the commit had not made yet. The push sets
# _ANSWER_PENDING, and each IRQ after it checks the interface on its way out
# to the kernal, past the commit's deadline, until the answer is in.
PALETTE_CUE_STATE_ADDR = 0xC6FD
PALETTE_CUE_STATE_LEN = 3
_ANSWER_PENDING = PALETTE_CUE_STATE_ADDR
_SNAPSHOT_CUE = PALETTE_CUE_STATE_ADDR + 1
PALETTE_CUE_ADDR = PALETTE_CUE_STATE_ADDR + 2
assert PALETTE_CUE_ADDR + 1 == FRAME_TRACKER_ADDR
KAWARI_PALETTE_CUE = 0x01
# Bit 7, so the commit tells the two apart with a BMI.
ULTIMATE_PALETTE_CUE = 0x80


def _cue_source(cue: int) -> str:
    """Start the palette change the cue byte at `cue` names, and clear it.
    Position-independent: the page flips insert it wherever their flip is."""
    return f"""
            LDA ${cue:04X}
            BEQ cue_done
            BMI cue_ultimate
            {COPY_STAGED_PALETTE_ASM}
            LDA #$00
            STA ${cue:04X}
            BEQ cue_done
        cue_ultimate:
            {PUSH_LOADED_COMMAND_ASM}
            STA ${_ANSWER_PENDING:04X}
            LDA #$00
            STA ${cue:04X}
        cue_done:
    """


# Every swap handler leaves through this on its way to the kernal. The answer
# is accepted once the push's handshake bit has cleared and the interface has
# left BUSY; an interface back at IDLE has nothing to accept.
_ACCEPT_ANSWER_SOURCE = f"""
            LDA ${_ANSWER_PENDING:04X}
            BEQ to_kernal
            LDA ${UCI_CONTROL:04X}
            TAX
            AND #${HANDSHAKE_MASK:02X}
            BNE to_kernal
            TXA
            AND #${STATE_MASK:02X}
            BEQ accepted
            CMP #${STATE_BUSY:02X}
            BEQ to_kernal
            LDA #${CONTROL_NEXT_DATA:02X}
            STA ${UCI_CONTROL:04X}
        accepted:
            LDA #$00
            STA ${_ANSWER_PENDING:04X}
        to_kernal:
            JMP ${KERNAL.IRQ_HANDLER:04X}
"""
_ACCEPT_ANSWER = assemble(_ACCEPT_ANSWER_SOURCE, 0)

# The audio pump's entry points the merged dispatchers route to.
#
# The bank-swap dispatcher at $C500 sends non-raster IRQs (CIA #1) somewhere.
# Without the REU audio pump that is the kernal at $EA31. With it, the pump
# handler at $C100 (REU_IRQ_HANDLER_TRACKED, for both the video and the mic
# pump) wants every CIA #1 IRQ to run its REU→ring drain, and the two cannot
# both own $0314, so the dispatcher JMPs to $C100 instead. The 6502 can't
# preempt IRQ handlers (I flag), so audio and bank-swap serialize naturally —
# each fully completes its REC ($DF02-$DF08) use before returning. The audio
# handler at $C100 stays byte-for-byte identical (audio_handlers.py owns its
# bytes; this side only routes execution there).
AUDIO_HANDLER_INSTALL_ADDR = REU_PUMP_HANDLER_ADDR  # where audio.AudioStreamer uploads its REU pump
AUDIO_HANDLER_STUB = REU_PUMP_HANDLER_STUB  # JMP $EA31
# What $C180 holds until the audio pump uploads its body there: the merged
# dispatchers JSR $C180 themselves, so without it the first CIA #1 tick that
# latches during a REC family calls whatever an earlier scene or power-on left.
PUMP_BODY_STUB = bytes([0x60])  # RTS


# The raster window gate, shared by every swap handler.
#
# The REU dispatchers need it for their own reason: their in-IRQ copy takes
# several fields, so a flip at the end of it lands at an arbitrary line. They
# copy on one raster IRQ and commit on a later one, through this gate.
#
# The host-DMA handlers need it because of the host's writes.
# A host DMA write halts the 6510 for ~1.02 us/byte, so an 8000-byte bitmap
# push stalls it ~8.2 ms ≈ 128 raster lines. A raster IRQ that falls inside a
# halt does not run until the halt ends, and its $DD00 lands deep in the
# visible picture — the top band still shows the previous frame while the rest
# shows the new one. Measured on an Ultimate 64 over HDMI: 5.3% of flicker
# frames torn, seam at a median 30% of picture height.
#
# The host cannot avoid this by scheduling its writes, because it cannot learn
# where the raster is: polling $D012 over REST wedges the machine during
# playback, and extrapolating from a clock drifts past a whole field within
# seconds. So the decision is made on the C64, by the handler, from the one
# reading that is always current — $D012 at the moment it actually runs.
#
# Out of window the handler acks the IRQ and returns with the frame still
# pending (the host-DMA handlers' ready flag, the REU dispatchers' copied
# flag), so it simply commits on a later field. A deferred
# frame holds the previous one a field longer; it never shows two at once.
#
# A flip is invisible from the IRQ line through RASTER_COMMIT_LAST_SAFE_LINE,
# i.e. $D012 in [251, 255] u [0, 41]; a commit that writes after its flip ends
# earlier (PAGE_FLIP_COMMIT_LAST_SAFE_LINE, HIRES_COMMIT_LAST_SAFE_LINE,
# MHIRES_COMMIT_LAST_SAFE_LINE). Adding 5 rotates that split range into a
# contiguous 0..46, which is why the check costs one compare and one branch
# instead of two of each.
_RASTER_GATE_BIAS = (0x100 - RASTER_VBLANK_LINE) & 0xFF  # $05
_RASTER_GATE_LIMIT = _RASTER_GATE_BIAS + RASTER_COMMIT_LAST_SAFE_LINE + 1  # $2F
assert _RASTER_GATE_LIMIT <= 0xFF

# The last raster line a page flip's commit may start on. A cued Kawari
# palette copy starts up to 30 cycles after its flip and colors the picture's first
# line too, and under the flip's worst case a commit read on line 40 started
# it on line 51. The worst case is computed from these bytes in
# tests/test_commit_window.py.
PAGE_FLIP_COMMIT_LAST_SAFE_LINE = RASTER_COMMIT_LAST_SAFE_LINE - 2
_PAGE_FLIP_GATE_LIMIT = _RASTER_GATE_BIAS + PAGE_FLIP_COMMIT_LAST_SAFE_LINE + 1  # $2D

# $D012 is 8 bits and cannot tell line n from line n+256, but every line that
# aliases into the window is below the picture on both systems: NTSC 256-262
# and PAL 256-297 read back as 0-41. PAL 298-311 alias onto 42-55 and are
# conservatively rejected, which only forgoes a commit opportunity. No
# genuinely unsafe line (42-250) can alias into the window,
# since none of them exceed 255. One formulation is correct for PAL and NTSC.


# Chunked REC families.
#
# One REC DMA per family (bitmap = 8000 bytes ≈ 8 ms halt, screen = 1000 ≈
# 1 ms, color = 1000 ≈ 1 ms) loses NMIs. CIA #2 is edge-triggered through the
# NMI line: when a bus halt covers several NMI underflows, the ICR bit latches
# once and the rest collapse into the same edge — losing every NMI past the
# first per halt. Each lost NMI is a sample the reader never advances past, so
# the audio plays slow and flat. That holds for the REU pump's ring and for the
# DAC streamer's alike, since both read through the NMI.
#
# Empirically (2026-05-27 Cam Link D-vs-C diagnosis, 8 kHz): the one-REC mhires
# dispatcher lost ~30 % of NMI events per frame, slowing 8 kHz playback to
# ~5 600 Hz effective.
#
# So each REC goes out in BANK_SWAP_CHUNK_SIZE-byte chunks, so that no halt
# spans an underflow. At 1 cyc/byte the halt is the chunk length, and it has
# to fit inside the SHORTEST NMI period the audio streamer can arm
# (c64.NMI_SAFE_MIN_PERIOD_CYCLES), less the cycles from the halt's end to the
# handler's $DD0D ack — the same budget c64.halt_quantum_bytes sizes the
# host-side ring writes by. A chunk sized for the period at the requested rate
# is the trap: 100 bytes fits the 125-cycle period at 8 kHz but outlasts the
# 85-cycle period of the 12 kHz default, and REU-pump video audio then played
# ~17 % slow against the picture (#661). 50 bytes fits the budget too; 40 is
# what the best U64 run at 12 kHz used, alongside a 32-byte pump chunk (see
# REU_PUMP_CHUNK_SIZE_HEAVY_BUS for the figures, which changed both chunks at
# once). A badline stretches any halt by up to 43 cycles, more than any chunk
# worth its per-chunk overhead can leave free, so a stretched chunk can still
# lose a tick; a smaller one only leaves less of the stretch past the period.
#
# On a link with `reu_short_chunks` (the TeensyROM+), 40-byte chunks lose
# ticks anyway, though scripts/diags/reu_halt_probe.py measures its REU halt
# at the Ultimate's 1 cycle/byte plus 12 per transfer. Counted by the TR
# firmware's sample-store watch at 10 kHz NTSC on mhires, 40-byte chunks lost
# 3.8 % of the NMIs, 25-byte ones 0.003 % and 20-byte ones none, as many as
# the same video written without the REU. Shortening the TR's NMI-locked host
# write slices instead changed nothing, and with the lock off 20-byte chunks
# still halved the loss, so the size belongs to the link, not to its lock.
#
# At 12 kHz NTSC a badline on top of a 20-byte halt outlasts the period, and
# mhires lost 0.75 % of the NMIs, each one a click; 10-byte chunks lost 0.01 %.
# Holding back a chunk that CIA #2's timer says would reach the next sample
# still lost 0.14 %. The extra triggers cost frame rate unless the loop around
# them is unrolled (_copy_passes_source), which also beats the 20-byte loop:
# 14.9 frames/s against 13.3 at 10 kHz. The 40-byte chunks keep _chunk_loops,
# because their own loss was measured with its spacing.
#
# After each chunk DMA, only the LENGTH register decrements to 0; the src/dst
# registers auto-increment and stay valid across chunks, so the per-chunk
# inner body is just "reload length, retrigger" + the DEC/BNE counter.
#
# With the REU audio pump, CIA #1 loss is partially addressed by per-family
# pump JSR calls. After each family's chunk loop ends, the handler reads $DC0D
# / AND #$01 / BEQ skip / JSR $C180 — picking up any CIA #1 underflow that
# latched into the ICR during the family's halt time. Per-CHUNK pump checks
# would break the REC auto-increment (the pump body overwrites $DF02..$DF06
# with the audio REU/main addresses, so the next chunk would re-trigger a
# transfer from audio → audio rather than the next video slice); the
# per-family check is safe because each family begins with its own
# copy-from-tracker loop that re-sets REC. Without the pump the check is left
# out: reading $DC0D acks the kernal's own jiffy tick, which then never runs.
#
# Zero-page: the chunk counter lives at $FB (the canonical 4-byte user-free
# block $FB-$FE). asid_player.ZP_PTR uses $FB too; the ASID player's own IRQ
# handler owns $0314, so it never runs alongside a bank-swap dispatcher.
BANK_SWAP_CHUNK_SIZE = 40  # bytes per chunked REC DMA
BANK_SWAP_CHUNK_SIZE_SHORT = 10  # the same, on a link with reu_short_chunks
_SHORT_CHUNKS_PER_PASS = 4  # divides every family's chunk count
_RUN_WALKER_CHUNK_SIZE_SHORT = 20  # loses no NMI at the Kawari modes' 10 kHz
_CHUNK_COUNTER_ZP = 0xFB  # zero-page chunk counter
assert halt_quantum_bytes(NMI_SAFE_MIN_PERIOD_CYCLES) >= BANK_SWAP_CHUNK_SIZE, (
    "a bank-swap chunk's halt must fit inside the shortest NMI period the streamer arms"
)


# The longest REC a one-byte length can name.
REU_CHUNK_BYTES_MAX = 0xFF


def bank_swap_chunk_size(profile: HardwareProfile) -> int:
    """The REC chunk the bank-swap dispatchers copy in over `profile`'s link."""
    if profile.reu_short_chunks:
        return BANK_SWAP_CHUNK_SIZE_SHORT
    return BANK_SWAP_CHUNK_SIZE


def reu_chunk_bytes(profile: HardwareProfile, *, nmi_audio: bool) -> int:
    """The REC chunk a C64-driven REU copy uses over `profile`'s link: one
    whose halt an NMI audio player can sit out when `nmi_audio`, and
    otherwise the longest."""
    if not nmi_audio:
        return REU_CHUNK_BYTES_MAX
    if profile.reu_short_chunks:
        return _RUN_WALKER_CHUNK_SIZE_SHORT
    return BANK_SWAP_CHUNK_SIZE


def _chunk_source(name: str, chunk_bytes: int, *, verify: bool) -> str:
    """One REC trigger of `chunk_bytes`; the REC's addresses carry on from the
    chunk before."""
    return f"""
            LDA #${chunk_bytes:02X}
            {store_held(f"${REU.LENGTH_LO:04X}", f"{name}_lo", verify=verify)}
            LDA #$00
            {store_held(f"${REU.LENGTH_HI:04X}", f"{name}_hi", verify=verify)}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
    """


def _chunk_loops(
    name: str, chunks: int, chunk_bytes: int, *, verify: bool, alternate: bool = False
) -> str:
    """`chunks` REC triggers of `chunk_bytes` each, in runs the one-byte
    counter can count. `alternate` turns the flicker page between chunks: a
    copy outlasts a field, and the raster IRQ that turns it cannot run inside
    one."""
    loops = []
    for run, start in enumerate(range(0, chunks, 0xFF)):
        label = f"{name}_chunk{run}"
        chunk = (
            "JSR chunk_and_turn" if alternate else _chunk_source(label, chunk_bytes, verify=verify)
        )
        loops.append(
            f"""
            LDA #${min(0xFF, chunks - start):02X}
            STA ${_CHUNK_COUNTER_ZP:02X}
        {label}:
            {chunk}
            DEC ${_CHUNK_COUNTER_ZP:02X}
            BNE {label}
            """
        )
    return "".join(loops)


def _short_chunk_loop(name: str, chunks: int) -> str:
    """`_chunk_loops` for a link with short chunks, through `copy_passes`."""
    passes, rest = divmod(chunks, _SHORT_CHUNKS_PER_PASS)
    assert rest == 0 and 0 < passes <= 0xFF, (name, chunks)
    return f"""
            LDY #${passes:02X}
            JSR copy_passes
    """


def _copy_passes_source(chunk_bytes: int, *, verify: bool, flicker: bool) -> str:
    """The subroutine behind `_short_chunk_loop`: Y passes of
    _SHORT_CHUNKS_PER_PASS chunks, turning the flicker page between passes."""
    triggers = "".join(
        f"""
            {store_held(f"${REU.LENGTH_LO:04X}", f"pass_lo{i}", verify=verify)}
            STX ${REU.COMMAND:04X}
        """
        for i in range(_SHORT_CHUNKS_PER_PASS)
    )
    return f"""
        copy_passes:
            LDA #$00
            {store_held(f"${REU.LENGTH_HI:04X}", "pass_hi", verify=verify)}
            LDX #${REU.CMD_FETCH_EXEC:02X}
        copy_pass:
            LDA #${chunk_bytes:02X}
            {triggers}
            {"JSR turn_if_due" if flicker else ""}
            DEY
            BNE copy_pass
            RTS
    """


def _family_source(
    name: str,
    tracker_addr: int,
    family_bytes: int,
    *,
    banked: bool,
    pump: bool,
    chunk_bytes: int,
    verify: bool,
    alternate: bool = False,
    page_b: bool = False,
) -> str:
    """One REC family: load its registers from the tracker, aim a banked
    family at the hidden bank, then copy it in `chunk_bytes` chunks.

    `page_b` copies the flicker pair's second screen page after it. That page
    is staged right behind the first, so the REC's REU address has already
    reached it and only the C64 address is set again.

    The bitmap and screen destinations differ between bank 0 ($2000, $0400)
    and bank 2 ($A000, $8400) only in bit 7 of the high byte, so the handler
    replaces that bit with the hidden bank's rather than trusting the host's.
    """
    chunks, rest = divmod(family_bytes, chunk_bytes)
    assert rest == 0 and 0 < chunk_bytes <= 0xFF, (family_bytes, chunk_bytes)

    def copy(label: str) -> str:
        if chunk_bytes == BANK_SWAP_CHUNK_SIZE_SHORT:
            return _short_chunk_loop(label, chunks)
        return _chunk_loops(label, chunks, chunk_bytes, verify=verify, alternate=alternate)

    aim = (
        f"""
            LDA ${tracker_addr + 1:04X}
            AND #$7F
            ORA ${_HIDDEN_BANK_HI:04X}
            {store_held(f"${REU.C64_ADDR_HI:04X}", f"{name}_aim", verify=verify)}
        """
        if banked
        else ""
    )
    tick = (
        f"""
            LDA ${CIA1.ICR:04X}
            AND #$01
            BEQ {name}_done
            JSR ${REU_PUMP_BODY_SUBROUTINE_ADDR:04X}
        {name}_done:
        """
        if pump
        else ""
    )
    second_page = (
        f"""
            LDA #${VIC_BANK_0.SCREEN_ALT & 0xFF:02X}
            {store_held(f"${REU.C64_ADDR_LO:04X}", f"{name}_b_lo", verify=verify)}
            LDA #${VIC_BANK_0.SCREEN_ALT >> 8:02X}
            ORA ${_HIDDEN_BANK_HI:04X}
            {store_held(f"${REU.C64_ADDR_HI:04X}", f"{name}_b_hi", verify=verify)}
            {copy(f"{name}_b")}
        """
        if page_b
        else ""
    )
    return f"""
            LDX #$04
        {name}_regs:
            LDA ${tracker_addr:04X},X
            {store_held(f"${REU.C64_ADDR_LO:04X}", f"{name}_reg", verify=verify, index=",X")}
            DEX
            BPL {name}_regs
        {aim}
        {copy(name)}
        {second_page}
        {tick}
    """


# Flicker blend ([color].flicker_tolerance): the page every field shows.
#
# $D018 itself is the phase: the EOR turns the matrix nibble between the two
# offsets and leaves the bitmap's alone, so there is no state to seed.
#
# The turn is ahead of the raster gate and of the copied flag, because the
# alternation must keep the field rate whatever the host is doing. A late turn
# mistimes the blended cells' colors for part of a field; a dropped one breaks
# the fusion for two.
#
# A page is chosen by the field and a bank by the commit, so a flip on either
# phase keeps the pair in step, and the commit need not wait for one phase.
def _turn_page_source(chunk_bytes: int, *, verify: bool) -> str:
    chunk_and_turn = (
        ""
        if chunk_bytes == BANK_SWAP_CHUNK_SIZE_SHORT
        else f"""
        chunk_and_turn:
            {_chunk_source("turning", chunk_bytes, verify=verify)}
        """
    )
    return f"""
        {chunk_and_turn}
        turn_if_due:
            LDA ${VIC.D019_IRQ_FLAGS:04X}
            LSR A
            BCC turned
            LDA #$01
            STA ${VIC.D019_IRQ_FLAGS:04X}
        turn_page:
            LDA ${VIC.D018_MEMORY:04X}
            EOR #${D018_HIRES_PAGE_A ^ D018_HIRES_PAGE_B:02X}
            STA ${VIC.D018_MEMORY:04X}
        turned:
            RTS
    """


def _bank_swap_dispatcher(
    *,
    tracker_len: int,
    hidden: tuple[tuple[int, int], ...],
    after_flip: tuple[tuple[int, int], ...],
    bg0_off: int | None,
    border_off: int | None,
    ready_off: int,
    bg1_bg2_off: int | None = None,
    pump: bool,
    last_line: int,
    chunk_bytes: int,
    verify: bool,
    flicker: bool = False,
) -> bytes:
    """Assemble a REU bank-swap dispatcher for $C500, copying in
    `chunk_bytes` REC chunks.

    A raster IRQ does up to two things, in this order:

    * **Commit** the frame the hidden bank holds, and only while the raster
      gate says the beam is outside the picture: write the shared background
      colors the mode has, flip $DD00 to the
      hidden bank, write the border if it changed, start the frame's palette
      copy if it was cued, copy the ``after_flip`` families. Out of the window
      the frame waits for the next field, and nothing is copied over it.
    * **Copy** a staged frame (ready flag set) into the now-hidden bank: clear
      the ready flag, take the palette cue, snapshot the tracker, copy the
      ``hidden`` families, mark the bank copied. A host that re-arms during
      the copy leaves the flag set, and its frame is copied after this one is
      shown.

    Splitting them is what keeps the flip in vblank. The copy takes several
    fields (about 40 ms of chunks for an mhires frame at the 12 kHz default),
    so a flip at the end of it lands wherever the raster happens to be, and
    the picture shows the old frame above that line and the new one below.

    The snapshot is retried until the ready flag is still clear after it: the
    host writes the tracker in one DMA with the flag last, and a DMA landing
    between two of the loop's reads would otherwise leave half of each frame.

    ``hidden`` and ``after_flip`` are one ``(tracker_offset, length)`` per REC
    DMA. A ``hidden`` family is aimed at the hidden bank. ``after_flip`` is
    for color RAM, which is not banked: copying it before the flip would put
    the new colors under the old bitmap for a field, and copying it right
    after the flip outruns the raster — a 40-byte chunk costs ~100 cycles
    with NMIs taken, against the ~500 the beam spends on one 40-cell row —
    so it lands ahead of every row it changes, once the commit starts early
    enough for the first chunk to beat row 0 (``last_line``).

    ``pump`` routes non-raster IRQs to the REU audio pump at $C100 and checks
    for a pending pump tick after each family; without it they chain to the
    kernal.

    ``verify`` reads each REU register back after writing it, and writes it
    again until it holds, for a link whose register writes can be lost.

    ``last_line`` is the last raster line the commit may start on, which a
    commit that writes or copies after the flip has to pull in (see
    HIRES_COMMIT_LAST_SAFE_LINE and MHIRES_COMMIT_LAST_SAFE_LINE).

    ``flicker`` shows the other screen page every field, and copies a second
    page behind the screen family, the last of ``hidden``.
    """
    assert tracker_len <= MHIRES_FRAME_TRACKER_LEN
    gate_limit = _RASTER_GATE_BIAS + last_line + 1
    assert gate_limit <= _RASTER_GATE_LIMIT, (
        "a commit window cannot reach past RASTER_COMMIT_LAST_SAFE_LINE"
    )
    ready = FRAME_TRACKER_ADDR + ready_off
    nonraster = AUDIO_HANDLER_INSTALL_ADDR if pump else KERNAL.IRQ_HANDLER
    bg0 = f"LDA ${_SNAPSHOT + bg0_off:04X}\n STA $D021" if bg0_off is not None else ""
    bg1_bg2 = (
        f"""
            LDA ${_SNAPSHOT + bg1_bg2_off:04X}
            STA ${VIC.D022_BG1:04X}
            LSR A
            LSR A
            LSR A
            LSR A
            STA ${VIC.D023_BG2:04X}
        """
        if bg1_bg2_off is not None
        else ""
    )
    border = (
        f"""
            LDA ${_SNAPSHOT + border_off:04X}
            CMP ${BORDER_SHOWN_ADDR:04X}
            BEQ border_done
            STA $D020
            STA ${BORDER_SHOWN_ADDR:04X}
        border_done:
        """
        if border_off is not None
        else ""
    )
    commit_families = "".join(
        _family_source(
            f"f{i}",
            _SNAPSHOT + off,
            n,
            banked=False,
            pump=pump,
            chunk_bytes=chunk_bytes,
            verify=verify,
        )
        for i, (off, n) in enumerate(after_flip)
    )
    copy_families = "".join(
        _family_source(
            f"h{i}",
            _SNAPSHOT + off,
            n,
            banked=True,
            pump=pump,
            chunk_bytes=chunk_bytes,
            verify=verify,
            alternate=flicker,
            page_b=flicker and i == len(hidden) - 1,
        )
        for i, (off, n) in enumerate(hidden)
    )
    copy_passes = (
        _copy_passes_source(chunk_bytes, verify=verify, flicker=flicker)
        if chunk_bytes == BANK_SWAP_CHUNK_SIZE_SHORT
        else ""
    )
    source = f"""
            LDA $D019
            AND #$01
            BNE raster
            JMP ${nonraster:04X}
        raster:
            STA $D019
            {"JSR turn_page" if flicker else ""}
            LDA ${_COPIED:04X}
            BNE gate
            JMP copy
        gate:
            LDA $D012
            CLC
            ADC #${_RASTER_GATE_BIAS:02X}
            CMP #${gate_limit:02X}
            BCC commit
            JMP chain
        commit:
            {bg0}
            {bg1_bg2}
            LDA ${_DISPLAYED_BANK:04X}
            EOR #${CIA2.PORT_A_BANK_0 ^ CIA2.PORT_A_BANK_2:02X}
            STA ${_DISPLAYED_BANK:04X}
            STA ${CIA2.PORT_A:04X}
            {border}
            {_cue_source(_SNAPSHOT_CUE)}
            {commit_families}
            LDA #$00
            STA ${_COPIED:04X}
        copy:
            LDA ${ready:04X}
            BNE snapshot
            JMP chain
        snapshot:
            LDA #$00
            STA ${ready:04X}
            LDA ${PALETTE_CUE_ADDR:04X}
            BEQ snapshot_regs
            STA ${_SNAPSHOT_CUE:04X}
            LDA #$00
            STA ${PALETTE_CUE_ADDR:04X}
        snapshot_regs:
            LDX #${tracker_len - 1:02X}
        snapshot_byte:
            LDA ${FRAME_TRACKER_ADDR:04X},X
            STA ${_SNAPSHOT:04X},X
            DEX
            BPL snapshot_byte
            LDA ${ready:04X}
            BNE snapshot
            LDA ${_DISPLAYED_BANK:04X}
            LSR A
            LSR A
            LDA #$00
            ROR A
            STA ${_HIDDEN_BANK_HI:04X}
            {copy_families}
            LDA #$01
            STA ${_COPIED:04X}
        chain:
            {_ACCEPT_ANSWER_SOURCE}
            {copy_passes}
            {_turn_page_source(chunk_bytes, verify=verify) if flicker else ""}
    """
    code = assemble(source, BANK_SWAP_IRQ_HANDLER_ADDR)
    assert BANK_SWAP_IRQ_HANDLER_ADDR + len(code) <= PALETTE_CUE_STATE_ADDR
    return code


# $DD00 bit 1 is set for bank 0 and clear for bank 2, which is what the copy
# phase's LSR/LSR/ROR turns into the hidden bank's bit 7.
assert CIA2.PORT_A_BANK_0 & 0x02 and not CIA2.PORT_A_BANK_2 & 0x02
assert VIC_BANK_2.BITMAP == VIC_BANK_0.BITMAP | 0x8000
assert VIC_BANK_2.SCREEN == VIC_BANK_0.SCREEN | 0x8000


# The last raster line a hires commit may start on. A cued Kawari palette copy
# starts 44 cycles after the flip and has to beat the picture's first line too,
# whose side border would otherwise show the previous frame's color beside the
# new picture. Under the same worst case as the flip, a commit read on line 40
# started it on line 51. The worst case is computed from these bytes in
# tests/test_commit_window.py.
HIRES_COMMIT_LAST_SAFE_LINE = RASTER_COMMIT_LAST_SAFE_LINE - 2


def _hires_dispatcher(
    *,
    pump: bool,
    chunk_bytes: int = BANK_SWAP_CHUNK_SIZE,
    verify: bool = False,
    flicker: bool = False,
) -> bytes:
    return _bank_swap_dispatcher(
        tracker_len=FRAME_TRACKER_LEN,
        hidden=(
            (TRACKER_OFF_BITMAP_REGS, REU_VIDEO_BITMAP_LEN),
            (TRACKER_OFF_SCREEN_REGS, REU_VIDEO_BITMAP_SCREEN_LEN),
        ),
        after_flip=(),
        bg0_off=None,
        border_off=TRACKER_OFF_BORDER,
        ready_off=TRACKER_OFF_READY_FLAG,
        pump=pump,
        last_line=HIRES_COMMIT_LAST_SAFE_LINE,
        chunk_bytes=chunk_bytes,
        verify=verify,
        flicker=flicker,
    )


# The last raster line an mhires commit may start on. Its color-RAM copy runs
# after the flip, and the chunk holding cell row 0's colors has to land before
# row 0's badline (51) fetches them, or that frame shows the new bitmap under
# the previous frame's colors in the top row. From the raster read to the end
# of that chunk the handler spends about 195 cycles of its own, 30 of them a
# cued Kawari palette copy started ahead of the color RAM; audio NMIs at
# the fastest rate the streamer arms take over half the CPU on top of that,
# and one audio-ring write's DMA halt can land in it. That comes to about 16
# PAL lines, so a commit read at the end of line 45 finished the chunk on line 62. The
# worst case is computed from these bytes in tests/test_commit_window.py.
MHIRES_COMMIT_LAST_SAFE_LINE = 32
# The same when each REU register write is read back: row 0's colors take four
# BANK_SWAP_CHUNK_SIZE_SHORT chunks, and the read-backs before their triggers
# land past line 50 from a read on line 32, or on line 30 in dmcm, whose
# window ends _DMCM_EARLIER_LINES before this one.
MHIRES_COMMIT_LAST_SAFE_LINE_VERIFIED = 30


def _mhires_last_line(*, verify: bool) -> int:
    return MHIRES_COMMIT_LAST_SAFE_LINE_VERIFIED if verify else MHIRES_COMMIT_LAST_SAFE_LINE


def _mhires_dispatcher(
    *,
    pump: bool,
    chunk_bytes: int = BANK_SWAP_CHUNK_SIZE,
    verify: bool = False,
    flicker: bool = False,
) -> bytes:
    return _bank_swap_dispatcher(
        tracker_len=MHIRES_FRAME_TRACKER_LEN,
        hidden=(
            (MHIRES_TRACKER_OFF_BITMAP_REGS, REU_VIDEO_BITMAP_LEN),
            (MHIRES_TRACKER_OFF_SCREEN_REGS, REU_VIDEO_BITMAP_SCREEN_LEN),
        ),
        after_flip=((MHIRES_TRACKER_OFF_COLOR_REGS, REU_VIDEO_BITMAP_COLOR_LEN),),
        bg0_off=MHIRES_TRACKER_OFF_BG0,
        border_off=None,
        ready_off=MHIRES_TRACKER_OFF_READY_FLAG,
        pump=pump,
        last_line=_mhires_last_line(verify=verify),
        chunk_bytes=chunk_bytes,
        verify=verify,
        flicker=flicker,
    )


BANK_SWAP_IRQ_HANDLER = _hires_dispatcher(pump=False)
MHIRES_BANK_SWAP_IRQ_HANDLER = _mhires_dispatcher(pump=False)
BANK_SWAP_CHUNKED_PLUS_AUDIO_IRQ_HANDLER = _hires_dispatcher(pump=True)
MHIRES_BANK_SWAP_CHUNKED_PLUS_AUDIO_IRQ_HANDLER = _mhires_dispatcher(pump=True)


# dmcm's character set, padded to a whole number of either chunk size.
DMCM_CHARSET_FAMILY_LEN = 2080
assert DMCM_CHARSET_FAMILY_LEN >= 2048 and not DMCM_CHARSET_FAMILY_LEN % BANK_SWAP_CHUNK_SIZE

# How many lines before mhires's a dmcm commit has to start, for the two more
# registers it writes before the flip.
_DMCM_EARLIER_LINES = 1


@cache
def _dmcm_dispatcher(*, pump: bool, chunk_bytes: int, verify: bool) -> bytes:
    return _bank_swap_dispatcher(
        tracker_len=MHIRES_FRAME_TRACKER_LEN,
        hidden=(
            (MHIRES_TRACKER_OFF_BITMAP_REGS, DMCM_CHARSET_FAMILY_LEN),
            (MHIRES_TRACKER_OFF_SCREEN_REGS, REU_VIDEO_BITMAP_SCREEN_LEN),
        ),
        after_flip=((MHIRES_TRACKER_OFF_COLOR_REGS, REU_VIDEO_BITMAP_COLOR_LEN),),
        bg0_off=MHIRES_TRACKER_OFF_BG0,
        bg1_bg2_off=MHIRES_TRACKER_OFF_BG1_BG2,
        border_off=None,
        ready_off=MHIRES_TRACKER_OFF_READY_FLAG,
        pump=pump,
        last_line=_mhires_last_line(verify=verify) - _DMCM_EARLIER_LINES,
        chunk_bytes=chunk_bytes,
        verify=verify,
    )


def dmcm_bank_swap_irq_handler(profile: HardwareProfile, *, pump: bool) -> bytes:
    """`bank_swap_irq_handler` for a dmcm scene."""
    return _dmcm_dispatcher(
        pump=pump,
        chunk_bytes=bank_swap_chunk_size(profile),
        verify=profile.reu_register_writes_unreliable,
    )


@cache
def _dispatcher(
    *, mhires: bool, pump: bool, chunk_bytes: int, verify: bool, flicker: bool
) -> bytes:
    build = _mhires_dispatcher if mhires else _hires_dispatcher
    return build(pump=pump, chunk_bytes=chunk_bytes, verify=verify, flicker=flicker)


def bank_swap_irq_handler(
    profile: HardwareProfile, *, mhires: bool, pump: bool, flicker: bool = False
) -> bytes:
    """The REU bank-swap dispatcher a hires or mhires scene installs over
    `profile`'s link, with the REU audio pump's routing when `pump` and the
    per-field page turn when `flicker`."""
    return _dispatcher(
        mhires=mhires,
        pump=pump,
        chunk_bytes=bank_swap_chunk_size(profile),
        verify=profile.reu_register_writes_unreliable,
        flicker=flicker,
    )


class SwapFlavor(NamedTuple):
    mhires: bool
    flicker: bool


@cache
def bank_swap_flavors() -> dict[bytes, SwapFlavor]:
    """Every REU bank-swap dispatcher any link installs, for the software
    mirror to recognize the one it sees written."""
    links = (
        (BANK_SWAP_CHUNK_SIZE, False),
        (BANK_SWAP_CHUNK_SIZE_SHORT, False),
        (BANK_SWAP_CHUNK_SIZE_SHORT, True),
    )
    found = {}
    for (chunk_bytes, verify), pump in itertools.product(links, (False, True)):
        dmcm = _dmcm_dispatcher(pump=pump, chunk_bytes=chunk_bytes, verify=verify)
        found[dmcm] = SwapFlavor(mhires=True, flicker=False)
        for mhires, flicker in itertools.product((False, True), repeat=2):
            code = _dispatcher(
                mhires=mhires, pump=pump, chunk_bytes=chunk_bytes, verify=verify, flicker=flicker
            )
            found[code] = SwapFlavor(mhires, flicker)
    return found


# Host-DMA double-buffer swap IRQ handler (bitmap scenes not staged in an REU).
#
# The minimal sibling of the REU bank-swap handlers above. On a backend whose bus
# DMA is too slow to rewrite a full bitmap frame in the VISIBLE bank without
# tearing (TeensyROM serial/TCP both ~106 KiB/s — the bus, not the link, is the
# wall), the host writes each frame's bitmap+screen straight into the OFF-screen
# VIC bank over the normal host-DMA write_region path, then arms this IRQ to flip
# $DD00 at vblank. The visible bank is never touched mid-display, so every shown
# frame is whole — tear-free at the same frame rate.
#
# Unlike the REU handlers, this does NO in-IRQ DMA — it just writes $D021 (bg0)
# and flips $DD00 from a tiny 3-byte tracker, then starts a cued palette copy
# (PALETTE_CUE_ADDR). So the swap lands cleanly inside
# vblank with no past-vblank overrun → no shimmer, and text overlays folded into
# the bitmap render crisply. NMI audio lives on
# the $FFFA vector, independent of this $0314 raster IRQ, so they coexist; the
# handler chains to kernal $EA31 so SCNKEY keeps $028D live for the key pollers.
#
# Compact tracker at $C700 (reuses FRAME_TRACKER_ADDR — never live alongside the
# REU tracker, since a scene has exactly one display mode):
#   $C700 : bg0 value to write to $D021
#   $C701 : pending bank value ($97 = bank 0, $95 = bank 2)
#   $C702 : ready flag (1 = frame staged) — host arms, handler clears
#
# A/X/Y survive: kernal $FF48 saved them before vectoring through $0314, and we
# only touch A (restored by $EA81's PLA). Offsets must be exact: every branch
# targets the JMP $EA31 chain at offset 42. The assert below catches length
# drift.
HOSTDMA_TRACKER_OFF_BG0 = 0  # $C700
HOSTDMA_TRACKER_OFF_BANK = 1  # $C701
HOSTDMA_TRACKER_OFF_READY = 2  # $C702
HOSTDMA_TRACKER_LEN = 3


_HOSTDMA_SWAP_FLIP = bytes(
    [
        0xAD,
        0x19,
        0xD0,  # 0  LDA $D019         ; VIC IRQ status
        0x29,
        0x01,  # 3  AND #$01          ; raster bit
        0xF0,
        0x23,  # 5  BEQ +35 → 42      ; not raster → chain
        0x8D,
        0x19,
        0xD0,  # 7  STA $D019         ; ack raster (A = $01)
        0xAD,
        0x02,
        0xC7,  # 10 LDA $C702         ; ready flag
        0xF0,
        0x1B,  # 13 BEQ +27 → 42      ; no new frame → chain
        0xAD,
        0x12,
        0xD0,  # 15 LDA $D012         ; where is the raster NOW?
        0x18,  # 18 CLC
        0x69,
        _RASTER_GATE_BIAS,  # 19 ADC #$05         ; 251..255 → 0..4, 0..43 → 5..48
        0xC9,
        _PAGE_FLIP_GATE_LIMIT,  # 21 CMP #$30
        0xB0,
        0x11,  # 23 BCS +17 → 42      ; past the window → leave staged, chain
        0xAD,
        0x00,
        0xC7,  # 25 LDA $C700         ; bg0
        0x8D,
        0x21,
        0xD0,  # 28 STA $D021         ; set bg0
        0xAD,
        0x01,
        0xC7,  # 31 LDA $C701         ; pending bank value
        0x8D,
        0x00,
        0xDD,  # 34 STA $DD00         ; swap bank (tear-free at vblank)
        0xA9,
        0x00,  # 37 LDA #$00
        0x8D,
        0x02,
        0xC7,  # 39 STA $C702         ; clear ready flag
        0x4C,
        0x31,
        0xEA,  # 42 JMP $EA31         ; chain to kernal
    ]
)
assert len(_HOSTDMA_SWAP_FLIP) == 45, (
    "_HOSTDMA_SWAP_FLIP length changed — the three branch offsets (+35, "
    "+27 and +17, all targeting the JMP $EA31 chain at offset 42) must be "
    "recomputed before changing. See the offsets in the byte-comment column."
)


# The Ultimate 64's FPGA debug register. The 6510 can write it and socket DMA
# command 0xFF76 reads it back, which makes it the one byte of C64 state the
# host can read over the DMA link while a stream runs: REST reads during a
# stream wedge the machine. Elsewhere $D7FF is a SID mirror, where a store
# could reach a SID add-on's configuration registers.
COMMIT_REPORT_ADDR = 0xD7FF
_STA_COMMIT_REPORT = bytes([0x8D, COMMIT_REPORT_ADDR & 0xFF, COMMIT_REPORT_ADDR >> 8])
_STA_DD00 = bytes([0x8D, CIA2.PORT_A & 0xFF, CIA2.PORT_A >> 8])


# The page flips' palette cue. The cue is cleared after the change starts,
# since the host takes a clear cue to mean it may use the Kawari's registers
# again.
_PAGE_FLIP_CUE = assemble(_cue_source(PALETTE_CUE_ADDR), 0)


def _after_flip(
    handler: bytes,
    inserted: bytes,
    *,
    flip_at: int,
    exit_branches: tuple[int, ...],
) -> bytes:
    """`handler` with `inserted` right after its `STA $DD00` at
    `flip_at`, and each exit branch whose operand sits at an `exit_branches`
    offset retargeted past it onto the kernal chain, which becomes
    _ACCEPT_ANSWER. A still holds the committed value where `inserted` begins."""
    chain = len(handler) - 3
    out = bytearray(handler)
    for operand in exit_branches:
        assert operand + 1 + out[operand] == chain, f"branch at {operand - 1} misses the chain"
        out[operand] += len(inserted)
    assert handler[flip_at : flip_at + 3] == _STA_DD00, f"no STA $DD00 at {flip_at}"
    assert handler[chain:] == _ACCEPT_ANSWER[-3:], "the handler does not end on the kernal chain"
    after_flip = flip_at + len(_STA_DD00)
    return bytes(out[:after_flip]) + inserted + bytes(out[after_flip:chain]) + _ACCEPT_ANSWER


_HOSTDMA_GATE_LIMIT_AT = 22


def _hostdma_swap(inserted: bytes, *, last_line: int = PAGE_FLIP_COMMIT_LAST_SAFE_LINE) -> bytes:
    flip = bytearray(_HOSTDMA_SWAP_FLIP)
    assert flip[_HOSTDMA_GATE_LIMIT_AT] == _PAGE_FLIP_GATE_LIMIT
    flip[_HOSTDMA_GATE_LIMIT_AT] = _RASTER_GATE_BIAS + last_line + 1
    return _after_flip(bytes(flip), inserted, flip_at=34, exit_branches=(6, 14, 24))


HOSTDMA_SWAP_IRQ_HANDLER = _hostdma_swap(_PAGE_FLIP_CUE)
# The flip of a Kawari's hires picture between two blocks of its own video
# memory. The count test holds an armed frame back until the Kawari has finished
# copying it in, so the host need not wait for the last copy before it arms.
# Only a TeensyROM+ drives this handler, so there is no Ultimate cue to take and
# no answer to accept.
KAWARI_HIRES_TRACKER_OFF_BLOCK = 0
KAWARI_HIRES_TRACKER_OFF_READY = 1
# Only where the co-processor unpacks the frames: the armed one's number.
KAWARI_HIRES_TRACKER_OFF_NUMBER = 2
KAWARI_HIRES_TRACKER_OFF_HOLD = 3
KAWARI_HIRES_TRACKER_LEN = 4
# A line before the page flips' own, for the registers a cued palette copy sets
# up after the flip.
KAWARI_HIRES_COMMIT_LAST_SAFE_LINE = PAGE_FLIP_COMMIT_LAST_SAFE_LINE - 1


def _point_port_a(address: int) -> str:
    """Port A at one byte of video memory. The caller puts back
    FLAGS_BOTH_PORTS_DMA."""
    return f"""
            LDA #$00
            STA ${VIDEO_MEM_FLAGS:04X}
            LDA #${address & 0xFF:02X}
            STA ${VIDEO_MEM_1_ADDR:04X}
            LDA #${address >> 8:02X}
            STA ${VIDEO_MEM_1_ADDR + 1:04X}"""


def _unless_unpacked(unpacked_at: int, number_at: int, otherwise: str) -> str:
    """Go to `otherwise` unless the co-processor's last finished frame, at
    `unpacked_at`, is the one whose number is at `number_at`."""
    return f"""{_point_port_a(unpacked_at)}
            LDX ${VIDEO_MEM_1_VAL:04X}
            LDA #${FLAGS_BOTH_PORTS_DMA:02X}
            STA ${VIDEO_MEM_FLAGS:04X}
            CPX ${number_at:04X}
            BNE {otherwise}"""


def kawari_hires_flip_irq(unpacked_at: int | None = None) -> bytes:
    """The handler, for frames the co-processor unpacks when `unpacked_at` is
    given: the video memory byte that holds the number of the last frame it
    finished. An armed frame then waits for its own number there. The hold
    byte keeps that read off port A while the host uses it for something
    other than a frame."""
    held = unpacked = ""
    if unpacked_at is not None:
        held = f"""
            LDA ${FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_HOLD:04X}
            BNE to_kernal"""
        unpacked = _unless_unpacked(
            unpacked_at, FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_NUMBER, "to_kernal"
        )
    return assemble(
        f"""
            LDA ${VIC.D019_IRQ_FLAGS:04X}
            AND #$01
            BEQ to_kernal
            STA ${VIC.D019_IRQ_FLAGS:04X}
            LDA ${FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY:04X}
            BEQ to_kernal{held}
            LDA ${DMA_COUNT:04X}
            ORA ${DMA_COUNT + 1:04X}
            BNE to_kernal{unpacked}
            LDA ${VIC.D012_RASTER:04X}
            CLC
            ADC #${_RASTER_GATE_BIAS:02X}
            CMP #${_RASTER_GATE_BIAS + KAWARI_HIRES_COMMIT_LAST_SAFE_LINE + 1:02X}
            BCS to_kernal
            LDA ${FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_BLOCK:04X}
            STA ${HIRES_BLOCK:04X}
            LDA ${PALETTE_CUE_ADDR:04X}
            BEQ flipped
            {COPY_HIRES_PALETTE_ASM}
            LDA #$00
            STA ${PALETTE_CUE_ADDR:04X}
        flipped:
            LDA #$00
            STA ${FRAME_TRACKER_ADDR + KAWARI_HIRES_TRACKER_OFF_READY:04X}
        to_kernal:
            JMP ${KERNAL.IRQ_HANDLER:04X}
    """,
        BANK_SWAP_IRQ_HANDLER_ADDR,
    )


KAWARI_HIRES_FLIP_IRQ_HANDLER = kawari_hires_flip_irq()


# A Kawari's hires picture driven through an Ultimate, whose reads of the C64
# are REST requests that wedge it during playback, so the host cannot wait on a
# copy. The host writes each frame's changed runs into a REU slot and arms its
# number, and the C64 applies them itself.
KAWARI_REU_SLOTS = 8
KAWARI_REU_SLOT_STRIDE = 0x8000
KAWARI_REU_SLOTS_BYTES = KAWARI_REU_SLOTS * KAWARI_REU_SLOT_STRIDE
KAWARI_REU_BASE = REU_VIDEO_BITMAP_BASE
# The handler builds a slot's address from its high two bytes, which holds
# in any REU too: every size is a power of two of at least 128 KiB.
assert KAWARI_REU_BASE & 0xFFFF == 0
assert KAWARI_REU_SLOT_STRIDE == 0x8000
assert 0x100 % KAWARI_REU_SLOTS == 0
_VIC_BANK_OF_STAGING = CIA2.PORT_A_BANK_1
# The host's bytes: the number of the last frame armed, whose slot is its low
# three bits, and the hold that keeps the C64 off the Kawari's registers. The
# C64 never writes them: a store clearing the number could land on a newer one
# the host had just armed, and a still would never be shown.
KAWARI_DELTA_OFF_ARMED = 0
KAWARI_DELTA_OFF_HOLD = 1


def kawari_reu_base(reu_bytes: int) -> int | None:
    """Where the slots start in a REU of `reu_bytes`: KAWARI_REU_BASE as
    that REU folds it, or None when the slots do not fit above it."""
    base = KAWARI_REU_BASE % reu_bytes
    return base if base + KAWARI_REU_SLOTS_BYTES <= reu_bytes else None


def kawari_reu_slot(base: int, number: int) -> int:
    """Where frame `number` is written in the REU, for slots from `base`."""
    return base + (number % KAWARI_REU_SLOTS) * KAWARI_REU_SLOT_STRIDE


# Once the host is more than this many frames ahead, the slot the C64 would
# take next may be overwritten while it is read.
KAWARI_DELTA_MAX_LAG = KAWARI_REU_SLOTS // 2
KAWARI_MAX_RUN_BYTES = 1000
KAWARI_STAGING_AREAS = (0x6000, 0x6400)
# Below HIRES_PALETTE_STAGING, which a shot's palette is staged at.
assert max(KAWARI_STAGING_AREAS) + KAWARI_MAX_RUN_BYTES <= 0x7F40
assert all(area >> 14 == 1 for area in KAWARI_STAGING_AREAS)
# Leaves the rest of the shortest field for the kernal and the audio NMIs.
KAWARI_IRQ_CYCLES = CYCLES_PER_FRAME_NTSC * 3 // 4
# Measured in py65 (tests/test_run_walker.py): each REU chunk's register
# writes, beyond the cycle per byte the transfer halts the CPU, and a run's
# fetch and copy setup.
_KAWARI_CHUNK_CYCLES = 49
_KAWARI_RUN_CYCLES = 250
# The Kawari copies about 11.5 KB a frame (docs/architecture/hardware-io.md).
# Counted against the longer PAL frame, it holds on either system.
KAWARI_COPY_CYCLES_PER_BYTE = CYCLES_PER_FRAME_PAL / 11_500


def _kawari_cycles_per_byte(chunk_bytes: int) -> float:
    """A walk fetches a run while the Kawari copies the one before, so a byte
    takes whichever of the two is slower."""
    return max(1 + _KAWARI_CHUNK_CYCLES / chunk_bytes, KAWARI_COPY_CYCLES_PER_BYTE)


def kawari_run_cost_bytes(chunk_bytes: int) -> int:
    """What a run costs the C64 beyond its bytes, as the bytes it could have
    walked in that time."""
    return math.ceil(_KAWARI_RUN_CYCLES / _kawari_cycles_per_byte(chunk_bytes))


def kawari_irq_budget_bytes(chunk_bytes: int) -> int:
    """The bytes a walk stages before it stops, so that it stops within
    KAWARI_IRQ_CYCLES though its last run is the longest."""
    walked = int(KAWARI_IRQ_CYCLES / _kawari_cycles_per_byte(chunk_bytes))
    return walked - KAWARI_MAX_RUN_BYTES - kawari_run_cost_bytes(chunk_bytes)


# The C64's: the number it took last, what it is doing with it, the block on
# screen, the block being filled and its high byte in video memory, the
# numbers of the frames the two blocks hold, and the payload's header.
KAWARI_DELTA_OFF_TAKEN = 2
KAWARI_DELTA_OFF_STATE = 3
KAWARI_DELTA_OFF_SHOWN = 4
_KAWARI_DELTA_OFF_TARGET = 5
_KAWARI_DELTA_OFF_TARGET_HI = 6
KAWARI_DELTA_OFF_HELD_SHOWN = 7
KAWARI_DELTA_OFF_HELD_HIDDEN = 8
KAWARI_DELTA_OFF_HEADER = 9
# The header's run count is the walker's count of runs left, and its end
# offset lies where the walker keeps its place once it begins.
_KAWARI_DELTA_OFF_WALKER = KAWARI_DELTA_OFF_HEADER + frame_delta.RUN_COUNT
assert frame_delta.HEADER_BYTES - frame_delta.RUN_COUNT <= RUN_WALKER_REU_BANK
KAWARI_DELTA_TRACKER_LEN = _KAWARI_DELTA_OFF_WALKER + RUN_WALKER_STATE_BYTES
assert FRAME_TRACKER_ADDR + KAWARI_DELTA_TRACKER_LEN <= BANK_SWAP_STATE_ADDR
KAWARI_DELTA_IDLE = 0
KAWARI_DELTA_APPLYING = 1
KAWARI_DELTA_APPLIED = 2
# Above the audio code, the tracker and the REU dispatchers' state, which a
# Kawari picture runs beside; only an ASID scene's player also uses it.
KAWARI_DELTA_WALKER_ADDR = 0xC800
KAWARI_DELTA_WALKER_END = 0xD000


def kawari_run_walker(*, chunk_bytes: int, verify: bool) -> RunWalker:
    return RunWalker(
        state=FRAME_TRACKER_ADDR + _KAWARI_DELTA_OFF_WALKER,
        areas=KAWARI_STAGING_AREAS,
        max_run_bytes=KAWARI_MAX_RUN_BYTES,
        chunk_bytes=chunk_bytes,
        budget_bytes=kawari_irq_budget_bytes(chunk_bytes),
        run_cost_bytes=kawari_run_cost_bytes(chunk_bytes),
        verify=verify,
    )


def _kawari_sink(walker: RunWalker, target_hi: int) -> RunSink:
    """Each run copied by the Kawari from its staging area into the block
    being filled. The copy runs while the walker fetches the next run, and
    the next copy waits for its count to read zero."""

    def wait(busy: str) -> str:
        return f"""
            LDX #$00
        kawari_spin:
            LDA ${DMA_COUNT:04X}
            ORA ${DMA_COUNT + 1:04X}
            BEQ kawari_idle
            DEX
            BNE kawari_spin
            JMP {busy}
        kawari_idle:
        """

    enter = f"""
            LDA #${_VIC_BANK_OF_STAGING:02X}
            STA ${CIA2.PORT_A:04X}
            LDA #${FLAGS_BOTH_PORTS_DMA:02X}
            STA ${VIDEO_MEM_FLAGS:04X}
    """
    take = f"""
            LDA ${walker.run_length:04X}
            STA ${DMA_COUNT:04X}
            LDA ${walker.run_length + 1:04X}
            STA ${DMA_COUNT + 1:04X}
            LDA ${walker.staged:04X}
            STA ${VIDEO_MEM_2_ADDR:04X}
            LDA ${walker.staged + 1:04X}
            AND #$3F
            STA ${VIDEO_MEM_2_ADDR + 1:04X}
            LDA ${walker.run_offset:04X}
            STA ${VIDEO_MEM_1_ADDR:04X}
            LDA ${walker.run_offset + 1:04X}
            CLC
            ADC ${target_hi:04X}
            STA ${VIDEO_MEM_1_ADDR + 1:04X}
            LDA #${DMA_COPY_DRAM:02X}
            STA ${VIDEO_MEM_1_VAL:04X}
    """
    return RunSink(enter=enter, wait=wait, take=take)


class KawariDeltaCode(NamedTuple):
    """The raster IRQ, for BANK_SWAP_IRQ_HANDLER_ADDR, and the run walker it
    jumps to, for KAWARI_DELTA_WALKER_ADDR."""

    handler: bytes
    walker: bytes


@cache
def kawari_delta_code(
    blocks: tuple[int, int],
    block_bytes: int,
    *,
    reu_base: int,
    chunk_bytes: int,
    verify: bool,
    unpacked_at: int | None = None,
) -> KawariDeltaCode:
    """The code that shows frames applied from payloads in the REU slots
    from `reu_base`, flipping between video memory `blocks` of `block_bytes`
    each. The REU is read in `chunk_bytes` pieces, each register write read
    back if `verify`.

    A payload is taken only if its last byte is the frame's number too. An
    Ultimate whose connection drops during a write stores all of it, the part
    that never came as whatever its buffer held, and a run read from that
    could be copied over any of the C64's RAM.

    With `unpacked_at`, the video memory byte that holds the number of the
    last frame the co-processor finished, a payload is one for it to unpack
    and says itself which block it is for: `blocks[1]` when its number is
    odd. The C64 passes over a frame meant for the block on screen, sets that
    byte to the number before each frame it takes, and flips once the byte
    reaches the frame's own."""
    walker = kawari_run_walker(chunk_bytes=chunk_bytes, verify=verify)
    walker_code, walk = _kawari_walker_code(walker)
    shift = (block_bytes >> 8).bit_length() - 1
    assert block_bytes == 0x100 << shift
    t = FRAME_TRACKER_ADDR
    taken, state = t + KAWARI_DELTA_OFF_TAKEN, t + KAWARI_DELTA_OFF_STATE
    shown, target = t + KAWARI_DELTA_OFF_SHOWN, t + _KAWARI_DELTA_OFF_TARGET
    target_hi = t + _KAWARI_DELTA_OFF_TARGET_HI
    held_shown = t + KAWARI_DELTA_OFF_HELD_SHOWN
    held_hidden = t + KAWARI_DELTA_OFF_HELD_HIDDEN
    head = t + KAWARI_DELTA_OFF_HEADER

    def held(register: int, label: str) -> str:
        return store_held(f"${register:04X}", label, verify=verify)

    unpacked = for_this_block = next_job = ""
    runs_from = "\n".join(["ASL A"] * shift)
    if unpacked_at is not None:
        unpacked = _unless_unpacked(unpacked_at, head + frame_delta.NUMBER, "to_kernal")
        for_this_block = f"""
            LDA ${taken:04X}
            EOR ${held_shown:04X}
            AND #$01
            BEQ skip"""
        # A packed payload's runs say where in video memory they go.
        runs_from = "LDA #$00"
        next_job = f"""{_point_port_a(unpacked_at)}
            LDX ${taken:04X}
            DEX
            STX ${VIDEO_MEM_1_VAL:04X}"""

    source = f"""
            LDA ${VIC.D019_IRQ_FLAGS:04X}
            AND #$01
            BEQ to_kernal
            STA ${VIC.D019_IRQ_FLAGS:04X}
            LDA ${t + KAWARI_DELTA_OFF_HOLD:04X}
            BNE to_kernal
            LDA ${DMA_COUNT:04X}
            ORA ${DMA_COUNT + 1:04X}
            BNE to_kernal
            LDA ${state:04X}
            BEQ take
            CMP #${KAWARI_DELTA_APPLYING:02X}
            BNE flip
            JMP ${walk:04X}
        flip:{unpacked}
            LDA ${VIC.D012_RASTER:04X}
            CLC
            ADC #${_RASTER_GATE_BIAS:02X}
            CMP #${_RASTER_GATE_BIAS + KAWARI_HIRES_COMMIT_LAST_SAFE_LINE + 1:02X}
            BCS to_kernal
            LDA ${target:04X}
            STA ${HIRES_BLOCK:04X}
            STA ${shown:04X}
            LDA ${held_shown:04X}
            STA ${held_hidden:04X}
            LDA ${head + frame_delta.NUMBER:04X}
            STA ${held_shown:04X}
            LDA #${KAWARI_DELTA_IDLE:02X}
            STA ${state:04X}
        take:
            LDA ${t + KAWARI_DELTA_OFF_ARMED:04X}
            SEC
            SBC ${taken:04X}
            BEQ to_kernal
            CMP #${KAWARI_DELTA_MAX_LAG + 1:02X}
            BCC in_order
            LDA ${t + KAWARI_DELTA_OFF_ARMED:04X}
            JMP took
        to_kernal:
            JMP ${KERNAL.IRQ_HANDLER:04X}
        in_order:
            LDX ${taken:04X}
            INX
            TXA
        took:
            STA ${taken:04X}
            TAX
            AND #${KAWARI_REU_SLOTS - 2:02X}
            LSR A
            CLC
            ADC #${reu_base >> 16:02X}
            STA ${walker.bank:04X}
            {held(REU.REU_ADDR_HI, "slot_hi")}
            TXA
            AND #$01
            BEQ even_slot
            LDA #$80
        even_slot:
            {held(REU.REU_ADDR_MI, "slot_mi")}
            LDA #$00
            {held(REU.REU_ADDR_LO, "slot_lo")}
            LDA #${head & 0xFF:02X}
            {held(REU.C64_ADDR_LO, "head_lo")}
            LDA #${head >> 8:02X}
            {held(REU.C64_ADDR_HI, "head_hi")}
            LDA #${frame_delta.HEADER_BYTES:02X}
            {held(REU.LENGTH_LO, "head_len")}
            LDA #$00
            {held(REU.LENGTH_HI, "head_len_hi")}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
            LDA ${head + frame_delta.NUMBER:04X}
            CMP ${taken:04X}
            BNE skip{for_this_block}
            LDA ${head + frame_delta.END:04X}
            {held(REU.REU_ADDR_LO, "end_lo")}
            LDA ${REU.REU_ADDR_MI:04X}
            ORA ${head + frame_delta.END + 1:04X}
            {held(REU.REU_ADDR_MI, "end_mi")}
            LDA #${head + frame_delta.NUMBER & 0xFF:02X}
            {held(REU.C64_ADDR_LO, "end_to_lo")}
            LDA #${head + frame_delta.NUMBER >> 8:02X}
            {held(REU.C64_ADDR_HI, "end_to_hi")}
            LDA #${frame_delta.END_BYTES:02X}
            {held(REU.LENGTH_LO, "end_len")}
            LDA #$00
            {held(REU.LENGTH_HI, "end_len_hi")}
            LDA #${REU.CMD_FETCH_EXEC:02X}
            STA ${REU.COMMAND:04X}
            LDA ${head + frame_delta.NUMBER:04X}
            CMP ${taken:04X}
            BNE skip
            LDA #${frame_delta.HEADER_BYTES:02X}
            {held(REU.REU_ADDR_LO, "runs_lo")}
            LDA ${REU.REU_ADDR_MI:04X}
            AND #$80
            {held(REU.REU_ADDR_MI, "runs_mi")}
            LDA ${head + frame_delta.FLAGS:04X}
            AND #${frame_delta.KEYFRAME:02X}
            BNE based
            LDA ${head + frame_delta.BASE:04X}
            CMP ${held_hidden:04X}
            BEQ based
        skip:
            JMP ${KERNAL.IRQ_HANDLER:04X}
        based:
            LDA ${shown:04X}
            EOR #${blocks[0] ^ blocks[1]:02X}
            STA ${target:04X}
            {runs_from}
            STA ${target_hi:04X}
            LDA #${KAWARI_DELTA_APPLYING:02X}
            STA ${state:04X}{next_job}
            JMP ${KAWARI_DELTA_WALKER_ADDR:04X}
    """
    handler = assemble(source, BANK_SWAP_IRQ_HANDLER_ADDR)
    assert BANK_SWAP_IRQ_HANDLER_ADDR + len(handler) <= PALETTE_CUE_STATE_ADDR
    return KawariDeltaCode(handler, walker_code)


def _kawari_walker_code(walker: RunWalker) -> tuple[bytes, int]:
    """The walk, entered at its start for a frame's first run, and where a
    later IRQ resumes it."""
    sink = _kawari_sink(walker, FRAME_TRACKER_ADDR + _KAWARI_DELTA_OFF_TARGET_HI)
    source = f"""
            {walker.begin()}
            {walker.source("walk", sink, done="applied", out="to_kernal")}
        applied:
            LDA #${KAWARI_DELTA_APPLIED:02X}
            STA ${FRAME_TRACKER_ADDR + KAWARI_DELTA_OFF_STATE:04X}
        to_kernal:
            JMP ${KERNAL.IRQ_HANDLER:04X}
    """
    code = assemble(source, KAWARI_DELTA_WALKER_ADDR)
    assert KAWARI_DELTA_WALKER_ADDR + len(code) <= KAWARI_DELTA_WALKER_END
    return code, labels_of(source, KAWARI_DELTA_WALKER_ADDR)["walk"]


def kawari_delta_tracker(shown: int) -> bytes:
    """The tracker the sequencer starts from: nothing armed or held, idle,
    and block `shown` on screen."""
    tracker = bytearray(KAWARI_DELTA_TRACKER_LEN)
    tracker[KAWARI_DELTA_OFF_SHOWN] = shown
    return bytes(tracker)


# The report is the bank value the flip just committed, still in A, so it
# goes ahead of the cue, which clobbers A.
HOSTDMA_SWAP_REPORTING_IRQ_HANDLER = _hostdma_swap(_STA_COMMIT_REPORT + _PAGE_FLIP_CUE)

# dmcm's page flip: the host-DMA one, with $D022 and $D023 from two more bytes
# at the end of its tracker. They go out right after the flip, in the border.
DMCM_HOSTDMA_TRACKER_OFF_BG1 = HOSTDMA_TRACKER_LEN
DMCM_HOSTDMA_TRACKER_OFF_BG2 = HOSTDMA_TRACKER_LEN + 1
DMCM_HOSTDMA_TRACKER_LEN = HOSTDMA_TRACKER_LEN + 2
# The line before the page flips' own, for the two registers ahead of the cue.
DMCM_PAGE_FLIP_COMMIT_LAST_SAFE_LINE = PAGE_FLIP_COMMIT_LAST_SAFE_LINE - 1
_DMCM_SHARED_COLORS = assemble(
    f"""
            LDA ${FRAME_TRACKER_ADDR + DMCM_HOSTDMA_TRACKER_OFF_BG1:04X}
            STA ${VIC.D022_BG1:04X}
            LDA ${FRAME_TRACKER_ADDR + DMCM_HOSTDMA_TRACKER_OFF_BG2:04X}
            STA ${VIC.D023_BG2:04X}
    """,
    0,
)


def _dmcm_hostdma_swap(report: bytes) -> bytes:
    return _hostdma_swap(
        report + _DMCM_SHARED_COLORS + _PAGE_FLIP_CUE,
        last_line=DMCM_PAGE_FLIP_COMMIT_LAST_SAFE_LINE,
    )


DMCM_HOSTDMA_SWAP_IRQ_HANDLER = _dmcm_hostdma_swap(b"")
DMCM_HOSTDMA_SWAP_REPORTING_IRQ_HANDLER = _dmcm_hostdma_swap(_STA_COMMIT_REPORT)


# Also in c64.CIA2, kept here as Python ints rather than strings for the
# per-frame push.
DD00_BANK_0 = CIA2.PORT_A_BANK_0  # $97
DD00_BANK_2 = CIA2.PORT_A_BANK_2  # $95

# CIA #1 ICR control words for raster-IRQ bring-up / teardown (see CIA1).
_CIA1_ICR_DISABLE_TIMER_A = CIA1.ICR_DISABLE_ALL
_CIA1_ICR_ENABLE_TIMER_A = CIA1.ICR_ENABLE_TIMER_A


def wait_out_reu_copy() -> None:
    """Wait as long as a REU dispatcher's copy can run from $C500 once both IRQ
    sources are masked. Waiting is cheaper than a handshake, which would need a
    REST read of the C64 on every scene change."""
    time.sleep(_REU_SLOT_MAX_IN_USE_S)


def mask_irq_sources(api: C64Backend, *, drain_reu_copy: bool = False) -> None:
    """Mask CIA #1 and the VIC IRQ sources (raster + sprite collisions +
    light pen), so no IRQ enters whatever $0314 names while it is overwritten.

    `drain_reu_copy` then waits out a copy a leaked REU dispatcher may have in
    flight: the masks keep new IRQs out of $C500, but one already inside a copy
    keeps writing a VIC bank for fields at a time. The double-buffer setups
    pass it on a backend with a REU, before their engage pokes, their clears
    of both banks and their bank 0 pin, so none of those is undone behind
    them."""
    api.write_memory(f"{CIA1.ICR:04X}", f"{_CIA1_ICR_DISABLE_TIMER_A:02X}")
    api.write_memory("D01A", "00")
    if drain_reu_copy:
        wait_out_reu_copy()


def install_bank_swap_irq(
    api: C64Backend,
    handler_bytes: bytes = BANK_SWAP_IRQ_HANDLER,
    tracker_len: int = FRAME_TRACKER_LEN,
    *,
    audio_pump_active: bool = False,
    tracker_init: bytes | None = None,
) -> None:
    """Bring up the bank-swap raster IRQ.

    `handler_bytes` and `tracker_len` default to the hires dispatcher and
    its 16-byte tracker. MultiHires passes its own (24-byte tracker), and the
    host-DMA page flips theirs. All of them live at the same addresses
    (BANK_SWAP_IRQ_HANDLER_ADDR, FRAME_TRACKER_ADDR) because a scene has one
    display mode at a time. The REU dispatchers' state is seeded too, to
    bank 0, which the callers pin $DD00 to first.

    `audio_pump_active`: True when the scene also opted into REU audio
    (`use_reu_pump = true`). In that case `handler_bytes` is expected to
    be a merged dispatcher (BANK_SWAP_CHUNKED_PLUS_AUDIO_IRQ_HANDLER
    or the mhires equivalent) whose non-raster branch JMPs to $C100 where the
    audio pump handler lives. We pre-upload a 3-byte JMP $EA31 stub at
    $C100 and a lone RTS at $C180 (the pump-body subroutine the merged
    dispatchers JSR) BEFORE hooking $0314, so the gap between this
    install completing (CIA #1 IRQ re-enabled at the end) and the audio
    streamer uploading the real pump is covered by a safe fall-through
    instead of a jump into uninitialized RAM or a previous scene's pump.
    Nothing else replaces those stubs: a scene whose audio never starts
    keeps them, and its CIA #1 ticks reach the kernal and pump nothing.

    Order matters: mask both raster and CIA #1 sources before anything is
    uploaded (`mask_irq_sources`), then hook $0314, program the raster
    compare line, ack any pending raster IRQ, and enable raster + re-enable
    CIA #1. A teardown whose $0314 restore never landed leaves the vector on
    $C500, so an IRQ taken while the upload below is half done would run a
    half-written handler. Same sequence as
    [overlays/big_text.py:_install_raster_irq]."""
    tracker = bytes(tracker_len) if tracker_init is None else tracker_init
    if len(tracker) != tracker_len:
        raise ValueError(f"tracker_init must be {tracker_len} bytes, got {len(tracker)}")
    mask_irq_sources(api)
    if audio_pump_active:
        # The stubs must be in place before CIA #1 is re-enabled at the end of
        # this function, and before $0314 names the merged dispatcher, whose
        # non-raster branch jumps to $C100.
        api.write_memory_file(f"{REU_PUMP_BODY_SUBROUTINE_ADDR:04X}", PUMP_BODY_STUB)
        api.write_memory_file(f"{AUDIO_HANDLER_INSTALL_ADDR:04X}", AUDIO_HANDLER_STUB)
    api.write_memory_file(f"{BANK_SWAP_IRQ_HANDLER_ADDR:04X}", handler_bytes)
    # Ready flag (last byte) = 0, so the first IRQ after install skips the DMA
    # path until the host stages a real frame. `tracker_init` is for a handler
    # that reads a field ahead of any flag: the Kawari sequencer's shown block.
    api.write_memory_file(f"{FRAME_TRACKER_ADDR:04X}", tracker)
    # A cue an earlier scene left would start a copy on this scene's first
    # commit, of whatever the Kawari's ports then name.
    api.write_memory_file(f"{PALETTE_CUE_STATE_ADDR:04X}", bytes(PALETTE_CUE_STATE_LEN))
    # The REU dispatchers flip from this byte, and setup has pinned $DD00 to
    # bank 0, so it has to say bank 0 before the first commit. The host-DMA
    # handlers flip from their tracker and never read it.
    api.write_memory_file(f"{BANK_SWAP_STATE_ADDR:04X}", BANK_SWAP_STATE_INIT)
    # write_regs packs both vector bytes into one DMA, so $0314/$0315 is never
    # half-updated on the wire.
    api.write_regs(
        f"{VECTORS.IRQ:04X}",
        BANK_SWAP_IRQ_HANDLER_ADDR & 0xFF,
        (BANK_SWAP_IRQ_HANDLER_ADDR >> 8) & 0xFF,
    )
    # RASTER_VBLANK_LINE = 251 is the first line below the picture, so the bank
    # swap lands after the final row's last bitmap fetch. $D011 bit 7 is the
    # raster MSB, left 0 (lines 0-255 only).
    api.write_memory("D012", f"{RASTER_VBLANK_LINE:02X}")
    # Ack any latent raster flag before enabling the raster IRQ source.
    api.write_memory("D019", "01")
    api.write_memory("D01A", "01")
    # Re-enable the CIA #1 jiffy IRQ — kernal keyboard scan etc.
    api.write_memory(f"{CIA1.ICR:04X}", f"{_CIA1_ICR_ENABLE_TIMER_A:02X}")


def uninstall_bank_swap_irq(api: C64Backend, *, drain_reu_copy: bool = True) -> None:
    """Tear down the bank-swap raster IRQ. Mirror of install_bank_swap_irq
    in reverse, plus restore $DD00 = bank 0 so the next scene's setup
    sees the kernal-default VIC bank.

    The unhook is `hw/irq_unhook.unhook_raster_irq`, whose docstring has the
    order and the retry rules; the VIC bank 0 write runs between its ack and
    its CIA #1 unmask, confirmed delivered.

    `drain_reu_copy` waits out a REU dispatcher's in-flight copy between the
    masks and the vector restore. A caller whose installed handler is the
    host-DMA swap, which copies nothing, passes False and skips
    the wait."""
    unhook_raster_irq(
        api,
        log,
        "bank-swap IRQ",
        drain=wait_out_reu_copy if drain_reu_copy else None,
        before_unmask=(
            # Restore VIC bank 0 (kernal default) so the next scene paints into
            # the addresses it expects.
            (
                "VIC bank 0",
                lambda: confirm(
                    api,
                    "VIC bank 0",
                    lambda: api.write_memory(f"{CIA2.PORT_A:04X}", f"{DD00_BANK_0:02X}"),
                ),
            ),
        ),
    )


def _rec_regs(c64_dest: int, reu_src: int, length: int) -> bytes:
    """One family's 7 staged REC bytes, $DF02-$DF08 order."""
    return bytes(
        [
            c64_dest & 0xFF,
            (c64_dest >> 8) & 0xFF,
            reu_src & 0xFF,
            (reu_src >> 8) & 0xFF,
            (reu_src >> 16) & 0xFF,
            length & 0xFF,
            (length >> 8) & 0xFF,
        ]
    )


def _stage_bitmap_and_screen(
    api: C64Backend, bitmap_bytes: bytes, screen_bytes: bytes, slot: int, screen_b: bytes
) -> tuple[int, bytes]:
    """REUWRITE bitmap + screen into staging slot ``slot`` (bus-clean — no C64
    halt), with a flicker pair's second page ``screen_b`` right behind the
    first, where the dispatcher's copy carries on to it. Returns the slot's
    REU offset and the two families' 14 tracker bytes, aimed at bank 0 (the
    IRQ re-aims them)."""
    offset = (slot % REU_VIDEO_SLOTS) * REU_VIDEO_SLOT_STRIDE
    api.reu_write(REU_VIDEO_BITMAP_BASE + offset, bitmap_bytes)
    api.reu_write(REU_VIDEO_BITMAP_SCREEN_BASE + offset, screen_bytes + screen_b)
    regs = _rec_regs(
        VIC_BANK_0.BITMAP, REU_VIDEO_BITMAP_BASE + offset, len(bitmap_bytes)
    ) + _rec_regs(
        VIC_BANK_0.SCREEN, REU_VIDEO_BITMAP_SCREEN_BASE + offset, REU_VIDEO_BITMAP_SCREEN_LEN
    )
    return offset, regs


def arming_span(tracker: bytes, *, cue: int) -> Span:
    """The write that arms a staged frame: its `tracker`, behind the palette
    cue byte `cue` (PALETTE_CUE_ADDR) when it is nonzero."""
    if cue:
        return PALETTE_CUE_ADDR, bytes([cue]) + tracker
    return FRAME_TRACKER_ADDR, tracker


def arm_frame(api: C64Backend, tracker: bytes, *, cue: int) -> None:
    address, data = arming_span(tracker, cue=cue)
    api.write_memory_file(f"{address:04X}", data)


def push_bitmap_via_reu(
    api: C64Backend,
    bitmap_bytes: bytes,
    screen_bytes: bytes,
    border: int,
    slot: int,
    *,
    screen_b: bytes = b"",
    cue: int = 0,
) -> None:
    """REUWRITE bitmap + screen into REU staging slot ``slot``, then DMAWRITE
    the 16-byte frame tracker to $C700-$C70F. The C64-side raster IRQ copies
    the frame into whichever VIC bank is hidden and flips $DD00 at a later
    vblank — all without any further host involvement.

    ``slot`` is the caller's rotation through REU_VIDEO_SLOTS (see the REU
    staging layout). The destinations are bank 0's; the IRQ re-aims them.
    ``border`` is the frame's $D020 value, which the IRQ writes as it flips.
    ``screen_b`` is a flicker pair's second screen page.
    ``cue`` is the palette cue byte that rides this frame (`arm_frame`).

    Per-frame host work: 2 REUWRITEs (bus-clean) + 1 DMAWRITE (16 bytes,
    halts C64 bus for ~16 cycles — negligible vs the ~9000 cycles the
    REU→main DMAs themselves consume)."""
    offset, regs = _stage_bitmap_and_screen(api, bitmap_bytes, screen_bytes, slot, screen_b)
    # Order matches the IRQ handler's layout exactly, and the ready flag is the
    # LAST byte, so the regs are consistent before ready flips.
    tracker = regs + bytes([border & 0x0F, 0x01])  # border, ready flag
    assert len(tracker) == FRAME_TRACKER_LEN
    arm_frame(api, tracker, cue=cue)


def push_mhires_via_reu(
    api: C64Backend,
    bitmap_bytes: bytes,
    screen_bytes: bytes,
    color_bytes: bytes,
    bg0: int,
    slot: int,
    *,
    bg1_bg2: int = 0,
    screen_b: bytes = b"",
    cue: int = 0,
) -> None:
    """MultiHires bank-swap push. Extends push_bitmap_via_reu with a third
    REUWRITE for the 1000-byte color RAM, plus a bg0 byte in the tracker
    that the IRQ writes to $D021 as it flips. dmcm sends its character set as
    the bitmap, and $D022 and $D023 in the nibbles of ``bg1_bg2``.

    Per-frame host work: 3 REUWRITEs (bus-clean) + 1 DMAWRITE (24 bytes,
    halts C64 bus ~24 cycles — negligible). The big halts (bitmap ~8000,
    screen ~1000, color ~1000 = ~10000 cycles total) happen on the C64
    side, triggered by the raster IRQ."""
    offset, regs = _stage_bitmap_and_screen(api, bitmap_bytes, screen_bytes, slot, screen_b)
    api.reu_write(REU_VIDEO_BITMAP_COLOR_BASE + offset, color_bytes)
    # Order matches the IRQ handler's layout exactly, and the ready flag is the
    # LAST byte, so the regs are consistent whenever the handler sees ready=1.
    tracker = (
        regs
        + _rec_regs(
            SCREEN.COLOR_RAM, REU_VIDEO_BITMAP_COLOR_BASE + offset, REU_VIDEO_BITMAP_COLOR_LEN
        )
        + bytes([bg0 & 0xFF, bg1_bg2, 0x01])  # the last is the ready flag
    )
    assert len(tracker) == MHIRES_FRAME_TRACKER_LEN
    arm_frame(api, tracker, cue=cue)


def push_screen_via_reu(api: C64Backend, screen_bytes: bytes, dest_addr: int) -> None:
    """REUWRITE the screen bytes to REU, then trigger a REU→main DMA into
    `dest_addr` (the screen RAM location for the current VIC bank — $0400
    for bank 0, $8400 for bank 2). Used by the REU-staged char-mode push.
    Each frame is a one-shot transfer (no auto-increment across triggers),
    so the REU source offset stays pinned at REU_VIDEO_SCREEN_BASE — the
    REUWRITE overwrites the staging area each frame."""
    # Stage the new screen into REU SRAM (clean — no C64 bus halt).
    api.reu_write(REU_VIDEO_SCREEN_BASE, screen_bytes)
    # write_regs packs contiguous register writes into one DMA command, so the
    # REU regs go in 3 commands instead of 7. Addr-control is auto-inc both,
    # which is the default 0.
    api.write_regs(f"{REU.C64_ADDR_LO:04X}", dest_addr & 0xFF, (dest_addr >> 8) & 0xFF)
    api.write_regs(
        f"{REU.REU_ADDR_LO:04X}",
        REU_VIDEO_SCREEN_BASE & 0xFF,
        (REU_VIDEO_SCREEN_BASE >> 8) & 0xFF,
        (REU_VIDEO_SCREEN_BASE >> 16) & 0xFF,
    )
    api.write_regs(
        f"{REU.LENGTH_LO:04X}", REU_VIDEO_SCREEN_LEN & 0xFF, (REU_VIDEO_SCREEN_LEN >> 8) & 0xFF
    )
    # The CPU halts for ~1000 cycles (1 byte/cycle) while the REU→main DMA
    # copies the staged frame into screen RAM. The only bus-halt event in the
    # REU-staged char push.
    api.write_memory(f"{REU.COMMAND:04X}", f"{REU.CMD_FETCH_EXEC:02X}")


def reu_pump_skips_irq_hook(display_mode: object) -> bool:
    """Whether the REU audio pump starting under `display_mode` must leave
    $0314 alone: True when the mode installs a merged
    bank-swap dispatcher that calls the $C100 pump itself.

    Every pump start asks it: VideoScene.setup (start_for_reu_stream), and
    WebcamScene.setup, BlankScene.setup and MicAudioSource.setup (start_mic).

    Raises ValueError for a mode that drives the REC from the host
    (`drives_rec_from_host`), which the pump cannot share it with (see
    REU_VIDEO_SCREEN_BASE). scene_factory.resolve_use_reu_staged keeps such a
    mode from being built while [audio].use_reu_pump is on, so this is only
    reached by a mode built some other way."""
    if getattr(display_mode, "drives_rec_from_host", False):
        raise ValueError(
            f"{type(display_mode).__name__} pushes its screen through the REU "
            "from the host, which the REU audio pump cannot share; build it "
            "with use_reu_staged=False while [audio].use_reu_pump is on"
        )
    return bool(
        getattr(display_mode, "audio_reu_pump_active", False)
        and getattr(display_mode, "use_reu_staged", False)
    )
