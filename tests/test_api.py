"""Tests for Ultimate64API — specifically the rolling DMA latency window
and its formatters. Other parts of the API (write_region delta caching,
listener notifications) are exercised by the higher-level scene/mode
tests, not duplicated here. Wire-level protocol coverage lives in
test_socket_dma.py."""

from __future__ import annotations

import os
import random
import socket
import struct
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import requests
from _fakes import TOO_DEEP_JSON, FakeTime, SleepDrivenClock, make_psid, quiet_logging
from py65.devices.mpu6502 import MPU
from test_socket_dma import (
    _IDENT_REPLY,
    FakeSocket,
    _client_with,
    _live_thread_that,
    _on_another_thread,
)

from c64cast.hw import api
from c64cast.hw.api import (
    _DEFAULT_PLAYER_LAYOUT,
    _REINIT_PATCH_BANK,
    _REINIT_PATCH_INIT_HI,
    _REINIT_PATCH_INIT_LO,
    _REINIT_PATCH_IRQ_HI,
    _REINIT_PATCH_IRQ_LO,
    _REINIT_PATCH_SONG,
    _RELOCATED_STUB_OFFSET,
    _SID_PATCH_CTR_DEC_HI,
    _SID_PATCH_CTR_DEC_LO,
    _SID_PATCH_CTR_INIT_HI,
    _SID_PATCH_CTR_INIT_LO,
    _SID_PATCH_CTR_RELOAD_HI,
    _SID_PATCH_CTR_RELOAD_LO,
    _SID_PATCH_DIVIDER,
    _SID_PATCH_INIT_HI,
    _SID_PATCH_INIT_LO,
    _SID_PATCH_INITBANK,
    _SID_PATCH_IRQ_HI,
    _SID_PATCH_IRQ_LO,
    _SID_PATCH_PLAY_HI,
    _SID_PATCH_PLAY_LO,
    _SID_PATCH_PLAYBANK,
    _SID_PATCH_SONG,
    _SID_PATCH_SPIN_HI,
    _SID_PATCH_SPIN_LO,
    BASIC_CLEAR_LOOP_PRG,
    CHAR_ROM_DUMP_STUB_ADDR,
    REINIT_STUB_ADDR,
    REINIT_STUB_TEMPLATE,
    SID_PLAYER_COUNTER_OFFSET,
    SID_PLAYER_DIVIDER_OFFSET,
    SID_PLAYER_IRQ_HANDLER_OFFSET,
    SID_PLAYER_MC_ADDR,
    SID_PLAYER_MC_TEMPLATE,
    SID_PLAYER_SPIN_OFFSET,
    ParsedPsid,
    Ultimate64API,
    _bank_for_addr_hi,
    _build_basic_sys_stub,
    _choose_player_layout,
    _find_free_layout,
    _init_bank_for,
    _layout_fits,
    _play_bank_for,
    _PlayerLayout,
    build_char_rom_dump_stub,
    parse_psid_for_player,
)
from c64cast.hw.backend import (
    SYSTEM_MODE_CATEGORY,
    ULTIMATE_64_LINK_COST,
    ULTIMATE_II_PLUS_LINK_COST,
    BackendCapabilityError,
    LinkCost,
)
from c64cast.hw.c64 import (
    CPU,
    DEFAULT_DAC_SAMPLE_RATE,
    U64_API,
    VECTORS,
    VIC,
    cia1_latch_for_rate,
    frame_rate,
    kernal_cia1_latch,
)
from c64cast.hw.socket_dma import CMD_DMAWRITE, CMD_IDENTIFY, SocketDMAClient, SocketDMAError


class DmaLatencyTest(unittest.TestCase):
    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")

    def tearDown(self):
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def test_empty_summary(self):
        avg, p50, p95, mx, n = self.api.socket_dma.latency_summary()
        self.assertEqual((avg, p50, p95, mx, n), (0.0, 0.0, 0.0, 0.0, 0))
        self.assertIsNone(self.api.format_write_latency())

    def test_format_string(self):
        for _ in range(3):
            self.api.socket_dma._latencies.append(0.010)  # 10 ms
        line = self.api.format_write_latency()
        self.assertIsNotNone(line)
        assert line is not None  # narrow for type-checker
        for token in (
            "u64 dma latency",
            "n=3",
            "avg=10.0",
            "p50=10.0",
            "p95=10.0",
            "max=10.0",
            "ms",
        ):
            self.assertIn(token, line)

    def test_summary_percentiles(self):
        for i in range(1, 101):
            self.api.socket_dma._latencies.append(i / 1000.0)
        avg, p50, p95, mx, n = self.api.socket_dma.latency_summary()
        self.assertEqual(n, 100)
        self.assertAlmostEqual(avg, sum(range(1, 101)) / 100 / 1000.0)
        # nearest-rank: ceil(0.50 * 100) - 1 = 49 → sorted[49] = 50 ms.
        self.assertAlmostEqual(p50, 0.050)
        # ceil(0.95 * 100) - 1 = 94 → sorted[94] = 95 ms.
        self.assertAlmostEqual(p95, 0.095)
        self.assertAlmostEqual(mx, 0.100)


class DacSampleRateTest(unittest.TestCase):
    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")

    def tearDown(self):
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def test_every_scene_defaults_to_the_shipped_rate(self):
        for bitmap, multicolor in ((True, True), (True, False), (False, False)):
            pacing = self.api.dac_pacing(bitmap=bitmap, multicolor=multicolor)
            self.assertEqual(pacing.sample_rate, DEFAULT_DAC_SAMPLE_RATE)

    def test_only_a_bitmap_scene_is_paced_below_real_time(self):
        for bitmap, multicolor, tempo in (
            (True, True, 0.88),
            (True, False, 0.89),
            (False, False, 1.0),
        ):
            pacing = self.api.dac_pacing(bitmap=bitmap, multicolor=multicolor)
            self.assertEqual(pacing.bitmap_tempo, tempo, (bitmap, multicolor))
            self.assertFalse(pacing.lowers_pitch, (bitmap, multicolor))

    def test_a_staged_bitmap_scene_starts_at_the_drain_measured_for_it(self):
        self.api.profile = replace(self.api.profile, supports_system_mode=True, system="NTSC")
        for multicolor, tempo in ((True, 0.952), (False, 0.962)):
            pacing = self.api.dac_pacing(bitmap=True, multicolor=multicolor, staged=True)
            self.assertEqual(pacing.bitmap_tempo, tempo, multicolor)
            self.assertTrue(pacing.lowers_pitch, multicolor)

    def test_a_staged_scene_on_an_unmeasured_machine_paces_as_unstaged(self):
        self.api.profile = replace(self.api.profile, supports_system_mode=False)
        self.assertEqual(
            self.api.dac_pacing(bitmap=True, multicolor=True, staged=True),
            self.api.dac_pacing(bitmap=True, multicolor=True),
        )


