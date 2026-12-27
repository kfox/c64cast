"""Default target_fps for frame-pushing scenes (bitmap + digitized-audio caps).

Bitmap (hires/mhires) video / live-webcam / generative-mic scenes push a full
~9-10 KB frame per frame; each DMA write halts the C64 bus. When the 4-bit
$D418 digitized-audio DAC is *also* streaming, the combined halt load tears the
picture at the system rate, so those scenes default to 20 fps (both NTSC and
PAL); a bitmap scene without digitized audio defaults to half the system rate
(30 NTSC / 25 PAL). Char modes (petscii/blank) stay on the playlist system
default. Revisit when the firmware stops halting the bus on DMA writes.

Video whose audio runs through the Ultimate Audio FPGA PCM sampler is the
exception: that audio is off the C64 bus and forces the bus-clean REU-staged
video path, so the bitmap caps lift and it defaults to the *full* system rate
(60 NTSC / 50 PAL) — see the off_bus_audio branch of _frame_push_default_fps.
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from dataclasses import replace
from typing import cast

from c64cast.app import config as cfgmod
from c64cast.app import scene_factory
from c64cast.app.scene_factory import _frame_push_default_fps
from c64cast.video.modes import DisplayMode
from c64cast.video.modes.kawari_hires import Kawari160DisplayMode, Kawari320DisplayMode

sys.path.insert(0, os.path.dirname(__file__))
from _fakes import FakeAPI, quiet_logging  # noqa: E402


def _mode(is_bitmapped: bool) -> DisplayMode:
    """Minimal stand-in, with the two flags the helper reads."""
    return cast(
        DisplayMode,
        types.SimpleNamespace(is_bitmapped=is_bitmapped, paces_its_pushes=False),
    )


class FramePushDefaultFpsTest(unittest.TestCase):
    """The pure helper, exhaustively."""

    def test_char_mode_returns_none(self):
        # Char modes are cheap (1 KB delta-cached screen) → keep the system
        # default; the helper signals that with None.
        self.assertIsNone(_frame_push_default_fps(_mode(False), True, "NTSC"))
        self.assertIsNone(_frame_push_default_fps(_mode(False), False, "PAL"))

    def test_char_mode_with_dac_audio_caps_when_always_fresh(self):
        # A source that repaints every tick (generative / live webcam) has no
        # dedup, so "char modes are cheap" stops holding once the DAC is
        # streaming: the per-tick screen+color writes share the DMA socket with
        # the audio ring. HW 2026-07-25: mcm generative + DAC is a noisy mess at
        # 60 fps and clean at 20.
        self.assertEqual(
            _frame_push_default_fps(_mode(False), True, "NTSC", always_fresh=True), 20.0
        )
        self.assertEqual(
            _frame_push_default_fps(_mode(False), True, "PAL", always_fresh=True), 20.0
        )

    def test_char_mode_always_fresh_without_dac_audio_stays_uncapped(self):
        # Nothing to protect: no digitized audio on the bus, so the frame
        # writes have the socket to themselves.
        self.assertIsNone(_frame_push_default_fps(_mode(False), False, "NTSC", always_fresh=True))
        self.assertIsNone(
            _frame_push_default_fps(
                _mode(False), False, "NTSC", always_fresh=True, off_bus_audio=True
            )
        )

    def test_always_fresh_does_not_change_bitmap_behavior(self):
        # Bitmap is already capped on has_digitized_audio alone, and the flag
        # must not perturb any of those answers.
        for digi, off_bus, want in (
            (True, False, 20.0),
            (False, False, 30.0),
            (False, True, 60.0),
        ):
            with self.subTest(digi=digi, off_bus=off_bus):
                self.assertEqual(
                    _frame_push_default_fps(
                        _mode(True), digi, "NTSC", off_bus_audio=off_bus, always_fresh=True
                    ),
                    want,
                )

    def test_bitmap_with_digitized_audio_is_20_both_standards(self):
        self.assertEqual(_frame_push_default_fps(_mode(True), True, "NTSC"), 20.0)
        self.assertEqual(_frame_push_default_fps(_mode(True), True, "PAL"), 20.0)

    def test_a_kawari_video_with_dac_audio_is_half_system_rate(self):
        for mode in (Kawari160DisplayMode(), Kawari320DisplayMode()):
            with self.subTest(mode=mode.name):
                self.assertEqual(_frame_push_default_fps(mode, True, "NTSC"), 30.0)
                self.assertEqual(_frame_push_default_fps(mode, True, "PAL"), 25.0)
                self.assertEqual(
                    _frame_push_default_fps(mode, True, "NTSC", always_fresh=True), 20.0
                )

    def test_bitmap_without_audio_is_half_system_rate(self):
        self.assertEqual(_frame_push_default_fps(_mode(True), False, "NTSC"), 30.0)
        self.assertEqual(_frame_push_default_fps(_mode(True), False, "PAL"), 25.0)

    def test_system_compare_is_case_insensitive(self):
        self.assertEqual(_frame_push_default_fps(_mode(True), False, "pal"), 25.0)
        self.assertEqual(_frame_push_default_fps(_mode(True), False, "ntsc"), 30.0)

    def test_off_bus_audio_is_full_system_rate(self):
        # Sampler audio is off the C64 bus + forces REU-staged (bus-clean)
        # video, so the bitmap caps lift to the full system rate.
        self.assertEqual(
            _frame_push_default_fps(_mode(True), False, "NTSC", off_bus_audio=True), 60.0
        )
        self.assertEqual(
            _frame_push_default_fps(_mode(True), False, "PAL", off_bus_audio=True), 50.0
        )

    def test_off_bus_audio_ignored_for_char_mode(self):
        # Char modes stay on the system default regardless of audio backend.
        self.assertIsNone(_frame_push_default_fps(_mode(False), False, "NTSC", off_bus_audio=True))

    def test_on_bus_digitized_audio_wins_over_off_bus(self):
        # The two flags are mutually exclusive — a scene's audio is on the
        # $D418 DAC or off-bus in the sampler, never both — and this pins the
        # answer the code gives: the 20 fps cap protects the on-bus stream,
        # which is the one that can tear.
        self.assertEqual(
            _frame_push_default_fps(_mode(True), True, "NTSC", off_bus_audio=True), 20.0
        )
        self.assertEqual(
            _frame_push_default_fps(
                _mode(False), True, "PAL", off_bus_audio=True, always_fresh=True
            ),
            20.0,
        )


class _BuildSceneFpsBase(unittest.TestCase):
    def setUp(self):
        from c64cast.audio.audio import AudioStreamer
        from c64cast.hw.api import Ultimate64API
        from c64cast.video.video import WebcamSource

        self.api = cast(Ultimate64API, FakeAPI())
        # setup() is never called here, so a bare sentinel is enough.
        self.audio = cast(AudioStreamer, object())
        self.source = cast(WebcamSource, object())

    def _cfg(self, system: str = "NTSC"):
        cfg = cfgmod.Config()
        cfg.ultimate64.system = system
        return cfg


class WebcamFpsDefaultTest(_BuildSceneFpsBase):
    def test_bitmap_with_audio_caps_at_20(self):
        # The default webcam display (hires_edges) is a bitmap mode.
        s = cfgmod.SceneCfg(type="webcam", display="hires_edges")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, self.source)
        self.assertEqual(scene.target_fps, 20.0)

    def test_bitmap_with_audio_caps_at_20_on_pal(self):
        s = cfgmod.SceneCfg(type="webcam", display="mhires")
        scene = scene_factory.build_scene(s, self._cfg("PAL"), self.api, self.audio, self.source)
        self.assertEqual(scene.target_fps, 20.0)

    def test_bitmap_muted_falls_to_half_rate(self):
        # audio = None (global off) → no digitized DAC → half system rate.
        s = cfgmod.SceneCfg(type="webcam", display="hires")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, None, self.source)
        self.assertEqual(scene.target_fps, 30.0)

    def test_bitmap_muted_half_rate_on_pal(self):
        s = cfgmod.SceneCfg(type="webcam", display="hires")
        scene = scene_factory.build_scene(s, self._cfg("PAL"), self.api, None, self.source)
        self.assertEqual(scene.target_fps, 25.0)

    def test_per_scene_audio_false_falls_to_half_rate(self):
        # `audio = false` opts a single bitmap scene out of the DAC even when
        # the global streamer is on → half rate, not 20.
        s = cfgmod.SceneCfg(type="webcam", display="mhires", audio=False)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, self.source)
        self.assertEqual(scene.target_fps, 30.0)

    def test_char_mode_with_dac_audio_takes_the_20_cap(self):
        # petscii is a char mode, but a live webcam repaints every tick — with
        # mic audio on the DAC those writes contend with the ring, so the 20 fps
        # cap applies here too, not just on bitmap.
        s = cfgmod.SceneCfg(type="webcam", display="petscii")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, self.source)
        self.assertEqual(scene.target_fps, 20.0)

    def test_char_mode_without_audio_keeps_system_default(self):
        # No DAC stream → nothing to contend with → playlist system default.
        s = cfgmod.SceneCfg(type="webcam", display="petscii", audio=False)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, self.source)
        self.assertIsNone(scene.target_fps)

    def test_explicit_target_fps_wins(self):
        s = cfgmod.SceneCfg(type="webcam", display="hires_edges", target_fps=45.0)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, self.source)
        self.assertEqual(scene.target_fps, 45.0)


class VideoFpsDefaultTest(_BuildSceneFpsBase):
    def setUp(self):
        super().setUp()
        fd, self.vid = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)

    def tearDown(self):
        os.unlink(self.vid)

    def test_bitmap_with_audio_caps_at_20(self):
        s = cfgmod.SceneCfg(type="video", display="mhires", file=self.vid)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 20.0)

    def test_bitmap_muted_falls_to_half_rate(self):
        s = cfgmod.SceneCfg(type="video", display="hires", file=self.vid, audio=False)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 30.0)

    def test_char_mode_keeps_system_default(self):
        s = cfgmod.SceneCfg(type="video", display="petscii", file=self.vid)
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertIsNone(scene.target_fps)

    def test_sampler_bitmap_video_gets_full_system_rate(self):
        # On a sampler-capable U64 with the sampler available, the video swaps
        # the DAC streamer for the off-bus UltimateAudioSampler → full rate (60).
        self.api.profile = replace(self.api.profile, supports_sampler=True)
        cfg = self._cfg()
        cfg.audio.backend = "sampler"
        s = cfgmod.SceneCfg(type="video", display="mhires", file=self.vid)
        scene = scene_factory.build_scene(
            s, cfg, self.api, self.audio, None, sampler_available=True
        )
        self.assertEqual(scene.target_fps, 60.0)

    def test_sampler_bitmap_video_full_rate_on_pal(self):
        self.api.profile = replace(self.api.profile, supports_sampler=True)
        cfg = self._cfg("PAL")
        cfg.audio.backend = "auto"  # auto resolves to sampler when available
        s = cfgmod.SceneCfg(type="video", display="hires", file=self.vid)
        scene = scene_factory.build_scene(
            s, cfg, self.api, self.audio, None, sampler_available=True
        )
        self.assertEqual(scene.target_fps, 50.0)

    def test_sampler_unavailable_falls_back_to_dac_cap(self):
        # backend=auto but the sampler isn't exposed → DAC streamer → 20.
        self.api.profile = replace(self.api.profile, supports_sampler=True)
        cfg = self._cfg()
        cfg.audio.backend = "auto"
        s = cfgmod.SceneCfg(type="video", display="mhires", file=self.vid)
        scene = scene_factory.build_scene(
            s, cfg, self.api, self.audio, None, sampler_available=False
        )
        self.assertEqual(scene.target_fps, 20.0)


class GenerativeFpsDefaultTest(_BuildSceneFpsBase):
    def test_mic_source_bitmap_with_audio_caps_at_20(self):
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="mic", display="mhires"
        )
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 20.0)

    def test_mic_source_bitmap_audio_off_falls_to_half_rate(self):
        # audio_source = mic is DAC-capable; with the global streamer off it
        # still gets the bitmap baseline (30/25), like a muted webcam.
        s = cfgmod.SceneCfg(type="generative", source="plasma", audio_source="mic", display="hires")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, None, None)
        self.assertEqual(scene.target_fps, 30.0)

    def test_none_source_bitmap_takes_the_tear_cap(self):
        # audio_source = none drives no DAC, but the half-rate bitmap cap is
        # not about the DAC: it is host-DMA tear on a ~9-10 KB frame push,
        # and a generator renders a fresh one every tick with no dedup.
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="none", display="mhires"
        )
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 30.0)

    def test_none_source_char_mode_keeps_system_default(self):
        # A char display is a ~1 KB delta-cached screen and there is no DAC
        # stream for always_fresh to escalate against, so nothing to cap.
        s = cfgmod.SceneCfg(type="generative", source="plasma", audio_source="none", display="mcm")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertIsNone(scene.target_fps)

    def test_listen_source_bitmap_takes_the_tear_cap(self):
        # Same reasoning as `none`, in the separate listen-only builder.
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="listen", display="mhires"
        )
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 30.0)

    def test_listen_source_char_mode_keeps_system_default(self):
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="listen", display="mcm"
        )
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertIsNone(scene.target_fps)

    def test_mic_source_char_mode_takes_the_20_cap(self):
        # The generator renders a fresh frame every tick, so a char mode is not
        # cheap for it: at 60 fps the screen+color writes share the DMA socket
        # with the audio ring and the DAC audio degrades badly (HW 2026-07-25).
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="mic", display="petscii"
        )
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 20.0)

    def test_mcm_char_mode_takes_the_20_cap(self):
        # mcm is the case the user hit: screen + color RAM every tick.
        s = cfgmod.SceneCfg(type="generative", source="plasma", audio_source="mic", display="mcm")
        scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertEqual(scene.target_fps, 20.0)

    def test_char_mode_without_dac_audio_keeps_system_default(self):
        # audio = false opts this scene out of the DAC → nothing to protect.
        s = cfgmod.SceneCfg(
            type="generative", source="plasma", audio_source="mic", display="mcm", audio=False
        )
        # mic + audio = false also warns that the visuals stay time-driven —
        # covered where that warning belongs; here only target_fps matters.
        with quiet_logging():
            scene = scene_factory.build_scene(s, self._cfg(), self.api, self.audio, None)
        self.assertIsNone(scene.target_fps)


class InterleavedVideoFpsTest(_BuildSceneFpsBase):
    """Auto-interleaved videos go through `build_scene` on a synthetic
    hires_edges video SceneCfg, so they take the same cap as a configured
    video scene (they used to be constructed directly, with only this one of
    `_build_video`'s six behaviors hand-copied over)."""

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp()
        fd, _ = tempfile.mkstemp(suffix=".mp4", dir=self.tmpdir)
        os.close(fd)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _interleaved_videos(self, cfg, audio):
        import unittest.mock as mock

        from c64cast.scenes.scenes import VideoScene

        cfg.playlist.interleave_videos = True
        cfg.playlist.videos_dir = self.tmpdir
        # Two non-video scenes so the playlist isn't in single-scene mode
        # (which skips interleaving entirely).
        cfg.scenes = [
            cfgmod.SceneCfg(type="blank", name="a"),
            cfgmod.SceneCfg(type="blank", name="b"),
        ]
        # Pretend PyAV is present so interleaving runs without the extra.
        # scene_factory binds ensure_pyav at import time, so patching
        # c64cast.video.video would not reach the factory's copy.
        with mock.patch.object(scene_factory, "ensure_pyav", return_value=True):
            built = scene_factory.scenes_from_config(cfg, self.api, audio, None)
        return [s for s in built if isinstance(s, VideoScene)]

    def test_interleaved_video_with_audio_caps_at_20(self):
        videos = self._interleaved_videos(self._cfg(), self.audio)
        self.assertTrue(videos)
        for v in videos:
            self.assertEqual(v.target_fps, 20.0)

    def test_interleaved_video_muted_falls_to_half_rate(self):
        videos = self._interleaved_videos(self._cfg("PAL"), None)
        self.assertTrue(videos)
        for v in videos:
            self.assertEqual(v.target_fps, 25.0)


if __name__ == "__main__":
    unittest.main()
