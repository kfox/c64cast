"""Tests for SidFileAudioSource — the composable AudioSource that plays a .sid
on the real chip, plus the sid_host_emu structural helpers it shares with
WaveformScene and the import-weight guard that keeps audio_source light."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from typing import cast
from unittest.mock import patch

from _child_process import run_bounded
from _fakes import FakeAPI, make_psid, quiet_logging

from c64cast.audio.audio_source import SidFileAudioSource
from c64cast.hw.backend import C64Backend
from c64cast.hw.c64 import BITMAP_REGION, MCM_CHARSET_REGION, SCREEN_REGION
from c64cast.scenes import music_features
from c64cast.sid.sid_host_emu import (
    _play_bank_for_footprints,
    _sid_payload_extent,
    payload_overlaps_display_ram,
    sid_play_preflight,
)


class _FakeMode:
    """Stand-in display mode, with what the SID source reads from one."""

    name = "fake"

    def __init__(self, is_bitmapped: bool):
        self.bank0_ram = (SCREEN_REGION, BITMAP_REGION) if is_bitmapped else (SCREEN_REGION,)


class SidHostEmuHelpersTest(unittest.TestCase):
    def test_payload_extent_basic(self):
        sid = make_psid(load=0x1000, payload=(0x60,) * 0x100)
        lo, hi = _sid_payload_extent(sid)
        self.assertEqual(lo, 0x1000)
        self.assertEqual(hi, 0x1000 + 0x100)

    def test_overlap_char_only_screen(self):
        # Reaches $2500: clear of $0400 and of mcm's $3000, but in the bitmap.
        sid = make_psid(load=0x1000, payload=(0x60,) * 0x1500)
        self.assertIsNone(payload_overlaps_display_ram(sid, (SCREEN_REGION, MCM_CHARSET_REGION)))
        self.assertEqual(
            payload_overlaps_display_ram(sid, (SCREEN_REGION, BITMAP_REGION)), BITMAP_REGION
        )

    def test_overlap_screen_region(self):
        # Load right at screen RAM ($0400) → conflicts on a char display too.
        sid = make_psid(load=0x0400, init=0x0400, play=0x0401, payload=(0x60, 0x60))
        self.assertEqual(payload_overlaps_display_ram(sid, (SCREEN_REGION,)), SCREEN_REGION)

    def test_high_load_clears_both(self):
        sid = make_psid(load=0x4000, init=0x4000, play=0x4001, payload=(0x60, 0x60))
        self.assertIsNone(payload_overlaps_display_ram(sid, (SCREEN_REGION, BITMAP_REGION)))

    def test_play_bank_intersection(self):
        # write_fp ∩ access_fp inside BASIC ROM → $36; disjoint → None.
        w = bytearray(0x10000)
        a = bytearray(0x10000)
        self.assertIsNone(_play_bank_for_footprints(w, a))
        w[0xB400] = 1
        a[0xB400] = 1
        self.assertEqual(_play_bank_for_footprints(w, a), 0x36)
        # A write outside the BASIC window doesn't trigger it.
        w2 = bytearray(0x10000)
        a2 = bytearray(0x10000)
        w2[0x1000] = 1
        a2[0x1000] = 1
        self.assertIsNone(_play_bank_for_footprints(w2, a2))

    def test_preflight_accepts_returning_play(self):
        sid = make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x60))
        self.assertIsNone(sid_play_preflight(sid), "a returning PLAY has nothing to report")

    def test_preflight_rejects_spinning_play(self):
        # play=$1001 JMP $1001 → caps every pass.
        sid = make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x4C, 0x01, 0x10))
        refusal = sid_play_preflight(sid)
        assert refusal is not None
        self.assertIn("spins on a raster/IRQ", refusal)

    def test_preflight_says_so_when_the_budget_ran_out_first(self):
        # The two refusals are different facts: "this tune spins" is a verdict
        # about the tune, "we ran out of analysis budget" is a verdict about us.
        from c64cast.sid.sid_host_emu import HostEmuBudget

        sid = make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x60))
        refusal = sid_play_preflight(sid, budget=HostEmuBudget(0.0))
        assert refusal is not None
        self.assertIn("could not be pre-flighted", refusal)
        self.assertNotIn("spins on a raster", refusal)


class SidFileAudioSourceTest(unittest.TestCase):
    def _write(self, sid_bytes: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(sid_bytes)
        self.addCleanup(os.remove, path)
        return path

    def _src(self, path, *, is_bitmapped=False, song=0, reactive=True, api=None):
        return SidFileAudioSource(
            cast(C64Backend, api or FakeAPI()),
            path,
            song=song,
            display_mode=cast("object", _FakeMode(is_bitmapped)),  # type: ignore[arg-type]
            reactive=reactive,
        )

    def test_wants_audio_lock_and_no_clock(self):
        path = self._write(make_psid())
        src = self._src(path)
        self.assertTrue(src.wants_audio_lock)
        self.assertIsNone(src.position_seconds())

    def test_char_display_accepts_low_load(self):
        # Typical $1000-load tune; char display reserves only $0400 → OK.
        path = self._write(make_psid(load=0x1000, payload=(0x60,) * 0x1500))
        src = self._src(path, is_bitmapped=False)  # must not raise
        self.assertEqual(src.song, 1)

    def test_song_out_of_range_rejected(self):
        import logging

        path = self._write(make_psid(num_songs=2))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        with self.assertRaisesRegex(ValueError, "out of range"):
            self._src(path, song=5)

    def test_bitmap_display_rejects_overlapping_payload(self):
        path = self._write(make_psid(load=0x1000, payload=(0x60,) * 0x1500))
        # The single-candidate skip logs a WARNING before the hard raise.
        with self.assertLogs("c64cast.audio.audio_source", level="WARNING"):
            with self.assertRaisesRegex(ValueError, "hires bitmap"):
                self._src(path, is_bitmapped=True)

    def test_a_screen_ram_conflict_advises_loading_above_the_bitmap(self):
        path = self._write(make_psid(load=0x0400, init=0x0400, play=0x0401, payload=(0x60, 0x60)))
        with self.assertLogs("c64cast.audio.audio_source", level="WARNING"):
            with self.assertRaisesRegex(ValueError, r"screen RAM.*loads above \$3F40"):
                self._src(path, is_bitmapped=True)

    def test_setup_runs_player_with_avoid_and_play_bank(self):
        path = self._write(make_psid(load=0x1000, payload=(0x60,) * 0x40))
        api = FakeAPI()
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            song=0,
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
        )
        self.addCleanup(src.teardown)
        src.setup()
        assert api.sid_played is not None
        # avoid is a 64 KB bitmap reserving screen RAM ($0400).
        avoid = api.sid_played_avoid
        assert avoid is not None
        self.assertEqual(len(avoid), 0x10000)
        self.assertTrue(all(avoid[0x0400 : 0x0400 + 1000]))
        # The other displays' memory too, so a mode change finds it free.
        self.assertTrue(all(avoid[0x2000 : 0x2000 + 8000]))

    def test_setup_bitmap_reserves_bitmap_region(self):
        # High-load SID so the bitmap display accepts it; avoid reserves $0400 and $2000.
        path = self._write(make_psid(load=0x4000, init=0x4000, play=0x4001, payload=(0x60, 0x60)))
        api = FakeAPI()
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            display_mode=cast("object", _FakeMode(True)),  # type: ignore[arg-type]
        )
        self.addCleanup(src.teardown)
        src.setup()
        avoid = api.sid_played_avoid
        assert avoid is not None
        self.assertTrue(all(avoid[0x2000 : 0x2000 + 8000]))

    def test_teardown_silences_in_order(self):
        path = self._write(make_psid())
        api = FakeAPI()
        # Vector restore MUST precede silence, or a PLAY tick rewrites the SID between
        # the volume-clear and the gate-clears.
        order: list[str] = []
        for name in ("restore_kernal_irq_vector", "silence_sid"):
            orig = getattr(api, name)

            def wrap(orig=orig, name=name):
                def _f(*a, **k):
                    order.append(name)
                    return orig(*a, **k)

                return _f

            setattr(api, name, wrap())
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
        )
        src.teardown()
        self.assertEqual(order, ["restore_kernal_irq_vector", "silence_sid"])

    def test_teardown_gives_the_kernal_its_timer_back(self):
        api = FakeAPI()
        src = SidFileAudioSource(
            cast(C64Backend, api),
            self._write(make_psid()),
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
        )
        src.teardown()
        self.assertIn("RESTORE_PLAY_RATE", api.regs)

    def test_teardown_zero_fills_extra_chips_before_config_restore(self):
        # A 2SID tune on the U2+ emulated-stereo-SID surface: $D420 must be zeroed
        # BEFORE the config restore re-points that side at its home base — a side moved
        # home mid-note keeps ringing, and a reset does not clear voice state (HW-verified).
        path = self._write(make_psid(second_sid_addr=0xD420))
        api = FakeAPI.u2plus()
        api.config_store["Audio Output Settings"] = {
            "SID Left": "Enabled",
            "SID Left Base": "Snoop $D400",
            "SID Right": "Enabled",
            "SID Right Base": "Snoop $D680",
            "Vol EmuSid1": " 0 dB",
            "Vol EmuSid2": " 0 dB",
            "Pan EmuSid1": "Center",
            "Pan EmuSid2": "Center",
        }
        orig_put = api.put_config_item

        def put_and_log(category, item, value, **kw):
            api.ops.append(("put_config_item", category, item, value))
            return orig_put(category, item, value, **kw)

        api.put_config_item = put_and_log
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
        )
        # setup warns that $D420 is undeclared here (asserted in test_sid_resolved).
        with self.assertLogs("c64cast.sid.sid_resolved", level="WARNING"):
            src.setup()
        api.ops.clear()  # only the teardown ordering is under test
        src.teardown()

        self.assertEqual(api.regs["D420"], tuple(bytes(25)))
        zero_fill = next(
            i for i, op in enumerate(api.ops) if op[0] == "write_regs" and op[1] == "D420"
        )
        restore = next(
            i
            for i, op in enumerate(api.ops)
            if op[0] == "put_config_item" and op[2] == "SID Right Base"
        )
        self.assertLess(zero_fill, restore)

    def test_a_failing_vector_restore_does_not_starve_the_silence(self):
        # The IRQ-vector restore is a REST call. One `try` around both meant a link
        # error on the vector left every chip ringing, and SourceScene's teardown
        # swallows the raise, so the tune kept playing with no failure in sight.
        path = self._write(make_psid(second_sid_addr=0xD420))
        api = FakeAPI()
        silenced: list[str] = []

        def boom(*_a, **_k):
            raise RuntimeError("REST link down")

        def note_silence(*_a, **_k):
            silenced.append("silence_sid")

        api.restore_kernal_irq_vector = boom
        api.silence_sid = note_silence
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
        )
        with self.assertLogs("c64cast.audio.audio_source", level="ERROR"):
            src.teardown()
        self.assertEqual(api.regs.get("D420"), tuple(bytes(25)), "the second chip keeps ringing")
        self.assertEqual(silenced, ["silence_sid"], "the primary chip keeps ringing")

    def test_emusid_sides_are_set_to_the_requested_model(self):
        # sid_model on the U2+ reaches the emulated SIDs: the side snooping the tune's
        # chip is told which chip to be, and teardown puts the user's model back.
        path = self._write(make_psid())
        api = FakeAPI.u2plus()
        api.config_store["Audio Output Settings"] = {
            "SID Left": "Enabled",
            "SID Left Base": "Snoop $D400",
            "SID Left Filter Curve": "6581",
            "SID Left Combined Waveforms": "6581",
            "SID Right": "Disabled",
            "Vol EmuSid1": " 0 dB",
            "Pan EmuSid1": "Center",
        }
        src = SidFileAudioSource(
            cast(C64Backend, api),
            path,
            display_mode=cast("object", _FakeMode(False)),  # type: ignore[arg-type]
            sid_model="8580",
        )
        src.setup()
        self.assertEqual(api.config_store["Audio Output Settings"]["SID Left Filter Curve"], "8580")
        self.assertEqual(
            api.config_store["Audio Output Settings"]["SID Left Combined Waveforms"], "8580"
        )
        src.teardown()
        self.assertEqual(api.config_store["Audio Output Settings"]["SID Left Filter Curve"], "6581")
        self.assertEqual(
            api.config_store["Audio Output Settings"]["SID Left Combined Waveforms"], "6581"
        )

    def test_pool_retry_skips_bad_candidate(self):
        # One spinning SID + one healthy SID. Shuffle is stubbed to an in-place sort
        # so "bad.sid" (sorts first) is tried first deterministically.
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        with open(os.path.join(d, "bad.sid"), "wb") as f:
            f.write(make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x4C, 0x01, 0x10)))
        with open(os.path.join(d, "good.sid"), "wb") as f:
            f.write(make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x60)))
        # The skip logs a warning; assertLogs verifies it and keeps the console clean.
        with patch("c64cast.scenes.file_rotation.random.shuffle", lambda x: x.sort()):
            with self.assertLogs("c64cast.audio.audio_source", level="WARNING"):
                src = self._src(d + "/*.sid", is_bitmapped=False)
        self.assertEqual(os.path.basename(src._sid_file), "good.sid")

    def test_all_candidates_bad_raises(self):
        import logging

        path = self._write(make_psid(init=0x1000, play=0x1001, payload=(0x60, 0x4C, 0x01, 0x10)))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        with self.assertRaisesRegex(ValueError, "none could be loaded"):
            self._src(path, is_bitmapped=False)

    def test_the_pool_walk_shares_one_analysis_budget(self):
        # Each candidate costs an INIT plus a 50-pass PLAY pre-flight, both priced by
        # the tune, so a per-candidate bound is no bound on the walk. One budget object
        # shared by every candidate — that identity IS the bound.
        from c64cast.sid import sid_host_emu

        d = tempfile.mkdtemp()
        for name in ("one.sid", "two.sid", "three.sid"):
            with open(os.path.join(d, name), "wb") as f:
                f.write(make_psid())
        seen: list[object] = []

        def refuse_and_record(_sid_bytes, song=0, ticks=50, budget=None):
            seen.append(budget)
            return "PLAY never completes (stubbed)"

        with (
            patch.object(sid_host_emu, "sid_play_preflight", refuse_and_record),
            quiet_logging(),
            self.assertRaisesRegex(ValueError, "none could be loaded"),
        ):
            self._src(d + "/*.sid", is_bitmapped=False)
        self.assertGreaterEqual(len(seen), 2, "more than one candidate must be attempted")
        self.assertIsNotNone(seen[0], "the pre-flight has to be given a budget at all")
        self.assertEqual(len(set(map(id, seen))), 1, "every candidate shares one budget")

    def test_features_none_before_setup(self):
        path = self._write(make_psid())
        src = self._src(path)
        self.assertIsNone(src.features())  # no feature stream until setup()

    def test_reactive_setup_exposes_features_then_teardown_clears(self):
        from c64cast.scenes.modulation import MusicModulation

        path = self._write(make_psid())
        src = self._src(path, reactive=True)
        # The poll thread warns when a catch-up batch uses its whole time bound;
        # incidental here, and asserted in music_features.CatchupBoundTest.
        self.enterContext(quiet_logging())
        src.setup()
        self.addCleanup(src.teardown)
        self.assertIsInstance(src.features(), MusicModulation)
        src.teardown()
        self.assertIsNone(src.features())  # stream stopped + cleared

    def test_the_feature_stream_keeps_the_chips_clock(self):
        # A PAL tune on an NTSC machine: the player calls PLAY at 50.12 Hz, not
        # at the machine's 60, and the first note sounded before setup() was done.
        api = FakeAPI()
        api.sid_vsync_play_rate_hz = lambda: 50.12  # type: ignore[method-assign]
        api.sid_audio_start_time = lambda: 1234.5  # type: ignore[method-assign]
        src = self._src(self._write(make_psid(clock="PAL")), api=api)
        with patch.object(music_features.PollThread, "start"):
            src.setup()
        self.addCleanup(src.teardown)
        stream = src._features
        assert stream is not None
        self.assertAlmostEqual(stream._reg_poll_hz, 50.12)
        self.assertEqual(stream._sid_start_time, 1234.5)

    def test_the_feature_stream_reads_the_machine_only_where_it_can(self):
        for readable in (True, False):
            with self.subTest(supports_read=readable):
                api = FakeAPI()
                api.profile = replace(api.profile, supports_read=readable)
                src = self._src(self._write(make_psid()), api=api)
                with patch.object(music_features.PollThread, "start"):
                    src.setup()
                self.addCleanup(src.teardown)
                assert src._features is not None
                self.assertEqual(src._features._read_memory, api.read_memory if readable else None)

    def test_reactive_false_skips_feature_stream(self):
        path = self._write(make_psid())
        src = self._src(path, reactive=False)
        src.setup()
        self.addCleanup(src.teardown)
        self.assertIsNone(src.features())  # no stream built when reactive=False

    def test_feature_stream_failure_degrades_to_non_reactive(self):
        # A feature-stream startup failure must not crash setup; features() returns None.
        path = self._write(make_psid())
        src = self._src(path, reactive=True)
        self.addCleanup(src.teardown)
        with patch(
            "c64cast.scenes.music_features.SidFeatureStream.start", side_effect=RuntimeError("x")
        ):
            with self.assertLogs("c64cast.audio.audio_source", level="ERROR"):
                src.setup()
        self.assertIsNone(src.features())


class ConfigSidGenerativeTest(unittest.TestCase):
    """build_scene wiring for `type = generative, audio_source = sid`."""

    def _write(self, sid_bytes: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(sid_bytes)
        self.addCleanup(os.remove, path)
        return path

    def setUp(self):
        from c64cast.app.config import Config

        self.cfg = Config()
        # A small $1000-load tune clears $0400; works on a char display.
        self.sid = self._write(make_psid(load=0x1000, payload=(0x60,) * 0x40))

    def _build(self, cfg=None, **kw):
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import build_scene

        s = SceneCfg(type="generative", source="plasma", audio_source="sid", file=self.sid, **kw)
        return build_scene(s, cfg or self.cfg, cast(C64Backend, FakeAPI()), None, None)

    def test_sid_scene_is_host_dma_and_competes(self):
        from c64cast.scenes.scenes import SourceScene
        from c64cast.video.modes import PETSCIIDisplayMode

        scene = self._build(display="petscii")
        assert isinstance(scene, SourceScene)
        self.assertIsNone(scene.audio)  # no DAC streamer for a SID source
        self.assertTrue(scene.competes_for_audio_lock())
        assert isinstance(scene.display_mode, PETSCIIDisplayMode)
        self.assertFalse(scene.display_mode.use_reu_staged)
        self.assertIs(scene.audio_source.wants_audio_lock, True)

    def test_force_host_dma_overrides_explicit_reu_true(self):
        from c64cast.app.config import Config
        from c64cast.video.modes import PETSCIIDisplayMode

        cfg = Config()
        cfg.video.use_reu_staged = True
        scene = self._build(cfg=cfg, display="petscii")
        assert isinstance(scene.display_mode, PETSCIIDisplayMode)
        self.assertFalse(scene.display_mode.use_reu_staged)

    def test_explicit_audio_with_sid_rejected(self):
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import build_scene

        s = SceneCfg(
            type="generative", audio_source="sid", file=self.sid, display="petscii", audio=False
        )
        with self.assertRaisesRegex(ValueError, "audio_source = 'sid'"):
            build_scene(s, self.cfg, cast(C64Backend, FakeAPI()), None, None)

    def test_bitmap_sid_defaults_to_half_rate(self):
        # A high-load tune so the bitmap display accepts it; target_fps halves.
        hi = self._write(make_psid(load=0x4000, init=0x4000, play=0x4001, payload=(0x60, 0x60)))
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import build_scene

        s = SceneCfg(type="generative", audio_source="sid", file=hi, display="mhires")
        scene = build_scene(s, self.cfg, cast(C64Backend, FakeAPI()), None, None)
        self.assertEqual(scene.target_fps, 30.0)  # NTSC half-rate

    def test_explicit_target_fps_wins_over_half_rate(self):
        hi = self._write(make_psid(load=0x4000, init=0x4000, play=0x4001, payload=(0x60, 0x60)))
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import build_scene

        s = SceneCfg(
            type="generative", audio_source="sid", file=hi, display="mhires", target_fps=12.0
        )
        scene = build_scene(s, self.cfg, cast(C64Backend, FakeAPI()), None, None)
        self.assertEqual(scene.target_fps, 12.0)

    def test_ensemble_does_not_suppress_sid_source(self):
        # A SID source legitimately holds the audio spotlight (wants_audio_lock gates
        # the slot instead).
        scene = self._build(display="petscii")  # is_ensemble defaults False
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import build_scene

        s = SceneCfg(type="generative", audio_source="sid", file=self.sid, display="petscii")
        scene = build_scene(s, self.cfg, cast(C64Backend, FakeAPI()), None, None, is_ensemble=True)
        self.assertTrue(scene.competes_for_audio_lock())

    def test_reactive_defaults_true_and_passes_through(self):
        from c64cast.scenes.scenes import SourceScene

        scene = self._build(display="petscii")  # no reactive kw → default True
        assert isinstance(scene, SourceScene)
        assert isinstance(scene.audio_source, SidFileAudioSource)
        self.assertTrue(scene.audio_source._reactive)

    def test_reactive_false_passes_through(self):
        from c64cast.scenes.scenes import SourceScene

        scene = self._build(display="petscii", reactive=False)
        assert isinstance(scene, SourceScene)
        assert isinstance(scene.audio_source, SidFileAudioSource)
        self.assertFalse(scene.audio_source._reactive)

    def test_validate_load_time_rejects_bitmap_overlap(self):
        # A typical $1000-load tune with a real-sized payload overlaps $2000.
        from c64cast.app.config import SceneCfg
        from c64cast.app.scene_factory import validate_scene_cfg

        big = self._write(make_psid(load=0x1000, payload=(0x60,) * 0x1500))
        s = SceneCfg(type="generative", audio_source="sid", file=big, display="mhires")
        with self.assertRaisesRegex(ValueError, "hires bitmap"):
            validate_scene_cfg(s, self.cfg, audio_enabled=False)


class DisplayRamUnderATuneTest(unittest.TestCase):
    """Every display a SID-audio scene may use, against a tune in its memory."""

    DISPLAYS = ("petscii", "mcm", "dmcm", "hires", "hires_edges", "mhires")

    def _write(self, sid_bytes: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".sid")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(sid_bytes)
        self.addCleanup(os.remove, path)
        return path

    def _scene_cfg(self, path: str, display: str):
        from c64cast.app.config import SceneCfg

        return SceneCfg(
            type="generative", source="plasma", audio_source="sid", file=path, display=display
        )

    def _ram_written_by(self, display: str) -> set[int]:
        import numpy as np

        from c64cast.app.config import Config
        from c64cast.app.scene_factory import _display_mode_for_scene

        mode = _display_mode_for_scene(
            display, self._scene_cfg("x.sid", display), Config(), force_host_dma=True
        )
        api = _RamRecorder()
        frames = np.random.default_rng(1045).integers(0, 256, (3, 200, 320, 3), dtype=np.uint8)
        mode.setup(cast(C64Backend, api))
        for frame in frames:
            mode.render(cast(C64Backend, api), frame)
        return api.ram

    def test_a_tune_over_any_byte_the_display_writes_is_refused(self):
        from c64cast.app.config import Config
        from c64cast.app.scene_factory import validate_scene_cfg

        for display in self.DISPLAYS:
            written = self._ram_written_by(display)
            for load in sorted({a & 0xFF00 for a in written if a >= 0x0800}):
                with self.subTest(display=display, load=f"${load:04X}"):
                    tune = make_psid(load=load, init=load, play=load, payload=(0x60,) * 0x100)
                    with self.assertRaisesRegex(ValueError, "overlaps"):
                        validate_scene_cfg(
                            self._scene_cfg(self._write(tune), display),
                            Config(),
                            audio_enabled=False,
                        )

    def test_the_player_stays_out_of_every_byte_the_display_writes(self):
        from c64cast.app.config import Config
        from c64cast.app.scene_factory import build_scene

        path = self._write(make_psid(load=0x4000, init=0x4000, play=0x4001, payload=(0x60, 0x60)))
        for display in self.DISPLAYS:
            with self.subTest(display=display):
                api = FakeAPI()
                cfg = Config()
                cfg.ultimate64.system = "NTSC"
                scene = build_scene(
                    self._scene_cfg(path, display), cfg, cast(C64Backend, api), None, None
                )
                self.addCleanup(scene.teardown)
                scene.setup()
                avoid = api.sid_played_avoid
                assert avoid is not None
                written = self._ram_written_by(display)
                open_pages = sorted({f"${a >> 8:02X}00" for a in written if not avoid[a]})
                self.assertEqual(open_pages, [])


class _RamRecorder(FakeAPI):
    """Collects the main-RAM addresses written, the zero page and I/O left out."""

    def __init__(self):
        super().__init__()
        self.ram: set[int] = set()

    def _note(self, address: int, length: int) -> None:
        self.ram.update(a for a in range(address, address + length) if 0x0400 <= a < 0xD000)

    def write_memory_file(self, addr, data):
        self._note(int(addr, 16), len(data))
        return super().write_memory_file(addr, data)

    def write_region(self, addr, data, region_id=None):
        self._note(addr, len(data))
        return super().write_region(addr, data, region_id=region_id)


class AudioSourceImportWeightTest(unittest.TestCase):
    """audio_source must stay light: importing it (done for every SourceScene,
    including mic/null) must NOT drag in the oscilloscope renderer / numpy /
    py65. The SID helpers are lazy-imported inside SidFileAudioSource methods."""

    def test_import_does_not_pull_heavy_modules(self):
        import sys

        code = (
            "import sys; import c64cast.audio.audio_source; "
            "heavy=[m for m in ('c64cast.sid.waveform','numpy','py65','c64cast.sid.sid_host_emu',"
            "'c64cast.sid.voice_scope') if m in sys.modules]; "
            "print(','.join(heavy))"
        )
        out = run_bounded(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.assertEqual(out, "", f"audio_source import pulled in heavy modules: {out}")


if __name__ == "__main__":
    unittest.main()