class DmaWriteErrorHandlingTest(unittest.TestCase):
    """_emit must absorb transient transport failures — both raw
    OSError from sendall AND SocketDMAError from a failed reconnect
    handshake (IDENTIFY/auth timeout) — so a brief U64 hiccup doesn't
    crash the active scene and abort the playlist."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")

    def tearDown(self):
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def test_oserror_is_absorbed_and_counted(self):
        with patch.object(self.api.socket_dma, "dmawrite", side_effect=TimeoutError("timed out")):
            self.api._emit(0xD020, b"\x0e")
        self.assertEqual(self.api.stats["errors"], 1)
        self.assertEqual(self.api.stats["writes"], 0)

    def test_socketdmaerror_from_reconnect_is_absorbed(self):
        # Regression: the reconnect's IDENTIFY also times out and re-raises as
        # SocketDMAError; propagating it would tear down the scene and advance.
        with patch.object(
            self.api.socket_dma, "dmawrite", side_effect=SocketDMAError("no reply to IDENTIFY")
        ):
            self.api._emit(0xD020, b"\x0e")
        self.assertEqual(self.api.stats["errors"], 1)
        self.assertEqual(self.api.stats["writes"], 0)

    def test_consecutive_errors_reset_on_success(self):
        # The counter feeds the escalating warning ladder — a stale count means
        # stale "200 consecutive" alerts.
        with patch.object(self.api.socket_dma, "dmawrite", side_effect=SocketDMAError("boom")):
            self.api._emit(0xD020, b"\x0e")
            self.api._emit(0xD020, b"\x0e")
        self.assertEqual(self.api._consecutive_errors, 2)
        with patch.object(self.api.socket_dma, "dmawrite"):
            self.api._emit(0xD020, b"\x0e")
        self.assertEqual(self.api._consecutive_errors, 0)


class RunSidPlayerTest(unittest.TestCase):
    """Validation, header parsing, and MC-byte patching for run_sid_player.

    The C64-side player swaps the firmware's /v1/runners:sidplay UI for
    a tiny BASIC stub that SYSes a hand-rolled 6502 player at $C300.
    These tests cover the host-side parts of that — the contract is:
      * RSIDs are refused; PSIDs accepted.
      * load_addr inside the BASIC-stub window ($0801-$081F) is refused.
      * play_addr == 0 (INIT installs own IRQ) is refused.
      * The 5 patch bytes inside the MC template are written in the
        right slots: song-1, init lo/hi, play lo/hi.
    """

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        # $D011 blank_display() writes are recorded apart from the SID-upload writes
        # this class tests, or they would shift every index-based assertion below.
        self.dma_writes: list[tuple[int, bytes]] = []
        self.blank_writes: list[tuple[int, bytes]] = []

        def _fake_emit(addr, payload):
            if addr == VIC.D011_CONTROL_1:
                self.blank_writes.append((addr, bytes(payload)))
            else:
                self.dma_writes.append((addr, bytes(payload)))

        self.api._emit = _fake_emit  # type: ignore[method-assign]
        patch.object(self.api, "flush").start()
        patch.object(self.api, "_flush_failure", return_value=None).start()
        self.kicks: list[bytes] = []
        patch.object(
            self.api.socket_dma,
            "dmarun",
            side_effect=lambda prg, *, timeout: self.kicks.append(bytes(prg)),
        ).start()
        patch.object(self.api, "_tune_play_divider", return_value=1).start()

    def tearDown(self):
        patch.stopall()
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    @staticmethod
    def _make_sid(
        *,
        magic=b"PSID",
        load=0x1000,
        init=0x1003,
        play=0x1006,
        num_songs=4,
        start_song=1,
        payload_len=64,
    ):
        return make_psid(
            magic=magic,
            load=load,
            init=init,
            play=play,
            num_songs=num_songs,
            start_song=start_song,
            payload=bytes(payload_len),
        )

    def test_rejects_rsid(self):
        with self.assertRaisesRegex(ValueError, "RSID"):
            self.api.run_sid_player(self._make_sid(magic=b"RSID"))

    def test_rejects_bad_magic(self):
        with self.assertRaisesRegex(ValueError, "not a SID file"):
            self.api.run_sid_player(b"NOPE" + bytes(120))

    def test_rejects_load_addr_overlapping_basic_stub(self):
        # $0801 is inside the BASIC stub window — would be clobbered.
        with self.assertRaisesRegex(ValueError, "BASIC SYS stub"):
            self.api.run_sid_player(self._make_sid(load=0x0801))
        with self.assertRaisesRegex(ValueError, "BASIC SYS stub"):
            self.api.run_sid_player(self._make_sid(load=0x081F))

    def test_accepts_load_addr_just_past_stub(self):
        self.api.run_sid_player(self._make_sid(load=0x0820))
        # 3 DMA writes (payload + main MC + re-INIT stub) + 1 kick.
        self.assertEqual(len(self.dma_writes), 3)
        self.assertEqual(len(self.kicks), 1)

    def test_mc_restores_master_volume_after_init(self):
        # $D418=$0F right after JSR init returns, so the SID is audible whether or
        # not an earlier audio.stop() zeroed it or INIT itself touched it.
        self.api.run_sid_player(self._make_sid(load=0x0820))
        _, mc = self.dma_writes[1]
        # After JSR init the player restores the resting bank (LDA #$37 /
        # STA $01 at 14-17) THEN the master volume. Offsets 18-22: LDA #$0F
        # (A9 0F) ; STA $D418 (8D 18 D4).
        self.assertEqual(
            mc[18:23], b"\xa9\x0f\x8d\x18\xd4", "MC must restore $D418=$0F after the bank restore"
        )

    def test_rejects_play_addr_zero(self):
        with self.assertRaisesRegex(ValueError, "play_addr=0"):
            self.api.run_sid_player(self._make_sid(play=0))

    def test_rejects_out_of_range_song(self):
        with self.assertRaisesRegex(ValueError, "out of range"):
            self.api.run_sid_player(self._make_sid(num_songs=3), song=99)

    def test_rejects_tune_under_kernal_rom(self):
        # Code/data under KERNAL ROM ($E000-$FFFF) can't be exposed —
        # the player keeps KERNAL mapped for its $EA31 IRQ chain.
        with self.assertRaisesRegex(ValueError, "KERNAL ROM"):
            self.api.run_sid_player(self._make_sid(load=0xE000, init=0xE000, play=0xE003))

    def _u2plus(self):
        """Re-profile the API as a U2+ (emulated stereo SIDs, no U64 multi-SID
        surface) without rebuilding the whole fixture."""
        from dataclasses import replace

        self.api.profile = replace(self.api.profile, supports_emusid_mixer=True)

    def test_payload_in_the_snoop_window_warns_but_still_plays(self):
        # The U2+ takes SID writes off the cartridge port and cannot tell them from
        # writes to the RAM underneath, so a tune living there is heard as register
        # writes on the Ultimate's audio output. The C64's own output is unaffected.
        self._u2plus()
        with self.assertLogs("c64cast.hw.api", level="WARNING") as cm:
            self.api.run_sid_player(self._make_sid(load=0xD400, init=0xD400, play=0xD403))
        self.assertIn("emulated SIDs snoop", cm.records[0].getMessage())
        self.assertTrue(self.dma_writes)  # played, not refused

    def test_payload_clear_of_the_window_is_silent(self):
        self._u2plus()
        with self.assertNoLogs("c64cast.hw.api", level="WARNING"):
            self.api.run_sid_player(self._make_sid(load=0x2000, init=0x2003, play=0x2006))

    def test_no_warning_on_a_backend_without_emulated_sids(self):
        # A U64 (or TeensyROM) has no snooping emulation, so the same tune is fine.
        with self.assertNoLogs("c64cast.hw.api", level="WARNING"):
            self.api.run_sid_player(self._make_sid(load=0xD400, init=0xD400, play=0xD403))

    def test_bank_for_addr_hi_rule(self):
        # getBank rule mirrored from the U64 firmware (sidcommon.asm).
        self.assertEqual(_bank_for_addr_hi(0x10), CPU.PORT_DEFAULT)  # low RAM
        self.assertEqual(_bank_for_addr_hi(0x9F), CPU.PORT_DEFAULT)  # just below BASIC
        self.assertEqual(_bank_for_addr_hi(0xA0), CPU.PORT_BASIC_OUT)  # BASIC ROM
        self.assertEqual(_bank_for_addr_hi(0xBF), CPU.PORT_BASIC_OUT)
        self.assertEqual(_bank_for_addr_hi(0xC0), CPU.PORT_BASIC_OUT)  # $Cxxx -> $36
        self.assertEqual(_bank_for_addr_hi(0xD4), CPU.PORT_IO_OUT)  # I/O space
        self.assertEqual(_bank_for_addr_hi(0xE0), CPU.PORT_KERNAL_OUT)  # KERNAL ROM

    def test_init_play_bank_default_for_normal_tune(self):
        parsed = parse_psid_for_player(self._make_sid(load=0x1000, init=0x1003, play=0x1006))
        self.assertEqual(_init_bank_for(parsed), CPU.PORT_DEFAULT)
        self.assertEqual(_play_bank_for(parsed), CPU.PORT_DEFAULT)

    def test_init_bank_keys_on_load_end_not_load_start(self):
        parsed = parse_psid_for_player(
            self._make_sid(load=0x9F00, init=0xC000, play=0xC003, payload_len=0x2000)
        )  # ends ~$BF00
        self.assertEqual(_init_bank_for(parsed), CPU.PORT_BASIC_OUT)
        self.assertEqual(_play_bank_for(parsed), CPU.PORT_BASIC_OUT)  # play $C0

    def test_under_basic_rom_tune_patches_both_bank_bytes(self):
        # Hyperion-2-like: init/play under BASIC ROM.
        self.api.run_sid_player(self._make_sid(load=0xAE2A, init=0xAE2A, play=0xAE32))
        _, mc = self.dma_writes[1]
        _, stub = self.dma_writes[2]
        self.assertEqual(mc[_SID_PATCH_INITBANK], CPU.PORT_BASIC_OUT)
        self.assertEqual(mc[_SID_PATCH_PLAYBANK], CPU.PORT_BASIC_OUT)
        self.assertEqual(stub[_REINIT_PATCH_BANK], CPU.PORT_BASIC_OUT)
        # Each bank byte is consumed by an STA $01 immediately after it.
        self.assertEqual(mc[_SID_PATCH_INITBANK + 1 : _SID_PATCH_INITBANK + 3], bytes([0x85, 0x01]))
        self.assertEqual(mc[_SID_PATCH_PLAYBANK + 1 : _SID_PATCH_PLAYBANK + 3], bytes([0x85, 0x01]))

    def test_player_rests_at_default_bank_between_calls(self):
        # $37 is restored right after JSR init and after JSR play, even for an
        # under-ROM tune — this is what keeps tunes like Election from crashing.
        self.api.run_sid_player(self._make_sid(load=0xAE2A, init=0xAE2A, play=0xAE32))
        _, mc = self.dma_writes[1]
        # After JSR init (operand at _SID_PATCH_INIT_LO/_HI), bytes are
        # LDA #$37 / STA $01.
        after_init = _SID_PATCH_INIT_HI + 1
        self.assertEqual(mc[after_init : after_init + 4], bytes([0xA9, 0x37, 0x85, 0x01]))
        # After JSR play (operand at _SID_PATCH_PLAY_LO/_HI), same restore.
        after_play = _SID_PATCH_PLAY_HI + 1
        self.assertEqual(mc[after_play : after_play + 4], bytes([0xA9, 0x37, 0x85, 0x01]))

    def test_mc_template_byte_offsets_round_trip(self):
        # The address-bearing bytes are 0x00 placeholders in the template, filled
        # per-tune by _build_player_mc; check the opcodes that precede them.
        t = SID_PLAYER_MC_TEMPLATE
        # Leads with SEI then LDA #<initBank> / STA $01 (the CPU-port set).
        self.assertEqual(t[0], 0x78)  # SEI
        self.assertEqual(t[_SID_PATCH_INITBANK - 1], 0xA9)  # LDA #<initBank>
        self.assertEqual(t[_SID_PATCH_INITBANK], 0x37)  # default $37 seed
        self.assertEqual(
            t[_SID_PATCH_INITBANK + 1 : _SID_PATCH_INITBANK + 3], bytes([0x85, 0x01])
        )  # STA $01
        # IRQ handler leads with LDA #<playBank> / STA $01.
        self.assertEqual(t[_SID_PATCH_PLAYBANK - 1], 0xA9)  # LDA #<playBank>
        self.assertEqual(t[_SID_PATCH_PLAYBANK], 0x37)  # default seed
        self.assertEqual(
            t[_SID_PATCH_PLAYBANK + 1 : _SID_PATCH_PLAYBANK + 3], bytes([0x85, 0x01])
        )  # STA $01
        self.assertEqual(t[_SID_PATCH_SONG - 1], 0xA9)  # LDA #imm
        self.assertEqual(t[_SID_PATCH_INIT_LO - 1], 0x20)  # JSR
        self.assertEqual(t[_SID_PATCH_PLAY_LO - 1], 0x20)  # JSR (in IRQ)
        self.assertEqual(t[_SID_PATCH_IRQ_LO - 1], 0xA9)  # LDA #<irq
        self.assertEqual(t[_SID_PATCH_IRQ_HI - 1], 0xA9)  # LDA #>irq
        self.assertEqual(t[_SID_PATCH_SPIN_LO - 1], 0x4C)  # JMP <spin>
        # Tick-divider patch points: DEC counter / LDA #N / STA counter
        self.assertEqual(t[_SID_PATCH_CTR_INIT_LO - 1], 0x8D)  # STA abs
        self.assertEqual(t[_SID_PATCH_CTR_DEC_LO - 1], 0xCE)  # DEC abs
        self.assertEqual(t[_SID_PATCH_CTR_RELOAD_LO - 1], 0x8D)  # STA abs
        self.assertEqual(t[_SID_PATCH_DIVIDER - 1], 0xA9)  # LDA #N
        # Divider seed = 1 (chain-every-tick until host measures rate).
        self.assertEqual(t[_SID_PATCH_DIVIDER], 0x01)
        # _SID_PATCH_IRQ_* points at LDA #imm operands, so the byte AT the offset is
        # the immediate value (= player_base + IRQ_HANDLER_OFFSET) once patched.
        self.assertEqual(SID_PLAYER_IRQ_HANDLER_OFFSET, 42)
        self.assertEqual(SID_PLAYER_SPIN_OFFSET, 39)
        self.assertEqual(SID_PLAYER_COUNTER_OFFSET, 72)
        self.assertEqual(SID_PLAYER_DIVIDER_OFFSET, 59)
        self.assertEqual(t[SID_PLAYER_COUNTER_OFFSET], 0x01)
        # Drift here usually means an offset constant is stale.
        self.assertEqual(len(t), SID_PLAYER_COUNTER_OFFSET + 1)
        # Lean exit at offset 66: LDA $DC0D / JMP $EA81. Without the
        # $DC0D read the CIA #1 IRQ flag never clears and the IRQ
        # re-fires immediately; without $EA81 the CPU never returns.
        self.assertEqual(t[66:72], bytes([0xAD, 0x0D, 0xDC, 0x4C, 0x81, 0xEA]))
        # Chain path tail (offset 63-65) must chain to kernal $EA31.
        self.assertEqual(t[63:66], bytes([0x4C, 0x31, 0xEA]))

    def test_patched_mc_carries_song_init_and_play(self):
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=1),
            song=5,
        )
        # The MC write is the second DMA call (payload first, MC second).
        addr, mc = self.dma_writes[1]
        self.assertEqual(addr, SID_PLAYER_MC_ADDR)
        self.assertEqual(mc[_SID_PATCH_SONG], 5 - 1)
        self.assertEqual(mc[_SID_PATCH_INIT_LO], 0x03)
        self.assertEqual(mc[_SID_PATCH_INIT_HI], 0x20)
        self.assertEqual(mc[_SID_PATCH_PLAY_LO], 0x06)
        self.assertEqual(mc[_SID_PATCH_PLAY_HI], 0x20)
        # Internal address slots resolve from the default layout's
        # player_base ($C300): irq = base + 42 = $C32A, spin = base + 39 = $C327.
        expected_irq = SID_PLAYER_MC_ADDR + SID_PLAYER_IRQ_HANDLER_OFFSET
        expected_spin = SID_PLAYER_MC_ADDR + SID_PLAYER_SPIN_OFFSET
        expected_counter = SID_PLAYER_MC_ADDR + SID_PLAYER_COUNTER_OFFSET
        self.assertEqual(mc[_SID_PATCH_IRQ_LO], expected_irq & 0xFF)
        self.assertEqual(mc[_SID_PATCH_IRQ_HI], (expected_irq >> 8) & 0xFF)
        self.assertEqual(mc[_SID_PATCH_SPIN_LO], expected_spin & 0xFF)
        self.assertEqual(mc[_SID_PATCH_SPIN_HI], (expected_spin >> 8) & 0xFF)
        # All three counter-address operands must point at the same byte; a desync
        # crashes the IRQ handler, since DEC/STA would touch unrelated memory.
        for lo, hi in [
            (_SID_PATCH_CTR_INIT_LO, _SID_PATCH_CTR_INIT_HI),
            (_SID_PATCH_CTR_DEC_LO, _SID_PATCH_CTR_DEC_HI),
            (_SID_PATCH_CTR_RELOAD_LO, _SID_PATCH_CTR_RELOAD_HI),
        ]:
            self.assertEqual(mc[lo], expected_counter & 0xFF)
            self.assertEqual(mc[hi], (expected_counter >> 8) & 0xFF)

    def test_song_zero_picks_header_start_song(self):
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=3),
            song=0,
        )
        _, mc = self.dma_writes[1]
        self.assertEqual(mc[_SID_PATCH_SONG], 3 - 1)

    def test_basic_stub_posted_targets_player_base(self):
        self.api.run_sid_player(self._make_sid(load=0x2000, init=0x2003, play=0x2006))
        self.assertEqual(len(self.kicks), 1)
        prg = self.kicks[0]
        # Find the SYS token (0x9E) and read the decimal digits after it.
        sys_idx = prg.index(b"\x9e")
        # Skip 0x9E + 0x20 (space), then ASCII digits, terminator 0x00.
        digits_end = prg.index(b"\x00", sys_idx)
        digits = prg[sys_idx + 2 : digits_end].decode("ascii")
        self.assertEqual(
            int(digits),
            SID_PLAYER_MC_ADDR,
            f"BASIC stub SYSes to {digits} but player MC was uploaded at {SID_PLAYER_MC_ADDR:#06x}",
        )

    def test_build_basic_sys_stub_round_trip(self):
        prg = _build_basic_sys_stub(0xC500)
        # Load address $0801.
        self.assertEqual(prg[:2], b"\x01\x08")
        # Next-line pointer: 0x0801 + 4 (ptr + line num) + 1 (SYS) + 1
        # (space) + len("50432") + 1 (EOL) = 0x0801 + 4 + 8 = 0x080D.
        self.assertEqual(prg[2:4], b"\x0d\x08")
        # Line number 10.
        self.assertEqual(prg[4:6], b"\x0a\x00")
        # SYS token + space + "50432" + EOL + end-of-program.
        self.assertEqual(prg[6:], b"\x9e\x2050432\x00\x00\x00")

    def test_reinit_stub_uploaded_after_player_mc(self):
        # The stub is the 3rd DMA write, after payload + main MC. cue_song_reinit
        # assumes it is in place; patching one that isn't crashes the next IRQ.
        self.api.run_sid_player(self._make_sid(load=0x2000, init=0x2003, play=0x2006))
        self.assertEqual(len(self.dma_writes), 3)
        addr, stub = self.dma_writes[2]
        self.assertEqual(addr, REINIT_STUB_ADDR)
        self.assertEqual(len(stub), len(REINIT_STUB_TEMPLATE))

    def test_reinit_stub_gives_the_timer_back_before_init(self):
        for system in ("NTSC", "PAL"):
            with self.subTest(system=system):
                self.api.profile = replace(self.api.profile, system=system)
                self.api.run_sid_player(self._make_sid())
                _, stub = self.dma_writes[-1]
                lo, hi = kernal_cia1_latch(system).to_bytes(2, "little")
                self.assertEqual(
                    stub[:10], bytes([0xA9, lo, 0x8D, 0x04, 0xDC, 0xA9, hi, 0x8D, 0x05, 0xDC])
                )
                self.assertEqual(stub[10:14], b"\xa9\x37\x85\x01")

    def test_reinit_stub_template_offsets(self):
        # The address-bearing bytes are 0x00 placeholders in the template.
        t = REINIT_STUB_TEMPLATE
        self.assertEqual(t[_REINIT_PATCH_BANK - 1], 0xA9)  # LDA #<bank>
        self.assertEqual(t[_REINIT_PATCH_BANK], 0x37)  # default seed
        self.assertEqual(
            t[_REINIT_PATCH_BANK + 1 : _REINIT_PATCH_BANK + 3], bytes([0x85, 0x01])
        )  # STA $01
        self.assertEqual(t[_REINIT_PATCH_SONG - 1], 0xA9)  # LDA #imm
        self.assertEqual(t[_REINIT_PATCH_INIT_LO - 1], 0x20)  # JSR
        self.assertEqual(t[_REINIT_PATCH_IRQ_LO - 1], 0xA9)  # LDA #<play
        self.assertEqual(t[_REINIT_PATCH_IRQ_HI - 1], 0xA9)  # LDA #>play
        # STA $0314 / STA $0315 sandwich the LDAs.
        self.assertEqual(
            t[_REINIT_PATCH_IRQ_LO + 1 : _REINIT_PATCH_IRQ_LO + 4], bytes([0x8D, 0x14, 0x03])
        )
        self.assertEqual(
            t[_REINIT_PATCH_IRQ_HI + 1 : _REINIT_PATCH_IRQ_HI + 4], bytes([0x8D, 0x15, 0x03])
        )
        # Without the chain to $EA31 the CPU never returns to the spin loop.
        self.assertEqual(t[-3:], bytes([0x4C, 0x31, 0xEA]), "stub must end with JMP $EA31")

    def test_reinit_stub_uploaded_restores_play_handler_vector(self):
        # The patched stub re-installs $0314/$0315 → player_base +
        # SID_PLAYER_IRQ_HANDLER_OFFSET, so later IRQ ticks resume calling PLAY
        # instead of jumping into garbage.
        self.api.run_sid_player(self._make_sid(load=0x2000, init=0x2003, play=0x2006))
        _, stub = self.dma_writes[2]
        expected_irq = SID_PLAYER_MC_ADDR + SID_PLAYER_IRQ_HANDLER_OFFSET
        self.assertEqual(stub[_REINIT_PATCH_IRQ_LO], expected_irq & 0xFF)
        self.assertEqual(stub[_REINIT_PATCH_IRQ_HI], (expected_irq >> 8) & 0xFF)

    def test_reinit_stub_restores_master_volume(self):
        # $D418=$0F after JSR init: some PSID INITs zero the master volume, which
        # would otherwise leave the SID silent until the user cycles.
        t = REINIT_STUB_TEMPLATE
        # After JSR init the stub restores the resting bank ($37) at 23-26,
        # then the master volume. Bytes 27-31: LDA #$0F ; STA $D418.
        self.assertEqual(
            t[27:32], b"\xa9\x0f\x8d\x18\xd4", "stub must restore $D418=$0F after JSR init"
        )

    def test_reinit_stub_carries_song_and_init_at_upload(self):
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=1),
            song=5,
        )
        _, stub = self.dma_writes[2]
        # Pre-seeded with the starting song, so a cue with no song change replays
        # the same INIT.
        self.assertEqual(stub[_REINIT_PATCH_SONG], 5 - 1)
        # init_addr matches the main player, so a cue only re-patches the song byte.
        self.assertEqual(stub[_REINIT_PATCH_INIT_LO], 0x03)
        self.assertEqual(stub[_REINIT_PATCH_INIT_HI], 0x20)

    def test_cue_song_reinit_patches_song_and_swaps_vector(self):
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=1)
        )
        n_setup_writes = len(self.dma_writes)
        self.api.cue_song_reinit(7)

        cue_writes = self.dma_writes[n_setup_writes:]
        self.assertEqual(
            len(cue_writes),
            4,
            "cue must do 4 DMA writes: song patch + playBank restore + divider reset + vector swap",
        )
        addr1, payload1 = cue_writes[0]
        self.assertEqual(addr1, REINIT_STUB_ADDR + _REINIT_PATCH_SONG)
        self.assertEqual(payload1, bytes([7 - 1]))
        # No override passed → the heuristic default $37 for this $20xx-page tune.
        addr2, payload2 = cue_writes[1]
        self.assertEqual(addr2, SID_PLAYER_MC_ADDR + _SID_PATCH_PLAYBANK)
        self.assertEqual(payload2, bytes([CPU.PORT_DEFAULT]))
        divider_write = (SID_PLAYER_MC_ADDR + SID_PLAYER_DIVIDER_OFFSET, b"\x01")
        self.assertEqual(cue_writes[2], divider_write)
        # Last: 2-byte atomic vector swap to point at the stub.
        addr4, payload4 = cue_writes[3]
        self.assertEqual(addr4, VECTORS.IRQ)
        self.assertEqual(payload4, bytes([REINIT_STUB_ADDR & 0xFF, (REINIT_STUB_ADDR >> 8) & 0xFF]))

    def test_a_cued_subtune_starts_at_its_cue_not_after_the_rate_is_settled(self):
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=1)
        )
        clock = [200.0]

        def settle(**_kwargs):
            clock[0] += 0.3

        with (
            patch.object(self.api, "_tune_play_divider", side_effect=settle),
            patch.object(api, "time", FakeTime(time=lambda: clock[0])),
        ):
            self.api.cue_song_reinit(7)
        self.assertEqual(self.api.sid_audio_start_time(), 200.0)

    def test_cue_song_reinit_play_bank_override_patches_player_mc(self):
        # A subtune reading RAM under BASIC ROM needs $36 on the player MC's playBank
        # operand, so PLAY of the new subtune banks BASIC out (Times of Lore 2-11).
        self.api.run_sid_player(
            self._make_sid(load=0x2000, init=0x2003, play=0x2006, num_songs=8, start_song=1)
        )
        n_setup = len(self.dma_writes)
        self.api.cue_song_reinit(2, play_bank=CPU.PORT_BASIC_OUT)
        cue_writes = self.dma_writes[n_setup:]
        bank_addr, bank_payload = cue_writes[1]
        self.assertEqual(bank_addr, SID_PLAYER_MC_ADDR + _SID_PATCH_PLAYBANK)
        self.assertEqual(bank_payload, bytes([CPU.PORT_BASIC_OUT]))

    def _kernal_exit_of_one_irq(self, ram: bytearray) -> int:
        """Run the uploaded player's $0314 handler on a 6502 and return the
        KERNAL address it leaves through."""
        mpu = MPU(memory=ram)
        mpu.pc = SID_PLAYER_MC_ADDR + SID_PLAYER_IRQ_HANDLER_OFFSET
        for _ in range(100):
            if mpu.pc >= 0xE000:
                return mpu.pc
            mpu.step()
        self.fail("the IRQ handler never reached the KERNAL")

    def test_play_can_be_skipped_and_let_run_on(self):
        calls = 0x2100
        play = (0xEE, calls & 0xFF, calls >> 8, 0x60)  # INC calls / RTS
        self.api.run_sid_player(
            make_psid(load=0x2000, init=0x2004, play=0x2000, payload=(*play, 0x60))
        )
        ram = bytearray(0x10000)
        done = 0

        def land_new_writes():
            nonlocal done
            for addr, data in self.dma_writes[done:]:
                ram[addr : addr + len(data)] = data
            done = len(self.dma_writes)

        land_new_writes()
        for enabled, expected_calls in ((None, 1), (False, 1), (False, 1), (True, 2)):
            if enabled is not None:
                self.api.set_sid_play_enabled(enabled)
                self.assertEqual([len(d) for _, d in self.dma_writes[done:]], [1])
                land_new_writes()
            self.assertEqual(self._kernal_exit_of_one_irq(ram), 0xEA31)
            self.assertEqual(ram[calls], expected_calls)

    def test_skipping_play_before_run_sid_player_raises(self):
        with self.assertRaisesRegex(RuntimeError, "before run_sid_player"):
            self.api.set_sid_play_enabled(False)

    def test_cue_song_reinit_before_run_sid_player_raises(self):
        # With no uploaded stub, a cue would DMA into wherever a stale default was
        # and corrupt RAM, so it must raise.
        with self.assertRaisesRegex(RuntimeError, "before run_sid_player"):
            self.api.cue_song_reinit(2)

    def test_cue_song_reinit_out_of_range_song_raises(self):
        # song<=0 reached song_is_vsync's `speed >> (song - 1)` with a negative
        # shift — an opaque ValueError. song > num_songs is the same class.
        self.api.run_sid_player(self._make_sid(num_songs=4))
        n_setup = len(self.dma_writes)
        with self.assertRaisesRegex(ValueError, "out of range"):
            self.api.cue_song_reinit(0)
        with self.assertRaisesRegex(ValueError, "out of range"):
            self.api.cue_song_reinit(5)
        self.assertEqual(len(self.dma_writes), n_setup, "no partial DMA writes on rejection")

    def test_relocates_player_when_payload_overlaps_default(self):
        # $C200 + 0x800 covers $C200-$C9FF, overlapping both the default player
        # ($C300-$C322) and the default stub ($C400-$C419).
        sid = self._make_sid(load=0xC200, init=0xC200, play=0xC203, payload_len=0x800)
        self.api.run_sid_player(sid)

        _, _ = self.dma_writes[0]  # SID payload
        player_addr, mc = self.dma_writes[1]
        stub_addr, stub = self.dma_writes[2]
        self.assertNotEqual(
            player_addr, SID_PLAYER_MC_ADDR, "player must relocate off $C300 when payload overlaps"
        )
        self.assertNotEqual(
            stub_addr, REINIT_STUB_ADDR, "stub must relocate off $C400 when payload overlaps"
        )
        payload_hi = 0xC200 + 0x800
        self.assertGreaterEqual(player_addr, payload_hi)
        self.assertGreaterEqual(stub_addr, payload_hi)
        # Both still below the I/O area at $D000.
        self.assertLess(player_addr + len(mc), 0xD000)
        self.assertLess(stub_addr + len(stub), 0xD000)
        expected_irq = player_addr + SID_PLAYER_IRQ_HANDLER_OFFSET
        self.assertEqual(mc[_SID_PATCH_IRQ_LO], expected_irq & 0xFF)
        self.assertEqual(mc[_SID_PATCH_IRQ_HI], (expected_irq >> 8) & 0xFF)
        expected_spin = player_addr + SID_PLAYER_SPIN_OFFSET
        self.assertEqual(mc[_SID_PATCH_SPIN_LO], expected_spin & 0xFF)
        self.assertEqual(mc[_SID_PATCH_SPIN_HI], (expected_spin >> 8) & 0xFF)
        self.assertEqual(stub[_REINIT_PATCH_IRQ_LO], expected_irq & 0xFF)
        self.assertEqual(stub[_REINIT_PATCH_IRQ_HI], (expected_irq >> 8) & 0xFF)
        # The BASIC SYS stub targets the relocated player_base.
        prg = self.kicks[0]
        sys_idx = prg.index(b"\x9e")
        digits_end = prg.index(b"\x00", sys_idx)
        digits = prg[sys_idx + 2 : digits_end].decode("ascii")
        self.assertEqual(int(digits), player_addr)

    def test_relocated_cue_song_reinit_uses_relocated_stub_addr(self):
        # Pointing $0314/$0315 at the default $C400 would dispatch into stale bytes.
        sid = self._make_sid(load=0xC200, init=0xC200, play=0xC203, payload_len=0x800)
        self.api.run_sid_player(sid)
        relocated_player = self.dma_writes[1][0]
        relocated_stub = self.dma_writes[2][0]
        n_setup = len(self.dma_writes)

        self.api.cue_song_reinit(3)
        cue_writes = self.dma_writes[n_setup:]
        self.assertEqual(len(cue_writes), 4)
        addr1, _ = cue_writes[0]
        addr2, _ = cue_writes[1]
        addr3, payload3 = cue_writes[3]
        self.assertEqual(addr1, relocated_stub + _REINIT_PATCH_SONG)
        self.assertEqual(addr2, relocated_player + _SID_PATCH_PLAYBANK)
        self.assertEqual(addr3, VECTORS.IRQ)
        self.assertEqual(payload3, bytes([relocated_stub & 0xFF, (relocated_stub >> 8) & 0xFF]))

    def test_flush_failure_aborts_before_the_kick(self):
        # Past a flush it cannot confirm, the player MC / re-INIT stub may not be
        # in place, so the irreversible DMARUN reset must not fire.
        patch.object(self.api, "_flush_failure", return_value=OSError("scripted")).start()
        with self.assertRaises(RuntimeError):
            self.api.run_sid_player(self._make_sid())
        self.assertEqual(self.kicks, [])


class FootprintLayoutTest(unittest.TestCase):
    """Footprint-driven player relocation (the Beat_Dis fix).

    When the caller passes an `avoid` bitmap (the tune's RAM write
    footprint ∪ scene-reserved regions), the player must be placed in the
    largest hole free of avoid + payload + the $C000-$C2FF audio region —
    not crammed adjacent to the payload (where scratch-RAM tunes stomp it).
    """

    BUNDLE = _RELOCATED_STUB_OFFSET + len(REINIT_STUB_TEMPLATE)

    @staticmethod
    def _parsed(load=0x1000, size=0x100) -> ParsedPsid:
        return ParsedPsid(
            load_addr=load,
            init_addr=load,
            play_addr=load + 3,
            num_songs=1,
            start_song=1,
            song_to_play=1,
            payload=bytes(size),
        )

    @staticmethod
    def _avoid(*ranges) -> bytearray:
        a = bytearray(65536)
        for lo, hi in ranges:
            a[lo:hi] = b"\x01" * (hi - lo)
        return a

    def test_default_fast_path_when_clean(self):
        parsed = self._parsed(load=0x1000, size=0x100)
        layout = _choose_player_layout(parsed, self._avoid())
        self.assertEqual(layout.player_base, SID_PLAYER_MC_ADDR)
        self.assertEqual(layout.stub_base, REINIT_STUB_ADDR)

    def test_relocates_when_footprint_covers_default(self):
        parsed = self._parsed(load=0x1000, size=0x100)
        avoid = self._avoid((0xC300, 0xC350))
        layout = _choose_player_layout(parsed, avoid)
        self.assertNotEqual(layout.player_base, SID_PLAYER_MC_ADDR)
        end = layout.stub_base + len(REINIT_STUB_TEMPLATE)
        self.assertFalse(any(avoid[layout.player_base : end]))

    def test_beat_dis_shape_relocates_to_largest_hole(self):
        # Beat_Dis-like: payload $A000-$CBD4, tune writes scratch at
        # $CC00-$CC60 (right after payload). Free holes are $0820-$9FFF
        # (minus reserved) and $CC60-$CFFF. Largest-first → the low hole.
        parsed = self._parsed(load=0xA000, size=0xCBD4 - 0xA000)
        # Reserved display regions (as WaveformScene marks) + tune scratch.
        avoid = self._avoid(
            (0x0400, 0x07E8),
            (0x2000, 0x3F40),
            (0x4000, 0x6000),  # scene
            (0xCBFA, 0xCC55),
        )  # scratch
        layout = _choose_player_layout(parsed, avoid)
        # Largest free hole below the payload is $6000-$9FFF (16 KB), bigger than
        # $0820-$1FFF (after the bitmap/ring reserved regions).
        self.assertEqual(layout.player_base, 0x6000)
        self.assertEqual(layout.stub_base, 0x6000 + _RELOCATED_STUB_OFFSET)

    def test_find_free_layout_prefers_largest_hole(self):
        # Two holes: a 200-byte one at $0900 and a 4 KB one at $5000.
        # Everything else blocked. Largest-first picks $5000.
        parsed = self._parsed(load=0x1000, size=0x10)
        avoid = bytearray(b"\x01" * 65536)
        avoid[0x0900 : 0x0900 + 200] = b"\x00" * 200
        avoid[0x5000:0x6000] = b"\x00" * 0x1000
        layout = _find_free_layout(parsed, avoid)
        self.assertEqual(layout.player_base, 0x5000)

    def test_layout_fits_rejects_avoid_overlap(self):
        parsed = self._parsed(load=0x1000, size=0x10)
        layout = _PlayerLayout(player_base=0x6000, stub_base=0x6000 + _RELOCATED_STUB_OFFSET)
        clean = self._avoid()
        self.assertTrue(_layout_fits(layout, parsed, clean))
        dirty = self._avoid((0x6010, 0x6020))  # inside the player MC
        self.assertFalse(_layout_fits(layout, parsed, dirty))

    def test_raises_when_no_hole_fits(self):
        parsed = self._parsed(load=0x1000, size=0x10)
        full = bytearray(b"\x01" * 65536)  # every byte occupied
        with self.assertRaisesRegex(ValueError, "no free slot"):
            _find_free_layout(parsed, full)

    def test_avoid_none_keeps_legacy_heuristic(self):
        # No avoid → adjacent-to-payload fallback (backward compatible).
        parsed = self._parsed(load=0xC200, size=0x800)  # overlaps default
        layout = _choose_player_layout(parsed, None)
        payload_hi = 0xC200 + 0x800
        self.assertGreaterEqual(layout.player_base, payload_hi)


class TunePlayDividerTest(unittest.TestCase):
    """`_tune_play_divider` samples CIA #1 Timer A to estimate the
    SID's reprogrammed PLAY rate, then patches the player MC's tick
    divider so kernal IRQ-tail work (SCNKEY + UDTIM + cursor blink)
    only runs every Nth tick. Without this, fast-PLAY tunes
    (Wizball-class, ~150 Hz) starve PLAY of cycles and distort.
    """

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        # Patch the module's own `time` name, never `c64cast.hw.api.time.sleep`,
        # which reaches the one shared stdlib module — and a .start() with no stop()
        # leaves it patched for every later test in this worker process.
        sleepless = patch.object(api, "time", FakeTime(sleep=MagicMock()))
        self.addCleanup(sleepless.stop)
        sleepless.start()
        flushless = patch.object(self.api, "flush")
        self.addCleanup(flushless.stop)
        flushless.start()
        self.divider_writes: list[tuple[str, str]] = []

        def _fake_write(address, data_hex):
            self.divider_writes.append((address, data_hex))

        patch.object(self.api, "write_memory", side_effect=_fake_write).start()

    def tearDown(self):
        patch.stopall()
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def _set_latch(self, value: int):
        """Make read_memory(CIA1.TIMER_A_LO, 2) return `value` as 2 LE bytes."""
        buf = bytes([value & 0xFF, (value >> 8) & 0xFF])
        patch.object(self.api, "read_memory", return_value=buf).start()

    def test_no_layout_returns_1_without_writing(self):
        # _sid_player_layout is None until run_sid_player runs.
        self.assertEqual(self.api._tune_play_divider(), 1)
        self.assertEqual(self.divider_writes, [])

    def test_kernal_default_latch_divides_to_1(self):
        # Kernal-default latch ~$4292 → ~59 Hz PLAY → divider 1 (59 / 30 = 1,
        # kernal chain on every tick).
        from c64cast.hw.api import _PlayerLayout

        self.api._sid_player_layout = _PlayerLayout(
            player_base=SID_PLAYER_MC_ADDR, stub_base=REINIT_STUB_ADDR
        )
        self._set_latch(0x4292)
        n = self.api._tune_play_divider()
        self.assertEqual(n, 1)
        self.assertEqual(len(self.divider_writes), 1)
        addr, data = self.divider_writes[0]
        self.assertEqual(addr, f"{SID_PLAYER_MC_ADDR + SID_PLAYER_DIVIDER_OFFSET:04X}")
        self.assertEqual(data, "01")

    def test_fast_play_rate_divides_above_1(self):
        # Galway/Wizball-style ~151 Hz PLAY (latch ~$196E ≈ 6510 cycles).
        # rate ≈ 1e6 / 6510 ≈ 154 Hz; 154 / 30 = 5.
        from c64cast.hw.api import _PlayerLayout

        self.api._sid_player_layout = _PlayerLayout(
            player_base=SID_PLAYER_MC_ADDR, stub_base=REINIT_STUB_ADDR
        )
        self._set_latch(0x196E)
        n = self.api._tune_play_divider()
        self.assertEqual(n, 5)
        _, data = self.divider_writes[0]
        self.assertEqual(data, "05")

    def test_divider_capped_at_max(self):
        # An absurd PLAY rate (latch=$0100, ~3900 Hz) must clamp to
        # _DIVIDER_MAX so a misread can't starve kernal services entirely.
        from c64cast.hw.api import _PlayerLayout

        self.api._sid_player_layout = _PlayerLayout(
            player_base=SID_PLAYER_MC_ADDR, stub_base=REINIT_STUB_ADDR
        )
        self._set_latch(0x0100)
        n = self.api._tune_play_divider()
        self.assertEqual(n, self.api._DIVIDER_MAX)

    def test_read_failure_returns_1_without_patching(self):
        # A REST failure must NOT raise — the player keeps running with
        # whatever divider was already in place (template seeds 1).
        from c64cast.hw.api import _PlayerLayout

        self.api._sid_player_layout = _PlayerLayout(
            player_base=SID_PLAYER_MC_ADDR, stub_base=REINIT_STUB_ADDR
        )
        patch.object(self.api, "read_memory", return_value=None).start()
        self.assertEqual(self.api._tune_play_divider(), 1)
        self.assertEqual(self.divider_writes, [])


class LaunchProgramTest(unittest.TestCase):
    """`launch_program` runs a .prg over DMARUN and POSTs a .crt to run_crt,
    re-raising failures so LauncherScene can advance."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.addCleanup(patch.stopall)
        patch.object(self.api, "flush").start()
        patch.object(self.api, "_flush_failure", return_value=None).start()
        patch.object(self.api, "invalidate_cache").start()
        self.post = patch.object(self.api.session, "post").start()
        self.post.return_value.raise_for_status.return_value = None
        self.dmarun = patch.object(self.api.socket_dma, "dmarun").start()

    def _write(self, tmp, name, data=b"\x01\x08"):
        import os

        p = os.path.join(tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_prg_runs_over_dmarun_not_rest(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self.api.launch_program(self._write(tmp, "game.prg", b"\x01\x08\x60"))
        self.assertEqual(self.dmarun.call_args.args[0], b"\x01\x08\x60")
        self.post.assert_not_called()

    def test_a_failed_dmarun_raises_runtime_error(self):
        import tempfile

        self.dmarun.side_effect = SocketDMAError("down")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "DMARUN failed"):
                self.api.launch_program(self._write(tmp, "game.prg"))

    def test_crt_uses_run_crt_endpoint_case_insensitive(self):
        import tempfile

        from c64cast.hw.c64 import U64_API

        with tempfile.TemporaryDirectory() as tmp:
            self.api.launch_program(self._write(tmp, "cart.CRT"))
        self.assertTrue(self.post.call_args.args[0].endswith(U64_API.RUN_CRT))
        self.dmarun.assert_not_called()

    def test_unsupported_extension_raises(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "unsupported extension"):
                self.api.launch_program(self._write(tmp, "disk.d64"))
        self.post.assert_not_called()
        self.dmarun.assert_not_called()

    def test_prg_loading_past_ffff_is_refused_before_anything_is_sent(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "loads past"):
                self.api.launch_program(self._write(tmp, "game.prg", b"\x00\xc0" + bytes(0x4001)))
        self.dmarun.assert_not_called()
        self.post.assert_not_called()

    def test_post_failure_reraises(self):
        import tempfile

        import requests

        self.post.return_value.raise_for_status.side_effect = requests.HTTPError("boom")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(requests.HTTPError):
                self.api.launch_program(self._write(tmp, "cart.crt"))

    def test_flush_failure_aborts_before_the_kick(self):
        import tempfile

        # The kick resets the C64; it must not fire past a flush that could not
        # confirm the pending DMA writes landed.
        patch.object(self.api, "_flush_failure", return_value=OSError("scripted")).start()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                self.api.launch_program(self._write(tmp, "game.prg"))
        self.dmarun.assert_not_called()


class ResetAfterCartridgeTest(unittest.TestCase):
    """A `machine:reset` restarts whatever cartridge `run_crt` started, so
    `reset()` reboots instead until something puts the configured cartridge
    back: the reboot itself, or a DMARUN kick."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.addCleanup(patch.stopall)
        patch.object(self.api, "flush").start()
        patch.object(self.api, "_flush_failure", return_value=None).start()
        patch.object(self.api, "invalidate_cache").start()
        patch.object(self.api, "blank_display").start()
        self.post = patch.object(self.api.session, "post").start()
        self.post.return_value.raise_for_status.return_value = None
        self.put = patch.object(self.api.session, "put").start()
        self.dmarun = patch.object(self.api.socket_dma, "dmarun").start()
        self.tmp = tempfile.mkdtemp()

    def _launch(self, name, data=b"\x01\x08"):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        self.api.launch_program(path)

    def _reset_url(self):
        self.put.reset_mock()
        self.api.reset()
        return self.put.call_args.args[0]

    def test_reset_after_a_cartridge_reboots(self):
        self._launch("cart.crt")
        self.assertEqual(self._reset_url(), self.api.reboot_url)

    def test_the_reset_after_that_reboot_is_a_plain_reset(self):
        self._launch("cart.crt")
        self.api.reset()
        self.assertEqual(self._reset_url(), self.api.reset_url)

    def test_a_dmarun_kick_after_the_cartridge_puts_back_the_plain_reset(self):
        self._launch("cart.crt")
        self._launch("game.prg")
        self.assertEqual(self._reset_url(), self.api.reset_url)

    def test_a_reboot_that_failed_is_tried_again(self):
        self._launch("cart.crt")
        self.put.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.reset()
        self.put.side_effect = None
        self.assertEqual(self._reset_url(), self.api.reboot_url)

    def test_reset_without_a_cartridge_stays_a_plain_reset(self):
        self.assertEqual(self._reset_url(), self.api.reset_url)


class FlushOrRaiseOwnWritesTest(unittest.TestCase):
    """`_flush_or_raise` answers for the calling thread's writes only: another
    thread's flush cannot consume the report of a loss this thread's writes
    suffered, and another thread's loss does not refuse this thread's launch."""

    def setUp(self):
        with patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True):
            self.api = Ultimate64API("http://example.invalid")
        self.fake1 = FakeSocket([_IDENT_REPLY, _IDENT_REPLY])
        self.api.socket_dma = _client_with(self.fake1)
        self.addCleanup(self._close)

    def _close(self):
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def _redial_socket(self):
        return patch(
            "c64cast.hw.socket_dma.socket.create_connection",
            return_value=FakeSocket([_IDENT_REPLY, _IDENT_REPLY, _IDENT_REPLY]),
        )

    def test_another_threads_flush_does_not_hide_a_lost_write_from_this_one(self):
        mark = self.api.write_loss_mark()
        self.api._emit(0xD020, b"\x0e")
        self.fake1.peer_reset = True
        with self._redial_socket(), self.assertLogs("c64cast.hw", level="DEBUG"):
            _on_another_thread(self.api.flush)
            with self.assertRaisesRegex(RuntimeError, "refusing to launch"):
                self.api._flush_or_raise("launch", mark)

    def test_another_threads_lost_write_does_not_refuse_this_launch(self):
        mark = self.api.write_loss_mark()
        with _live_thread_that(lambda: self.api._emit(0xD020, b"\x0e")):
            self.fake1.peer_reset = True
            with self._redial_socket(), self.assertLogs("c64cast.hw", level="DEBUG"):
                self.api._flush_or_raise("launch", mark)

    def test_a_write_that_failed_before_a_clean_flush_refuses_the_launch(self):
        mark = self.api.write_loss_mark()
        with patch.object(self.api.socket_dma, "dmawrite", side_effect=SocketDMAError("down")):
            with self.assertLogs("c64cast.hw", level="DEBUG"):
                self.api._emit(0xD020, b"\x0e")
        with self.assertRaisesRegex(RuntimeError, "refusing to launch"):
            self.api._flush_or_raise("launch", mark)

    def test_another_threads_failed_write_is_not_this_threads(self):
        mark = self.api.write_loss_mark()
        with patch.object(self.api.socket_dma, "dmawrite", side_effect=SocketDMAError("down")):
            with self.assertLogs("c64cast.hw", level="DEBUG"):
                _on_another_thread(lambda: self.api._emit(0xD020, b"\x0e"))
        self.assertFalse(self.api.writes_lost_since(mark))
        self.assertEqual(self.api.delivery_epoch, 1)

    def test_a_loss_charged_before_the_mark_does_not_refuse_the_launch(self):
        # The render path never flushes, so a frame lost mid-scene is still
        # pending on the playlist thread when the next scene's launch writes.
        self.api._emit(0xD020, b"\x0e")
        self.fake1.peer_reset = True
        with self._redial_socket(), self.assertLogs("c64cast.hw", level="DEBUG"):
            self.assertEqual(self.api.delivery_epoch, 1)
            mark = self.api.write_loss_mark()
            self.api._emit(0xD021, b"\x00")
            self.api._flush_or_raise("launch", mark)

    def _lose_a_write_mid_setup(self, *_args, **_kwargs):
        self.api._emit(0xD020, b"\x0e")
        self.fake1.peer_reset = True
        self.api._emit(0xD021, b"\x00")

    def test_a_sid_launch_refuses_over_a_write_lost_while_it_uploaded(self):
        launch = MagicMock()
        with (
            patch.object(self.api, "_write_sid_blobs", side_effect=self._lose_a_write_mid_setup),
            patch.object(self.api, "_run_prg") as post,
            self._redial_socket(),
            self.assertLogs("c64cast.hw", level="DEBUG"),
        ):
            with self.assertRaisesRegex(RuntimeError, "run_sid_player: .*refusing to launch"):
                self.api._launch_sid_player(launch)
        post.assert_not_called()

    def test_a_char_rom_dump_refuses_over_a_write_lost_while_it_uploaded_the_stub(self):
        with (
            patch.object(self.api, "write_memory_file", side_effect=self._lose_a_write_mid_setup),
            patch.object(self.api, "_run_prg") as kick,
            self._redial_socket(),
            self.assertLogs("c64cast.hw", level="DEBUG"),
        ):
            with self.assertRaisesRegex(RuntimeError, "dump_char_rom: .*refusing to launch"):
                self.api.dump_char_rom()
        # Only the clear loop dump_char_rom restores on the way out, never the stub.
        self.assertEqual([c.args[0] for c in kick.call_args_list], [BASIC_CLEAR_LOOP_PRG])

    def test_a_loss_charged_after_the_mark_still_refuses_the_launch(self):
        self.api._emit(0xD020, b"\x0e")
        self.fake1.peer_reset = True
        mark = self.api.write_loss_mark()
        with self._redial_socket(), self.assertLogs("c64cast.hw", level="DEBUG"):
            self.assertEqual(self.api.delivery_epoch, 1)
            with self.assertRaisesRegex(RuntimeError, "refusing to launch"):
                self.api._flush_or_raise("launch", mark)


class _ResettableConnection:
    """One connection to a fake DMA server that answers every IDENTIFY and,
    once `reset`, refuses everything. It records the writes it took and each
    answered IDENTIFY, so a write is lost when it reached a connection that
    was reset with no answer after it."""

    def __init__(self, opened: list[_ResettableConnection]):
        self.reset = False
        self.events: list[int | None] = []
        self._reply = bytearray()
        opened.append(self)

    def settimeout(self, _t):
        pass

    def setsockopt(self, *_a):
        pass

    def getsockopt(self, *_a):
        return 0

    def shutdown(self, _how):
        pass

    def close(self):
        pass

    def sendall(self, data: bytes) -> None:
        if self.reset:
            raise BrokenPipeError("reset")
        opcode = struct.unpack("<H", data[:2])[0]
        if opcode == CMD_IDENTIFY:
            self._reply += b"\x04TEST"
        elif opcode == CMD_DMAWRITE:
            self.events.append(struct.unpack("<H", data[4:6])[0])

    def recv(self, n: int, flags: int = 0) -> bytes:
        if self.reset:
            raise ConnectionResetError("reset")
        if flags & socket.MSG_PEEK or not self._reply:
            raise BlockingIOError("nothing pending")
        out = bytes(self._reply[:n])
        del self._reply[:n]
        if not self._reply:
            self.events.append(None)
        return out


def _lost_writes(opened: list[_ResettableConnection]) -> set[int]:
    lost: set[int] = set()
    for conn in opened:
        if conn.reset:
            unanswered: list[int] = []
            for event in conn.events:
                unanswered = [] if event is None else [*unanswered, event]
            lost.update(unanswered)
    return lost


class FlushOrRaiseUnderConcurrentLossTest(unittest.TestCase):
    """A launch that `_flush_or_raise` lets through never stands on a write of
    its own thread that was lost, however a render thread writing, resetting
    the connection and checking for loss interleaves with it."""

    def test_no_launch_proceeds_over_a_lost_write_of_its_own(self):
        opened: list[_ResettableConnection] = []
        with (
            quiet_logging(),
            patch(
                "c64cast.hw.socket_dma.socket.create_connection",
                side_effect=lambda *_a, **_k: _ResettableConnection(opened),
            ),
        ):
            with patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True):
                backend = Ultimate64API("http://example.invalid")
            backend.socket_dma = SocketDMAClient("test-host", 64)
            backend.socket_dma.connect()
            stop = threading.Event()

            def render() -> None:
                chaos = random.Random(1)
                while not stop.is_set():
                    backend._emit(0xD020, b"\x01")
                    if chaos.random() < 0.3:
                        opened[-1].reset = True
                    if chaos.random() < 0.2:
                        backend.socket_dma.check_for_loss()
                    time.sleep(0)

            renderer = threading.Thread(target=render)
            renderer.start()
            launcher = random.Random(2)
            unsafe = refused = 0
            addr = 0x1000
            try:
                for _ in range(300):
                    mark = backend.write_loss_mark()
                    mine = []
                    for _ in range(launcher.randint(1, 4)):
                        addr += 1
                        mine.append(addr)
                        backend._emit(addr, b"\x00")
                        time.sleep(0)
                        if launcher.random() < 0.1:
                            opened[-1].reset = True
                    try:
                        backend._flush_or_raise("launch", mark)
                    except RuntimeError:
                        refused += 1
                        continue
                    if set(mine) & _lost_writes(opened):
                        unsafe += 1
            finally:
                stop.set()
                renderer.join()
                backend.socket_dma.close()
        self.assertEqual(unsafe, 0)
        self.assertGreater(refused, 0)


class PutConfigItemTest(unittest.TestCase):
    """put_config_item() issues the REST config-write the REU auto-provisioner
    relies on: PUT /v1/configs/<category>/<item>?value=<value>, spaces in the
    category/item path percent-encoded, value passed as a query param."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.put = patch.object(self.api.session, "put").start()
        self.addCleanup(patch.stopall)

    def test_builds_route_and_value_param(self):
        self.api.put_config_item("C64 and Cartridge Settings", "RAM Expansion Unit", "Enabled")
        self.put.assert_called_once()
        args, kwargs = self.put.call_args
        url = args[0] if args else kwargs["url"]
        self.assertEqual(
            url,
            "http://example.invalid/v1/configs/"
            "C64%20and%20Cartridge%20Settings/RAM%20Expansion%20Unit",
        )
        self.assertEqual(kwargs["params"], {"value": "Enabled"})

    def test_http_error_propagates(self):
        import requests

        self.put.return_value.raise_for_status.side_effect = requests.HTTPError("400")
        with self.assertRaises(requests.HTTPError):
            self.api.put_config_item("C64 and Cartridge Settings", "REU Size", "16 MB")


# GET /v1/info bodies. 3.15a is a live capture from a U64-II; 3.14e has the
# same shape minus the fields 3.15a added (git_commit_hash, ethernet_mac,
# wifi_mac), per software/api/routes.cc at that tag.
_INFO_3_15A = {
    "product": "Ultimate 64-II",
    "firmware_version": "3.15a",
    "git_commit_hash": "dddd29b2",
    "fpga_version": "125",
    "core_version": "1.50",
    "hostname": "Ultimate-64-II-73F767",
    "unique_id": "B95B01",
    "ethernet_mac": "02:15:41:73:F7:67",
    "wifi_mac": "48:CA:43:5A:73:78",
    "errors": [],
}
_INFO_3_14E = {
    "product": "Ultimate 64",
    "firmware_version": "3.14e",
    "fpga_version": "124",
    "core_version": "1.47",
    "hostname": "Ultimate-64-5D327C",
    "unique_id": "5D327C",
    "errors": [],
}


class ReadSideTest(unittest.TestCase):
    """The REST read surface (read_memory / probe / get_config_category /
    get_device_info / run_basic_clear_loop / reset): URL + params shape,
    the str-coercion contract on config/info maps, and which failures are
    swallowed (best-effort polling paths return None / log) versus
    propagated (config reads the caller must know about)."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.get = patch.object(self.api.session, "get").start()
        self.get.return_value.raise_for_status.return_value = None
        self.addCleanup(patch.stopall)

    def test_read_memory_requests_hex_address_and_length(self):
        self.get.return_value.content = b"\x02"
        data = self.api.read_memory(0x028D, 1)
        self.assertEqual(data, b"\x02")
        _, kwargs = self.get.call_args
        self.assertEqual(kwargs["params"], {"address": "028D", "length": "1"})

    def test_read_memory_returns_none_on_transport_failure(self):
        # The keyboard/launcher pollers call this at 10 Hz; a dropped read is
        # "couldn't tell", never an exception.
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        self.assertIsNone(self.api.read_memory(0x028D, 1))

    def test_read_memory_returns_none_on_http_error(self):
        import requests

        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("500")
        self.assertIsNone(self.api.read_memory(0x0400, 8))

    def test_probe_reports_status_and_swallows_failure(self):
        self.get.return_value.status_code = 200
        self.assertEqual(self.api.probe(), "HTTP 200")
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        self.assertIsNone(self.api.probe())

    def test_probe_ignores_a_failed_version_request(self):
        import requests

        self.get.side_effect = [MagicMock(status_code=200), requests.ConnectionError("down")]
        with self.assertLogs("c64cast.hw.api", "DEBUG"):
            self.assertEqual(self.api.probe(), "HTTP 200")

    def test_probe_ignores_an_unrouted_version_request(self):
        self.get.side_effect = [MagicMock(status_code=200), MagicMock(status_code=404)]
        self.assertEqual(self.api.probe(), "HTTP 200")

    def test_get_config_category_unwraps_and_coerces_to_str(self):
        # The firmware's emit_store wraps the items under the category name
        # and mixes ints (value items) with strings (enum labels).
        self.get.return_value.json.return_value = {
            "Audio Mixer": {"Volume SID Left": 0, "Pan SID Left": "Left 3"},
        }
        got = self.api.get_config_category("Audio Mixer")
        self.assertEqual(got, {"Volume SID Left": "0", "Pan SID Left": "Left 3"})

    def test_get_config_category_unexpected_shape_returns_empty(self):
        self.get.return_value.json.return_value = ["not", "a", "dict"]
        self.assertEqual(self.api.get_config_category("Audio Mixer"), {})

    def test_get_config_category_absent_reads_empty_on_both_firmware_answers(self):
        # 3.15 answers 404 + a JSON error naming the category; earlier firmware
        # (and C64 Ultimate 1.1.0) answers 200 with only the errors array.
        import requests

        self.get.return_value.status_code = 404
        self.get.return_value.json.return_value = {
            "errors": ["No configuration category matches 'Audio Output Settings'."]
        }
        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
        self.assertEqual(self.api.get_config_category("Audio Output Settings"), {})

        self.get.return_value.status_code = 200
        self.get.return_value.json.return_value = {"errors": []}
        self.get.return_value.raise_for_status.side_effect = None
        self.assertEqual(self.api.get_config_category("Audio Output Settings"), {})

    def test_get_config_category_404_without_json_error_raises(self):
        # No JSON error body: the route itself is missing, which is a failure.
        import requests

        self.get.return_value.status_code = 404
        self.get.return_value.json.side_effect = ValueError("not JSON")
        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
        with self.assertRaises(requests.HTTPError):
            self.api.get_config_category("Audio Mixer")

    def test_get_config_category_404_with_empty_errors_raises(self):
        import requests

        self.get.return_value.status_code = 404
        self.get.return_value.json.return_value = {"errors": []}
        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
        with self.assertRaises(requests.HTTPError):
            self.api.get_config_category("Audio Mixer")

    def test_get_config_category_404_too_deep_to_parse_raises_http_error(self):
        import requests

        self.get.return_value.status_code = 404
        self.get.return_value.json.side_effect = RecursionError
        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
        with self.assertRaises(requests.HTTPError):
            self.api.get_config_category("Audio Mixer")

    def test_get_config_category_200_too_deep_to_parse_raises_value_error(self):
        self.get.return_value.status_code = 200
        self.get.return_value.json.side_effect = RecursionError
        self.get.return_value.raise_for_status.side_effect = None
        with self.assertRaises(ValueError):
            self.api.get_config_category("Audio Mixer")

    def test_read_config_category_body_tells_absent_from_present(self):
        from c64cast.hw.api import read_config_category_body

        self.get.return_value.status_code = 200
        self.get.return_value.json.return_value = {"Audio Mixer": {}, "errors": []}
        self.assertEqual(
            read_config_category_body(self.api.session, self.api.base_url, "Audio Mixer"),
            {"Audio Mixer": {}, "errors": []},
        )
        self.get.return_value.json.return_value = {"errors": []}
        self.assertIsNone(
            read_config_category_body(self.api.session, self.api.base_url, "Audio Mixer")
        )

    def test_get_config_category_propagates_http_error(self):
        # AsidScene decides its socket policy on the answer, so it must see failure.
        import requests

        self.get.return_value.raise_for_status.side_effect = requests.HTTPError("500")
        with self.assertRaises(requests.HTTPError):
            self.api.get_config_category("Audio Mixer")

    def test_get_device_info_coerces_to_str(self):
        self.get.return_value.json.return_value = {"unique_id": "5D327C", "core": 137}
        self.assertEqual(self.api.get_device_info(), {"unique_id": "5D327C", "core": "137"})
        args, _ = self.get.call_args
        self.assertEqual(args[0], "http://example.invalid/v1/info")

    def test_describe_device_names_the_unit_and_its_firmware(self):
        # `product` is the only field over this API that tells a U64 from a U2+,
        # and the two expose different config categories.
        self.get.return_value.json.return_value = {
            "product": "Ultimate II+",
            "unique_id": "5D327C",
            "firmware_version": "3.14d",
            "fpga_version": "122",
        }
        self.assertEqual(
            self.api.describe_device(), "Ultimate II+ 5D327C (firmware 3.14d, FPGA 122)"
        )

    def test_describe_device_reads_a_3_14e_unit_without_a_build_hash(self):
        # 3.14e reports core_version but has no git_commit_hash or MACs; asking
        # for the detailed line must not invent a build.
        self.get.return_value.json.return_value = _INFO_3_14E
        self.assertEqual(
            self.api.describe_device(detailed=True),
            "Ultimate 64 5D327C (firmware 3.14e, FPGA 124, core 1.47)",
        )

    def test_describe_device_shows_the_3_15a_build_only_when_detailed(self):
        self.get.return_value.json.return_value = _INFO_3_15A
        self.assertEqual(
            self.api.describe_device(),
            "Ultimate 64-II B95B01 (firmware 3.15a, FPGA 125, core 1.50)",
        )
        self.assertEqual(
            self.api.describe_device(detailed=True),
            "Ultimate 64-II B95B01 (firmware 3.15a build dddd29b2, FPGA 125, core 1.50)",
        )

    def test_describe_device_never_names_a_mac(self):
        self.get.return_value.json.return_value = _INFO_3_15A
        for detailed in (False, True):
            line = self.api.describe_device(detailed=detailed)
            self.assertNotIn(_INFO_3_15A["ethernet_mac"], line)
            self.assertNotIn(_INFO_3_15A["wifi_mac"], line)

    def test_describe_device_without_a_unique_id(self):
        # `unique_id` is reported only while the unit's Unique ID setting is
        # non-empty.
        info = {k: v for k, v in _INFO_3_15A.items() if k != "unique_id"}
        self.get.return_value.json.return_value = info
        self.assertEqual(
            self.api.describe_device(),
            "Ultimate 64-II (firmware 3.15a, FPGA 125, core 1.50)",
        )

    def test_describe_device_cannot_forge_a_log_line(self):
        self.get.return_value.json.return_value = {
            "product": "Ultimate 64\r\nERROR:c64cast:forged\x1b[2J",
            "firmware_version": "3.15a\n",
        }
        self.assertEqual(
            self.api.describe_device(), "Ultimate 64ERROR:c64cast:forged[2J (firmware 3.15a)"
        )

    def test_describe_device_omits_fields_the_device_did_not_report(self):
        self.get.return_value.json.return_value = {"product": "C64 Ultimate"}
        self.assertEqual(self.api.describe_device(), "C64 Ultimate")

    def test_describe_device_is_empty_when_the_device_wont_answer(self):
        # Firmware without /v1/info must cost a log line, not a crashed run.
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        self.assertEqual(self.api.describe_device(), "")


# What GET /v1/configs lists on each device (live dumps, abridged to what the
# capability probe reads). The U2+ has a config API but none of the three
# multi-SID categories.
_U64_CATEGORIES = [
    "Audio Mixer",
    "SID Sockets Configuration",
    "UltiSID Configuration",
    "SID Addressing",
    "C64 and Cartridge Settings",
]
_U2PLUS_CATEGORIES = [
    "Audio Output Settings",
    "C64 and Cartridge Settings",
    "Network Settings",
]


class RefineCapabilitiesTest(unittest.TestCase):
    """The connect-time capability probe: category presence decides
    `supports_sid_config`, and every failure keeps the optimistic flags —
    a transient read error must never disable SID config on a healthy U64."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.get = patch.object(self.api.session, "get").start()
        self.get.return_value.raise_for_status.return_value = None
        # Every GET answers 200, so the route probes find their routes quietly.
        self.get.return_value.status_code = 200
        self.addCleanup(patch.stopall)

    def _refine_with(self, categories: object, *, product: str = "Ultimate 64-II") -> None:
        self.get.return_value.json.return_value = {
            "product": product,
            "categories": categories,
            "mouse": {"attached": False, "inputs": [], "pending": 0},
            "errors": [],
        }
        self.api.refine_capabilities()

    def test_u64_category_list_keeps_the_sid_surface(self):
        self._refine_with(_U64_CATEGORIES)
        self.assertTrue(self.api.profile.supports_sid_config)
        self.assertFalse(self.api.profile.supports_emusid_mixer)

    def test_u2plus_category_list_revokes_the_sid_surface_with_one_line(self):
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertFalse(self.api.profile.supports_sid_config)
        info_lines = [r for r in cm.records if r.levelname == "INFO"]
        self.assertEqual(len(info_lines), 1)
        self.assertIn("no multi-SID config surface", info_lines[0].getMessage())

    def test_u2plus_category_list_grants_the_emusid_surface(self):
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertTrue(self.api.profile.supports_emusid_mixer)
        self.assertIn("emulated stereo-SID", cm.records[0].getMessage())

    def test_u2plus_category_list_revokes_the_video_stream(self):
        with self.assertLogs("c64cast.hw.api", level="INFO"):
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertFalse(self.api.profile.supports_video_stream)

    def test_u64_category_list_keeps_the_video_stream(self):
        self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        self.assertTrue(self.api.profile.supports_video_stream)

    def _link_cost(self) -> LinkCost:
        p = self.api.profile
        return LinkCost(p.write_cost_floor_s, p.write_cost_intercept_s, p.write_cost_per_byte_s)

    def test_u2plus_category_list_prices_the_link_as_an_ultimate_ii_plus(self):
        with self.assertLogs("c64cast.hw.api", level="INFO"):
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertEqual(self._link_cost(), ULTIMATE_II_PLUS_LINK_COST)

    def test_u2plus_category_list_limits_the_link(self):
        with self.assertLogs("c64cast.hw.api", level="INFO"):
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertEqual(self.api.profile.max_write_rate_hz, 110.0)
        self.assertFalse(self.api.profile.supports_dac_in_bitmap_modes)
        self.assertEqual(self.api.socket_dma.max_unanswered_segments, 12)
        self.api.prioritize_writes_from_this_thread()
        self.assertIn(threading.current_thread(), self.api.socket_dma._lock._priority_threads)

    def test_the_category_list_sets_the_samplers_fetch_ticks(self):
        with self.assertLogs("c64cast.hw.api", level="INFO"):
            self._refine_with(_U2PLUS_CATEGORIES)
        self.assertEqual(self.api.profile.sampler_fetch_ticks, 0.8)
        self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        self.assertEqual(self.api.profile.sampler_fetch_ticks, 0.5)

    def test_the_product_tells_a_first_generation_ultimate_64s_fetch_ticks(self):
        for product, ticks in (
            ("Ultimate 64", 0.75),
            ("Ultimate 64 Elite", 0.75),
            ("Ultimate 64-II", 0.5),
            ("C64 Ultimate", 0.5),
        ):
            with self.subTest(product=product):
                self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES], product=product)
                self.assertEqual(self.api.profile.sampler_fetch_ticks, ticks)

    def test_an_unreadable_product_plays_at_the_ultimate_64_iis_fetch_ticks(self):
        import requests

        with patch.object(self.api, "get_device_info", side_effect=requests.ConnectionError):
            self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        self.assertEqual(self.api.profile.sampler_fetch_ticks, 0.5)

    def test_u64_category_list_leaves_the_link_unlimited(self):
        self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        self.assertEqual(self.api.profile.max_write_rate_hz, 200.0)
        self.assertTrue(self.api.profile.supports_dac_in_bitmap_modes)
        self.assertIsNone(self.api.socket_dma.max_unanswered_segments)
        self.api.prioritize_writes_from_this_thread()
        self.assertNotIn(threading.current_thread(), self.api.socket_dma._lock._priority_threads)

    def test_u64_category_list_keeps_the_ultimate_64_link_cost(self):
        self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        self.assertEqual(self._link_cost(), ULTIMATE_64_LINK_COST)

    def test_unrecognized_shape_keeps_the_ultimate_64_link_cost(self):
        self._refine_with("not-a-list")
        self.assertEqual(self._link_cost(), ULTIMATE_64_LINK_COST)

    def test_no_surface_at_all_keeps_the_old_message(self):
        # Neither surface — no known hardware, but the probe must not imply a mixer.
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self._refine_with(["C64 and Cartridge Settings"])
        self.assertFalse(self.api.profile.supports_sid_config)
        self.assertFalse(self.api.profile.supports_emusid_mixer)
        self.assertIn("mixer control are unavailable", cm.records[0].getMessage())

    def test_partial_surface_is_revoked(self):
        # asid_sidmap's planners write to all three categories, so two of three
        # is still unusable.
        self._refine_with(["SID Addressing", "C64 and Cartridge Settings"])
        self.assertFalse(self.api.profile.supports_sid_config)

    def test_read_failure_keeps_optimism(self):
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.refine_capabilities()
        self.assertTrue(self.api.profile.supports_sid_config)

    def test_unrecognized_shape_keeps_optimism(self):
        self._refine_with("not-a-list")
        self.assertTrue(self.api.profile.supports_sid_config)

    def test_already_revoked_still_probes_for_the_emusid_surface(self):
        # The emusid grant is evidence-based, so the read happens even on an
        # already-revoked profile, and a second refine is idempotent.
        self.api.profile = replace(self.api.profile, supports_sid_config=False)
        self._refine_with(_U2PLUS_CATEGORIES)
        self.assertFalse(self.api.profile.supports_sid_config)
        self.assertTrue(self.api.profile.supports_emusid_mixer)

    def test_read_failure_keeps_emusid_conservative_false(self):
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.refine_capabilities()
        self.assertFalse(self.api.profile.supports_emusid_mixer)

    def test_run_basic_clear_loop_runs_the_prg_over_dmarun_and_swallows_failure(self):
        patch.object(self.api, "flush").start()
        patch.object(self.api, "invalidate_cache").start()
        patch.object(self.api, "_emit").start()
        dmarun = patch.object(self.api.socket_dma, "dmarun").start()
        post = patch.object(self.api.session, "post").start()
        self.api.run_basic_clear_loop()
        self.assertEqual(dmarun.call_args.args[0], BASIC_CLEAR_LOOP_PRG)
        post.assert_not_called()

        dmarun.side_effect = SocketDMAError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.run_basic_clear_loop()  # best-effort — must not raise

    def test_the_screen_goes_black_once_the_clear_loop_runs(self):
        calls: list[object] = []
        patch.object(self.api, "flush").start()
        patch.object(
            self.api.socket_dma, "dmarun", side_effect=lambda *_a, **_k: calls.append("run")
        ).start()
        patch.object(
            self.api, "_emit", side_effect=lambda addr, data: calls.append((addr, bytes(data)))
        ).start()
        self.api.run_basic_clear_loop()
        self.assertEqual(calls, ["run", (0xD020, b"\x00\x00")])

    def test_run_basic_clear_loop_swallows_a_load_that_never_answers(self):
        patch.object(self.api, "flush").start()
        patch.object(self.api, "invalidate_cache").start()
        patch.object(
            self.api.socket_dma, "dmarun", side_effect=TimeoutError("timed out waiting for 1 bytes")
        ).start()
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.run_basic_clear_loop()

    def test_reset_puts_even_when_pre_blank_fails(self):
        patch.object(self.api, "blank_display", side_effect=OSError("dead socket")).start()
        put = patch.object(self.api.session, "put").start()
        self.api.reset()
        put.assert_called_once()
        self.assertEqual(put.call_args.args[0], self.api.reset_url)

    def test_reset_swallows_rest_failure(self):
        import requests

        patch.object(self.api, "blank_display").start()
        patch.object(self.api, "flush").start()
        put = patch.object(self.api.session, "put").start()
        put.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.api.reset()  # shutdown path — must not raise


class _RestAnswerTestCase(unittest.TestCase):
    """An Ultimate64API whose every REST GET answers what `_answer` sets."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.get = patch.object(self.api.session, "get").start()
        self.addCleanup(patch.stopall)

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.get.return_value.status_code = status
        self.get.return_value.content = body


class RouteProbeTest(_RestAnswerTestCase):
    """The shared probe for firmware routes 3.15 added: which answers mean
    the route is there, that each path is asked once per connection, and
    that whatever cannot be classified fails closed and is not cached."""

    def test_classification(self):
        cases = [
            (200, b"\x00" * 2000, "present"),
            (404, b'{ "errors" : [ "Menu screen unavailable." ] }', "present"),
            (501, b'{"errors": ["needs Ultimate 64-class hardware"]}', "unsupported"),
            (404, b"", "absent"),
            (404, b"  \n", "absent"),
            (404, b'{"errors": []}', "unknown"),
            (404, b"<html>not found</html>", "unknown"),
            (500, b"", "unknown"),
        ]
        for status, body, expected in cases:
            with self.subTest(status=status, body=body):
                self.assertEqual(api.classify_route_answer(status, body), expected)

    def test_body_too_deep_to_parse_is_unknown(self):
        self.assertEqual(api.classify_route_answer(404, TOO_DEEP_JSON), "unknown")

    def test_present_route_is_asked_once(self):
        self._answer(200)
        self.assertTrue(self.api.probe_route("/v1/machine:input", "input"))
        self.assertTrue(self.api.probe_route("/v1/machine:input", "input"))
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args[0], "http://example.invalid/v1/machine:input")

    def test_absent_route_says_what_was_skipped_once(self):
        self._answer(404)
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self.assertFalse(self.api.probe_route("/v1/machine:menu_screen", "menu check"))
            self.assertFalse(self.api.probe_route("/v1/machine:menu_screen", "menu check"))
        self.assertEqual(len(cm.records), 1)
        self.assertEqual(cm.records[0].levelname, "INFO")
        self.assertIn("menu check skipped", cm.records[0].getMessage())
        self.get.assert_called_once()

    def test_unsupported_route_is_not_present(self):
        self._answer(501, b'{"errors": ["no"]}')
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self.assertFalse(self.api.probe_route("/v1/machine:input", "input"))
        self.assertIn("HTTP 501", cm.records[0].getMessage())

    def test_unclassifiable_answer_warns_and_is_asked_again(self):
        self._answer(500)
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.assertFalse(self.api.probe_route("/v1/machine:input", "input"))
        self._answer(200)
        self.assertTrue(self.api.probe_route("/v1/machine:input", "input"))
        self.assertEqual(self.get.call_count, 2)

    def test_transport_failure_warns_and_is_asked_again(self):
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING") as cm:
            self.assertFalse(self.api.probe_route("/v1/machine:input", "input"))
        self.assertIn("input skipped", cm.records[0].getMessage())
        self.get.side_effect = None
        self._answer(200)
        self.assertTrue(self.api.probe_route("/v1/machine:input", "input"))


def _real_response(status: int, body: bytes) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = body
    r.encoding = "utf-8"
    r.url = "http://example.invalid/"
    return r


class DeeplyNestedBodyTest(unittest.TestCase):
    """A device answering with JSON nested too deeply to decode reaches each
    REST reader's documented failure path, never its caller as a
    RecursionError."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.get = patch.object(
            self.api.session, "get", return_value=_real_response(200, TOO_DEEP_JSON)
        ).start()
        self.post = patch.object(
            self.api.session, "post", return_value=_real_response(200, TOO_DEEP_JSON)
        ).start()
        self.addCleanup(patch.stopall)

    def test_get_config_category_raises_a_request_and_value_error(self):
        with self.assertRaises(requests.RequestException) as cm:
            self.api.get_config_category("Audio Mixer")
        self.assertIsInstance(cm.exception, ValueError)

    def test_get_config_category_404_is_the_missing_route(self):
        self.get.return_value = _real_response(404, TOO_DEEP_JSON)
        with self.assertRaises(requests.HTTPError):
            self.api.get_config_category("Audio Mixer")

    def test_get_device_info_raises_a_request_error(self):
        with self.assertRaises(requests.RequestException):
            self.api.get_device_info()

    def test_describe_device_is_empty(self):
        with self.assertLogs("c64cast.hw.api", "DEBUG") as cm:
            self.assertEqual(self.api.describe_device(), "")
        self.assertIn("device identity read failed", cm.output[0])

    def test_get_config_categories_raises_a_request_error(self):
        with self.assertRaises(requests.RequestException):
            self.api.get_config_categories()

    def test_refine_capabilities_keeps_optimism(self):
        before = self.api.profile
        with self.assertLogs("c64cast.hw.api", "DEBUG") as cm:
            self.api.refine_capabilities()
        self.assertIn("/v1/configs unreadable", "\n".join(cm.output))
        self.assertEqual(self.api.profile.supports_sid_config, before.supports_sid_config)

    def test_input_state_is_none(self):
        with self.assertLogs("c64cast.hw.api", "DEBUG"):
            self.assertIsNone(self.api.input_state())

    def test_send_input_is_an_empty_state(self):
        from c64cast.hw import machine_input as mi

        self.api.profile = replace(self.api.profile, supports_rest_input=True)
        self.assertEqual(self.api.send_input([mi.RELEASE_ALL]), {})


class MenuScreenTest(_RestAnswerTestCase):
    """read_menu_screen: decoded while the menu is open, None while it is
    closed or unreadable, and refine_capabilities grants the flag only when
    the route answers."""

    def test_open_menu_is_decoded(self):
        self._answer(200, b"A" + b" " * 999 + b"\x01" * 1000)
        screen = self.api.read_menu_screen()
        assert screen is not None
        self.assertEqual(screen.lines[0][0], "A")
        self.assertTrue(self.get.call_args.args[0].endswith("/v1/machine:menu_screen"))

    def test_closed_menu_is_none(self):
        self._answer(404, b'{ "errors" : [ "Menu screen unavailable." ] }')
        with self.assertNoLogs("c64cast.hw.api", level="WARNING"):
            self.assertIsNone(self.api.read_menu_screen())

    def test_unexpected_status_warns_and_is_none(self):
        for status, body in ((500, b""), (404, b""), (403, b"<html>no</html>")):
            with self.subTest(status=status, body=body):
                self._answer(status, body)
                with self.assertLogs("c64cast.hw.api", level="WARNING") as cm:
                    self.assertIsNone(self.api.read_menu_screen())
                self.assertIn(f"HTTP {status}", cm.output[0])

    def test_wrong_size_payload_warns_and_is_none(self):
        self._answer(200, b"short")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.assertIsNone(self.api.read_menu_screen())

    def test_transport_failure_is_none(self):
        import requests

        self.get.side_effect = requests.ConnectionError("down")
        self.assertIsNone(self.api.read_menu_screen())

    def test_refine_grants_the_flag_on_firmware_with_the_route(self):
        self._answer(404, b'{"errors": ["Menu screen unavailable."]}')
        self.api._refine_route_capabilities()
        self.assertTrue(self.api.profile.supports_menu_screen)

    def test_refine_leaves_the_flag_off_without_the_route(self):
        self._answer(404, b"")
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self.api._refine_route_capabilities()
        self.assertFalse(self.api.profile.supports_menu_screen)
        self.assertIn("menu-open check skipped", cm.output[0])


class SendInputTest(unittest.TestCase):
    """send_input: validated and split before anything is sent, posted as
    JSON, and a refusal or transport failure is a None and a WARNING rather
    than a raise."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.api.profile = replace(self.api.profile, supports_rest_input=True)
        self.post = patch.object(self.api.session, "post").start()
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"keyboard": {"inputs": []}}
        self.addCleanup(patch.stopall)

    def test_posts_json_and_returns_the_state(self):
        import json

        from c64cast.hw import machine_input as mi

        state = self.api.send_input([mi.joystick_event(2, "press", ["fire"])])
        self.assertEqual(state, {"keyboard": {"inputs": []}})
        call = self.post.call_args
        self.assertTrue(call.args[0].endswith("/v1/machine:input"))
        self.assertEqual(call.kwargs["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(call.kwargs["data"])["events"][0]["transition"], "press")

    def test_65_events_go_out_as_two_requests(self):
        from c64cast.hw import machine_input as mi

        self.api.send_input(mi.text_to_events("A" * 65))
        self.assertEqual(self.post.call_count, 2)

    def test_invalid_event_raises_before_anything_is_sent(self):
        from c64cast.hw import machine_input as mi

        with self.assertRaises(ValueError):
            self.api.send_input([mi.keyboard_event("press", ["restore"])])
        self.post.assert_not_called()

    def test_501_revokes_the_capability(self):
        from c64cast.hw import machine_input as mi

        self.post.return_value.status_code = 501
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.assertIsNone(self.api.send_input([mi.RELEASE_ALL]))
        self.assertFalse(self.api.profile.supports_rest_input)

    def test_400_warns_and_keeps_the_capability(self):
        from c64cast.hw import machine_input as mi

        self.post.return_value.status_code = 400
        self.post.return_value.text = '{"errors": ["events[0]: nope"]}'
        with self.assertLogs("c64cast.hw.api", level="WARNING") as cm:
            self.assertIsNone(self.api.send_input([mi.RELEASE_ALL]))
        self.assertIn("events[0]: nope", cm.output[0])
        self.assertTrue(self.api.profile.supports_rest_input)

    def test_transport_failure_is_none(self):
        import requests

        from c64cast.hw import machine_input as mi

        self.post.side_effect = requests.ConnectionError("down")
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.assertIsNone(self.api.send_input([mi.RELEASE_ALL]))

    def test_refine_grants_the_flag_from_the_probe(self):
        get = patch.object(self.api.session, "get").start()
        self.api.profile = replace(self.api.profile, supports_rest_input=False)
        get.return_value.status_code = 200
        self.api._refine_route_capabilities()
        self.assertTrue(self.api.profile.supports_rest_input)

    def test_refine_grants_the_mouse_when_the_input_state_has_one(self):
        get = patch.object(self.api.session, "get").start()
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "mouse": {"attached": False, "inputs": [], "pending": 0},
            "errors": [],
        }
        self.api._refine_route_capabilities()
        self.assertTrue(self.api.profile.supports_rest_mouse)

    def test_refine_leaves_the_mouse_off_with_one_line_when_the_state_has_none(self):
        get = patch.object(self.api.session, "get").start()
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"keyboard": {"inputs": []}, "errors": []}
        self.api.profile = replace(self.api.profile, supports_rest_mouse=True)
        with self.assertLogs("c64cast.hw.api", level="INFO") as cm:
            self.api._refine_route_capabilities()
        self.assertFalse(self.api.profile.supports_rest_mouse)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("no mouse", cm.output[0])

    def test_refine_asks_for_no_mouse_without_the_input_route(self):
        get = patch.object(self.api.session, "get").start()
        get.return_value.status_code = 404
        get.return_value.content = b""
        with self.assertLogs("c64cast.hw.api", level="INFO"):
            self.api._refine_route_capabilities()
        self.assertFalse(self.api.profile.supports_rest_mouse)
        self.assertEqual(get.call_count, 2)

    def test_refine_revokes_the_flag_when_the_route_is_absent_or_unsupported(self):
        for status in (404, 501):
            with self.subTest(status=status):
                api = Ultimate64API("http://example.invalid")
                api.profile = replace(api.profile, supports_rest_input=True)
                with patch.object(api.session, "get") as get:
                    get.return_value.status_code = status
                    get.return_value.content = b""
                    with self.assertLogs("c64cast.hw.api", level="INFO"):
                        api._refine_route_capabilities()
                self.assertFalse(api.profile.supports_rest_input)

    def test_200_with_an_unreadable_body_is_an_empty_state(self):
        from c64cast.hw import machine_input as mi

        self.post.return_value.json.side_effect = ValueError("not json")
        self.assertEqual(self.api.send_input([mi.RELEASE_ALL]), {})

    def test_later_body_failing_leaves_the_earlier_one_sent(self):
        from c64cast.hw import machine_input as mi

        ok = MagicMock(status_code=200)
        ok.json.return_value = {}
        bad = MagicMock(status_code=400, text="nope")
        self.post.side_effect = [ok, bad]
        with self.assertLogs("c64cast.hw.api", level="WARNING"):
            self.assertIsNone(self.api.send_input(mi.text_to_events("A" * 65)))
        self.assertEqual(self.post.call_count, 2)

    def test_refusal_body_cannot_forge_a_log_line(self):
        from c64cast.hw import machine_input as mi

        self.post.return_value = MagicMock(
            status_code=500, text="busy\r\nERROR:c64cast:forged\x1b[2J"
        )
        with self.assertLogs("c64cast.hw.api", level="WARNING") as logs:
            self.assertIsNone(self.api.send_input([mi.RELEASE_ALL]))
        message = logs.records[0].getMessage()
        self.assertIn("busyERROR:c64cast:forged[2J", message)
        self.assertNotIn("\n", message)
        self.assertNotIn("\x1b", message)

    def test_input_state_returns_the_reported_state(self):
        get = patch.object(self.api.session, "get").start()
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"keyboard": {"inputs": ["a"]}}
        self.assertEqual(self.api.input_state(), {"keyboard": {"inputs": ["a"]}})
        self.assertTrue(get.call_args.args[0].endswith("/v1/machine:input"))

    def test_input_state_is_none_when_unreadable(self):
        import requests

        get = patch.object(self.api.session, "get").start()
        get.side_effect = requests.ConnectionError("down")
        self.assertIsNone(self.api.input_state())
        get.side_effect = None
        get.return_value.raise_for_status.side_effect = requests.HTTPError("501")
        self.assertIsNone(self.api.input_state())
        get.return_value.raise_for_status.side_effect = None
        get.return_value.json.return_value = ["not", "a", "dict"]
        self.assertIsNone(self.api.input_state())
        get.return_value.json.side_effect = ValueError("not json")
        self.assertIsNone(self.api.input_state())


class DumpCharRomTest(unittest.TestCase):
    """The shared dump orchestration on the Ultimate: upload the stub, SYS it
    via DMARUN, wait for the completion flag, read the landing zone back.

    The flag poll is the part worth pinning — without it the read races the
    ~45 ms on-C64 copy, and the kick returning tells us nothing about whether
    `SYS` has finished."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.writes: list[tuple[int, bytes]] = []
        self.api._emit = lambda addr, payload: self.writes.append((addr, bytes(payload)))  # type: ignore[method-assign]
        patch.object(self.api, "flush").start()
        patch.object(self.api, "_flush_failure", return_value=None).start()
        patch.object(self.api, "run_basic_clear_loop").start()
        self.kicks: list[bytes] = []
        patch.object(
            self.api.socket_dma,
            "dmarun",
            side_effect=lambda prg, *, timeout: self.kicks.append(bytes(prg)),
        ).start()
        self.rom = bytes(range(256)) * 16  # 4096 bytes; content is irrelevant here
        # Flag reads answer "not yet" twice, then done — proving the poll loop.
        self.flag_reads = 0

        def _fake_read(address, length, timeout=1.0):
            if length == 1:
                self.flag_reads += 1
                return b"\xff" if self.flag_reads > 2 else b"\x00"
            return self.rom

        patch.object(self.api, "read_memory", side_effect=_fake_read).start()
        # Bind over the module's own `time` name, never an attribute of the stdlib
        # module — see _fakes.FakeTime. The whole deadline costs no wall time.
        patch("c64cast.hw.api.time", SleepDrivenClock()).start()

    def tearDown(self):
        patch.stopall()
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def test_uploads_the_stub_and_sys_es_it(self):
        self.api.dump_char_rom()
        stub_writes = [w for w in self.writes if w[0] == CHAR_ROM_DUMP_STUB_ADDR]
        self.assertEqual(len(stub_writes), 1)
        self.assertEqual(stub_writes[0][1], build_char_rom_dump_stub(irq_exit=False))
        # The kick is a `10 SYS <stub addr>` PRG run over DMARUN.
        self.assertEqual(self.kicks, [_build_basic_sys_stub(CHAR_ROM_DUMP_STUB_ADDR)])

    def test_waits_for_the_completion_flag_before_reading(self):
        self.assertEqual(self.api.dump_char_rom(), self.rom)
        self.assertEqual(self.flag_reads, 3, "must poll until the stub signals")

    def test_restores_the_clear_loop_the_kick_reset(self):
        self.api.dump_char_rom()
        self.api.run_basic_clear_loop.assert_called_once()  # type: ignore[attr-defined]

    def test_clear_loop_is_restored_even_when_the_dump_fails(self):
        patch.object(self.api, "read_memory", return_value=None).start()
        with self.assertRaises(RuntimeError):
            self.api.dump_char_rom()
        self.api.run_basic_clear_loop.assert_called_once()  # type: ignore[attr-defined]

    def test_a_stub_that_never_signals_raises(self):
        patch.object(self.api, "read_memory", return_value=b"\x00").start()
        with self.assertRaises(RuntimeError) as ctx:
            self.api.dump_char_rom()
        self.assertIn("never signaled", str(ctx.exception))

    def test_a_short_read_back_raises(self):
        def _short(address, length, timeout=1.0):
            return b"\xff" if length == 1 else b"\x00" * 100

        patch.object(self.api, "read_memory", side_effect=_short).start()
        with self.assertRaises(RuntimeError) as ctx:
            self.api.dump_char_rom()
        self.assertIn("100", str(ctx.exception))

    def test_refused_without_read_support(self):
        self.api.profile = replace(self.api.profile, supports_read=False)
        with self.assertRaises(BackendCapabilityError):
            self.api.dump_char_rom()

    def test_flush_failure_aborts_before_the_kick(self):
        # The kick resets the C64; it must not fire past a flush that could not
        # confirm the stub upload landed.
        patch.object(self.api, "_flush_failure", return_value=OSError("scripted")).start()
        with self.assertRaises(RuntimeError):
            self.api.dump_char_rom()
        self.assertEqual(self.kicks, [])


class OpenVideoStreamTest(unittest.TestCase):
    """open_video_stream's two refusal branches: a device profile without
    the capability, and a base_url pyright can't extract a host from."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")

    def tearDown(self):
        patch.stopall()
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def test_refused_without_video_stream_support(self):
        self.api.profile = replace(self.api.profile, supports_video_stream=False)
        with self.assertRaisesRegex(BackendCapabilityError, "VIC of its own"):
            self.api.open_video_stream()

    def test_refused_without_a_hostname_in_base_url(self):
        self.api.profile = replace(self.api.profile, supports_video_stream=True)
        self.api.base_url = "not-a-url"
        with self.assertRaisesRegex(BackendCapabilityError, "no host"):
            self.api.open_video_stream()

    def test_supported_profile_and_url_return_a_receiver(self):
        from c64cast.hw.vic_stream import VicStreamReceiver

        self.api.profile = replace(self.api.profile, supports_video_stream=True)
        self.assertIsInstance(self.api.open_video_stream(), VicStreamReceiver)

    def test_stopping_the_stream_asks_the_machine_whatever_this_host_believes(self):
        """Unconditional on purpose: #419 was the case where this process had
        already retired its receiver while the machine went on sending."""
        self.api.profile = replace(self.api.profile, supports_video_stream=True)
        with patch.object(self.api.socket_dma, "vicstream_off") as off:
            self.api.stop_video_stream()
        off.assert_called_once_with()

    def test_stopping_the_stream_is_silent_on_a_machine_without_one(self):
        """The one caller is a teardown step, so a refusal here would log an
        error on every run of a backend that has no VIC of its own."""
        self.api.profile = replace(self.api.profile, supports_video_stream=False)
        with patch.object(self.api.socket_dma, "vicstream_off") as off:
            self.api.stop_video_stream()
        off.assert_not_called()


class DebugRegisterTest(unittest.TestCase):
    """Only a device the connect-time probe reads as an Ultimate 64 is read
    over socket DMA 0xFF76: an Ultimate II+ never answers it, so each read
    there would wait out the link's whole reply timeout."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        self.get = patch.object(self.api.session, "get").start()
        self.get.return_value.raise_for_status.return_value = None
        self.get.return_value.status_code = 200
        self.addCleanup(patch.stopall)

    def _refine_with(self, categories: list[str]) -> None:
        self.get.return_value.json.return_value = {"categories": categories, "errors": []}
        with quiet_logging():
            self.api.refine_capabilities()

    def test_an_unprobed_device_is_never_read(self):
        with (
            patch.object(self.api.socket_dma, "read_debug_register") as read,
            self.assertRaises(BackendCapabilityError),
        ):
            self.api.read_debug_register()
        read.assert_not_called()

    def test_an_ultimate_64_is_granted_the_read(self):
        self._refine_with([SYSTEM_MODE_CATEGORY, *_U64_CATEGORIES])
        with patch.object(self.api.socket_dma, "read_debug_register", return_value=0x95):
            self.assertEqual(self.api.read_debug_register(), 0x95)

    def test_an_ultimate_ii_plus_is_not(self):
        self._refine_with(_U2PLUS_CATEGORIES)
        self.assertFalse(self.api.profile.supports_debug_register)


class ParsePsidEdgeCaseTest(unittest.TestCase):
    """Malformed PSID headers parse_psid_for_player must reject with a
    ValueError rather than crash on."""

    def test_load_addr_zero_with_no_room_for_the_inline_header_raises(self):
        # load_addr=0 means the real load address is the payload's first 2 bytes
        # (PSID v1+). Fewer than 2 payload bytes used to raise a bare IndexError.
        sid = bytearray(make_psid(load=0x1000))
        sid[8:10] = (0).to_bytes(2, "big")  # load_addr = 0
        data_offset = int.from_bytes(sid[6:8], "big")
        truncated = bytes(sid[: data_offset + 1])  # exactly 1 payload byte
        with self.assertRaisesRegex(ValueError, "no room"):
            parse_psid_for_player(truncated)


class ParsedPsidTimingTest(unittest.TestCase):
    """parse_psid_for_player decodes the two header fields the PLAY-rate lock
    depends on: the clock flag and the per-subtune speed word."""

    def test_clock_flag_round_trips(self):
        from c64cast.hw.api import parse_psid_for_player

        for label in ("PAL", "NTSC", "PAL+NTSC"):
            parsed = parse_psid_for_player(make_psid(clock=label))
            self.assertEqual(parsed.clock, label)
        # No clock bits set at all is the header's "unknown", not None.
        self.assertEqual(parse_psid_for_player(make_psid()).clock, "?")

    def test_clock_table_matches_the_sid_module(self):
        # hw must not import sid, so the table is duplicated. Pin them together.
        from c64cast.hw.api import _PSID_CLOCK_TABLE
        from c64cast.sid.sid_host_emu import _CLOCK_TABLE

        self.assertEqual(_PSID_CLOCK_TABLE, _CLOCK_TABLE)

    def test_speed_word_is_per_subtune(self):
        from c64cast.hw.api import parse_psid_for_player

        # Subtunes 1 and 3 CIA-timed (bits 0 and 2), 2 and 4 vsync.
        sid = make_psid(num_songs=4, speed=0b0101)
        for song, vsync in ((1, False), (2, True), (3, False), (4, True)):
            parsed = parse_psid_for_player(sid, song=song)
            self.assertIs(parsed.song_is_vsync(), vsync, f"song {song}")

    def test_songs_past_32_reuse_the_top_bit(self):
        from c64cast.hw.api import parse_psid_for_player

        parsed = parse_psid_for_player(make_psid(num_songs=40, speed=1 << 31), song=40)
        self.assertFalse(parsed.song_is_vsync())

    def test_speed_defaults_to_all_vsync(self):
        from c64cast.hw.api import parse_psid_for_player

        self.assertTrue(parse_psid_for_player(make_psid()).song_is_vsync())


class SidPlayRateTest(unittest.TestCase):
    """The PLAY-rate lock: a vsync tune's PLAY rides the kernal jiffy IRQ,
    which is ~60 Hz on BOTH standards — so a PAL tune runs ~19.7% fast unless
    CIA #1 Timer A is reprogrammed. `_apply_play_rate` does that, after INIT
    (the Ultimate's run_prg kick soft-resets and the KERNAL reloads the latch,
    so a pre-kick write would not survive)."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.api = Ultimate64API("http://example.invalid")
        patch.object(self.api, "flush").start()
        self.writes: list[tuple[str, str]] = []
        patch.object(
            self.api,
            "write_memory",
            side_effect=lambda a, d: self.writes.append((a, d)),
        ).start()

    def tearDown(self):
        patch.stopall()
        with patch.object(self.api.socket_dma, "close"):
            self.api.close()

    def _load(
        self,
        *,
        clock: str | None = None,
        speed: int = 0,
        play_rate: str | float | None = "auto",
        system: str = "NTSC",
        song: int = 1,
    ):
        from c64cast.hw.api import parse_psid_for_player

        self.api.profile = replace(self.api.profile, system=system)
        sid = make_psid(clock=clock, speed=speed, num_songs=4)
        self.api._sid_parsed = parse_psid_for_player(sid, song=song)
        self.api._sid_play_rate = play_rate

    # A sampled latch that says "the kernal default is still in place" — i.e.
    # INIT did not reprogram Timer A. The sample is the max of 8 reads of a
    # free-running down-counter, so it sits somewhat below the true latch.
    def _kernal_sample(self, system="NTSC"):
        return int(kernal_cia1_latch(system) * 0.97)

    def test_pal_vsync_tune_is_retuned_to_the_pal_frame_rate(self):
        self._load(clock="PAL")
        rate = self.api._apply_play_rate(self._kernal_sample())
        assert rate is not None
        self.assertAlmostEqual(rate, frame_rate("PAL"), places=1)
        # Latch computed against the MACHINE's clock (NTSC here), for the
        # TUNE's rate — that is what makes tempo right on either machine.
        self.assertEqual(
            self.writes, [("DC04", _latch_hex(cia1_latch_for_rate(frame_rate("PAL"), "NTSC")))]
        )

    def test_pal_tune_on_a_pal_machine_uses_the_pal_clock(self):
        self._load(clock="PAL", system="PAL")
        self.api._apply_play_rate(self._kernal_sample("PAL"))
        self.assertEqual(
            self.writes, [("DC04", _latch_hex(cia1_latch_for_rate(frame_rate("PAL"), "PAL")))]
        )

    def test_ntsc_tune_on_an_ntsc_machine_is_a_near_noop(self):
        self._load(clock="NTSC")
        rate = self.api._apply_play_rate(self._kernal_sample())
        assert rate is not None
        self.assertAlmostEqual(rate, frame_rate("NTSC"), places=1)

    def test_cia_timed_subtune_is_never_touched(self):
        self._load(clock="PAL", speed=0b0001, song=1)
        self.assertIsNone(self.api._apply_play_rate(self._kernal_sample()))
        self.assertEqual(self.writes, [])

    def test_off_leaves_the_kernal_rate_alone(self):
        self._load(clock="PAL", play_rate="off")
        self.assertIsNone(self.api._apply_play_rate(self._kernal_sample()))
        self.assertEqual(self.writes, [])

    def test_none_leaves_the_kernal_rate_alone(self):
        self._load(clock="PAL", play_rate=None)
        self.assertIsNone(self.api._apply_play_rate(self._kernal_sample()))
        self.assertEqual(self.writes, [])

    def test_an_explicit_rate_pins_every_vsync_tune(self):
        self._load(clock="PAL", play_rate=59.826)
        rate = self.api._apply_play_rate(self._kernal_sample())
        assert rate is not None
        self.assertAlmostEqual(rate, 59.826, places=1)

    def test_an_ambiguous_clock_flag_gets_no_opinion(self):
        for label in ("PAL+NTSC", "?", None):
            with self.subTest(clock=label):
                self._load(clock=label)
                self.assertIsNone(self.api._apply_play_rate(self._kernal_sample()))

    def test_a_multispeed_latch_overrides_a_lying_vsync_flag(self):
        # Flagged vsync, but INIT left Timer A at half the kernal latch — a 2x
        # multispeed. Trust the machine over the metadata.
        self._load(clock="PAL")
        sampled = kernal_cia1_latch("NTSC") // 2
        self.assertIsNone(self.api._apply_play_rate(sampled))
        self.assertEqual(self.writes, [])

    def test_a_failed_write_degrades_instead_of_raising(self):
        self._load(clock="PAL")
        with (
            patch.object(self.api, "write_memory", side_effect=RuntimeError("boom")),
            self.assertLogs("c64cast.hw.api", level="WARNING") as cm,
        ):
            self.assertIsNone(self.api._apply_play_rate(self._kernal_sample()))
        self.assertIn("could not set the PLAY rate", cm.records[0].getMessage())

    def test_teardown_writes_the_latch_back_once_per_launch(self):
        self.api.restore_kernal_play_rate()
        self.assertEqual(self.writes, [])
        with patch.object(self.api, "_launch_sid_player", return_value=False):
            self.api.run_sid_player(make_psid())
        self.assertEqual(self.writes, [])
        self.api.restore_kernal_play_rate()
        self.assertEqual(self.writes, [("DC04", _latch_hex(kernal_cia1_latch("NTSC")))])
        # Idempotent: a second teardown writes nothing more.
        self.writes.clear()
        self.api.restore_kernal_play_rate()
        self.assertEqual(self.writes, [])

    def test_vsync_rate_defaults_to_the_kernal_jiffy_not_the_frame_rate(self):
        # The bug this whole feature exists for: PLAY is NOT once per frame.
        self.api.profile = replace(self.api.profile, system="PAL")
        self.assertAlmostEqual(self.api.sid_vsync_play_rate_hz(), 60.0, places=1)
        self.assertNotAlmostEqual(self.api.sid_vsync_play_rate_hz(), frame_rate("PAL"), places=1)

    def test_a_tune_left_on_the_jiffy_reports_the_jiffy_rate_not_the_sample(self):
        # The sample is the most of 16 reads of a down-counter: about 6% short
        # of the latch on average, so a rate read off it runs the scope fast.
        self._load(clock=None)
        self.api._sid_player_layout = _DEFAULT_PLAYER_LAYOUT
        sample = int(kernal_cia1_latch("NTSC") * 0.94)
        with (
            patch.object(self.api, "read_memory", return_value=sample.to_bytes(2, "little")),
            patch.object(api, "time", FakeTime(sleep=None)),
        ):
            self.api._tune_play_divider()
        self.assertAlmostEqual(self.api.sid_vsync_play_rate_hz(), 60.0, places=1)

    def _started_after_a_half_second_retune(self) -> float | None:
        clock = [100.0]
        self.api._sid_player_layout = _DEFAULT_PLAYER_LAYOUT

        def half_a_second(_s):
            clock[0] += 0.5

        with (
            patch.object(
                self.api,
                "read_memory",
                return_value=self._kernal_sample().to_bytes(2, "little"),
            ),
            patch.object(api, "time", FakeTime(time=lambda: clock[0], sleep=half_a_second)),
        ):
            self.api._start_sid_clock()
        return self.api.sid_audio_start_time()

    def test_the_calls_made_before_the_retune_count_in_the_tunes_clock(self):
        self._load(clock="PAL")
        started = self._started_after_a_half_second_retune()
        assert started is not None
        calls_made = 0.5 * 60.0
        calls_counted = (100.5 - started) * self.api.sid_vsync_play_rate_hz()
        self.assertAlmostEqual(calls_counted, calls_made, places=1)

    def test_a_tune_left_on_the_jiffy_starts_when_it_was_kicked(self):
        self._load(clock=None)
        self.assertEqual(self._started_after_a_half_second_retune(), 100.0)


def _latch_hex(latch: int) -> str:
    """The write_memory payload for a CIA #1 Timer A latch (lo byte, hi byte)."""
    return f"{latch & 0xFF:02X}{(latch >> 8) & 0xFF:02X}"


_SECRET = "s3cret-pw"


class _RecordingHandler(BaseHTTPRequestHandler):
    """Answers like the firmware's password check: an API route (`/v1/...`)
    is 403 unless ``X-Password`` matches the server's password, and the web
    root is never checked. `/hop` redirects to whatever `redirect_to` holds."""

    server: _RecordingServer

    def do_GET(self) -> None:
        self.server.seen.append((self.path, self.headers.get("X-Password")))
        if self.path == "/hop":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        guarded = self.path.startswith("/v1/")
        wanted = self.server.password
        if guarded and wanted and self.headers.get("X-Password") != wanted:
            body = b'{"errors":["Forbidden."]}'
            self.send_response(403)
        else:
            body = b'{"version":"0.1","errors":[]}'
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


class _RecordingServer(ThreadingHTTPServer):
    def __init__(self, password: str) -> None:
        super().__init__(("127.0.0.1", 0), _RecordingHandler)
        self.password = password
        self.redirect_to = ""
        self.seen: list[tuple[str, str | None]] = []


class RestPasswordTest(unittest.TestCase):
    """The network password reaches every REST call as ``X-Password``, the
    probe turns the firmware's 403 into a password diagnostic, and the
    password never appears in a log record or an exception message."""

    def setUp(self):
        patcher = patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        self.server = _RecordingServer(_SECRET)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"

    def _api(self, password: str | None) -> Ultimate64API:
        u64 = Ultimate64API(self.url, dma_password=password)
        self.addCleanup(u64.session.close)
        return u64

    def test_every_rest_call_carries_the_configured_password(self):
        u64 = self._api(_SECRET)
        with self.assertLogs(level="DEBUG") as logs:
            self.assertEqual(u64.probe(), "HTTP 200")
            u64.read_memory(0x0400, 1)
        self.assertEqual([header for _, header in self.server.seen], [_SECRET, _SECRET, _SECRET])
        # urllib3 logs each request at DEBUG; none of it may carry the secret.
        self.assertTrue(any("urllib3" in r.name for r in logs.records))
        for record in logs.records:
            self.assertNotIn(_SECRET, record.getMessage())

    def test_route_probe_carries_the_configured_password(self):
        u64 = self._api(_SECRET)
        self.assertTrue(u64.probe_route(U64_API.MENU_SCREEN, "menu-open check"))
        self.assertEqual(self.server.seen, [(U64_API.MENU_SCREEN, _SECRET)])

    def test_no_header_without_a_configured_password(self):
        self.server.password = ""
        u64 = self._api(None)
        self.assertEqual(u64.probe(), "HTTP 200")
        self.assertNotIn(api.PASSWORD_HEADER, u64.session.headers)
        self.assertEqual([header for _, header in self.server.seen], [None, None])

    def test_probe_names_the_missing_password(self):
        u64 = self._api(None)
        with self.assertRaises(api.RestAuthError) as caught:
            u64.probe()
        self.assertIn("none is configured", str(caught.exception))
        self.assertIn("C64CAST_DMA_PASSWORD", str(caught.exception))

    def test_probe_names_the_wrong_password_without_echoing_it(self):
        wrong = "not-the-pw"
        u64 = self._api(wrong)
        with self.assertRaises(api.RestAuthError) as caught:
            u64.probe()
        self.assertIn("refused the configured network password", str(caught.exception))
        self.assertNotIn(wrong, str(caught.exception))

    def test_cross_host_redirect_drops_the_password(self):
        # 127.0.0.1 and localhost are one server but two hosts to `requests`.
        port = self.server.server_address[1]
        self.server.redirect_to = f"http://localhost:{port}/v1/version"
        u64 = self._api(_SECRET)
        u64.session.get(f"{self.url}/hop", timeout=2.0)
        self.assertEqual(self.server.seen, [("/hop", _SECRET), ("/v1/version", None)])

    def test_an_environment_proxy_never_sees_the_password(self):
        proxy = _RecordingServer("")
        thread = threading.Thread(
            target=proxy.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        proxy_host, proxy_port = proxy.server_address[:2]
        proxy_url = f"http://{proxy_host}:{proxy_port}"
        env = {"HTTP_PROXY": proxy_url, "http_proxy": proxy_url, "NO_PROXY": "", "no_proxy": ""}
        with patch.dict("os.environ", env):
            u64 = self._api(_SECRET)
            self.assertEqual(
                u64.session.get(f"{self.url}/v1/version", timeout=2.0).status_code, 200
            )
        self.assertEqual(proxy.seen, [])
        self.assertEqual(self.server.seen, [("/v1/version", _SECRET)])

    def test_same_host_redirect_keeps_the_password(self):
        self.server.redirect_to = f"{self.url}/v1/version"
        u64 = self._api(_SECRET)
        r = u64.session.get(f"{self.url}/hop", timeout=2.0)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.server.seen, [("/hop", _SECRET), ("/v1/version", _SECRET)])


class PasswordHeaderValueTest(unittest.TestCase):
    def test_encodes_as_utf8_like_the_dma_authenticate(self):
        self.assertEqual(api.password_header_value("pässword"), "pässword".encode())

    def test_accepts_non_ascii_whitespace_at_the_edges(self):
        # HTTP strips only spaces and tabs from a field value; a no-break space
        # is an ordinary octet sequence there, and the DMA socket carries it too.
        for password in (" pw", "pw　"):
            with self.subTest(password=password):
                self.assertEqual(api.password_header_value(password), password.encode())

    def test_rejects_what_a_header_cannot_carry_without_echoing_it(self):
        for password in ("pw\r\nX-Evil: 1", "pw\x00", " pw", "pw ", "pw\t"):
            with self.subTest(password=password):
                with self.assertRaises(api.InvalidPasswordError) as caught:
                    api.password_header_value(password)
                self.assertNotIn("pw", str(caught.exception).replace("password", ""))

    def test_rejects_a_password_that_is_not_utf8_without_echoing_it(self):
        # A non-UTF-8 byte in C64CAST_DMA_PASSWORD reaches os.environ as a
        # lone surrogate (surrogateescape on POSIX).
        with self.assertRaises(api.InvalidPasswordError) as caught:
            api.password_header_value("h\udce4nter2")
        message = str(caught.exception)
        self.assertNotIsInstance(caught.exception, UnicodeError)
        self.assertNotIn("\udce4", message)
        self.assertNotIn("position", message)
        self.assertNotIn("nter2", message)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_construction_fails_before_opening_the_dma_socket(self):
        with patch("c64cast.hw.socket_dma.SocketDMAClient.connect", autospec=True) as connect:
            with self.assertRaises(api.InvalidPasswordError):
                Ultimate64API("http://example.invalid", dma_password="pw\n")
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
