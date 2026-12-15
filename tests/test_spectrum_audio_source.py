"""Which audio a spectrum overlay analyzes: what its scene plays, at the moment
it is heard, whichever backend plays it."""

from __future__ import annotations

import os
import tempfile
import unittest
import wave
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast
from unittest import mock

import numpy as np
from _fakes import FakeAPI, FrozenClock, quiet_logging

from c64cast.app import config as cfgmod
from c64cast.app import scene_factory
from c64cast.audio import sampler as sampler_mod
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_features import FFT_SIZE, band_edges
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.hw.backend import C64Backend
from c64cast.scenes import overlays
from c64cast.scenes.modulation import MusicModulation
from c64cast.scenes.overlays._spectrum import N_BANDS, SOURCELESS_FRAMES_BEFORE_WARNING
from c64cast.scenes.scenes import Scene
from c64cast.sid.asid_scene import AsidScene
from c64cast.sid.midi_scene import MidiScene
from c64cast.sid.waveform import WaveformScene
from c64cast.video.video import ensure_pyav

OVERLAY_FOR_DISPLAY = {"mhires": "spectrum_bitmap", "petscii": "spectrum_petscii"}
SID_REST = MusicModulation(0.0, 0.0, 0.0, 0.0, (0.0, 0.0, 0.0), (False, False, False))


def _tone(hz: float, rate: float, seconds: float) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (8000 * np.sin(2 * np.pi * hz * t)).astype(np.int16)


def _band_center_hz(band: int, rate: float) -> float:
    edges = band_edges(N_BANDS, FFT_SIZE)
    return float(edges[band] + edges[band + 1]) / 2 * rate / FFT_SIZE


class _SpectrumSceneTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.api.profile = replace(self.api.profile, supports_sampler=True)
        self.streamer = AudioStreamer(cast(C64Backend, self.api), 12000, "NTSC")
        fd, self.clip = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        self.addCleanup(os.unlink, self.clip)

    def _wav(self) -> str:
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(bytes(1600))
        return path

    def _scene(
        self, *, sampler_available: bool = True, display: str = "mhires", **fields: Any
    ) -> tuple[Scene, Any]:
        s = cfgmod.SceneCfg(
            display=display,
            overlays=[{"type": OVERLAY_FOR_DISPLAY[display]}],
            **{"type": "video", "file": self.clip, **fields},
        )
        with quiet_logging():
            scene = scene_factory.build_scene(
                s,
                cfgmod.Config(),
                cast(C64Backend, self.api),
                self.streamer,
                None,
                sampler_available=sampler_available,
            )
        return scene, scene.overlays[0]


class OverlayAudioTest(_SpectrumSceneTest):
    def test_a_sampler_video_hands_its_overlay_the_sampler(self):
        for display in OVERLAY_FOR_DISPLAY:
            with self.subTest(display=display):
                scene, overlay = self._scene(display=display)
                self.assertIsInstance(overlay.audio, UltimateAudioSampler)
                self.assertIs(overlay.audio, scene.audio)

    @unittest.skipUnless(ensure_pyav(), "PyAV (video extra) not installed")
    def test_a_non_reactive_sampler_file_scene_hands_its_overlay_the_sampler(self):
        scene, overlay = self._scene(
            type="generative",
            source="plasma",
            audio_source="file",
            reactive=False,
            file=self._wav(),
        )
        self.assertIsNone(scene.features())
        self.assertIsInstance(overlay.audio, UltimateAudioSampler)
        self.assertIs(overlay.audio, scene.audio)

    def test_a_dac_video_hands_its_overlay_the_streamer(self):
        _, overlay = self._scene(sampler_available=False)
        self.assertIs(overlay.audio, self.streamer)

    def _assert_warns_of_no_source(self, scene: Scene, overlay: Any) -> None:
        with self.assertLogs("c64cast.scenes.overlays._spectrum", "WARNING") as logs:
            for _ in range(3 * SOURCELESS_FRAMES_BEFORE_WARNING):
                self.assertFalse(np.any(overlay.bands_now(scene)))
        self.assertEqual(len(logs.output), 1)
        self.assertIn("has no data source", logs.output[0])

    def test_a_muted_video_has_no_data_source(self):
        self._assert_warns_of_no_source(*self._scene(audio=False))

    def test_a_generative_scene_with_no_audio_source_has_no_data_source(self):
        self._assert_warns_of_no_source(
            *self._scene(type="generative", file=None, source="plasma", audio_source="none")
        )

    def test_a_clip_without_an_audio_track_has_no_data_source(self):
        scene, overlay = self._scene()
        scene.audio = None  # as VideoScene.setup leaves it for such a clip
        self._assert_warns_of_no_source(scene, overlay)

    def test_an_overlay_that_requires_audio_is_refused_on_a_sid_scene(self):
        class _NeedsAudio(overlays.Overlay):
            REQUIRES_AUDIO = True

            def __init__(self, audio: Any) -> None:
                self.audio = audio

        overlays._load_all()
        for scene_type in (WaveformScene, MidiScene, AsidScene):
            scene = scene_type.__new__(scene_type)
            scene.audio = self.streamer
            scene.display_mode = None
            scene.overlays = []
            with (
                self.subTest(scene_type=scene_type.__name__),
                mock.patch.dict(overlays._REGISTRY, {"_needs_audio": _NeedsAudio}),
                self.assertRaisesRegex(ValueError, "plays sampled audio"),
            ):
                scene_factory._attach_overlays(scene, [{"type": "_needs_audio"}])

    def test_a_sid_rest_is_not_a_missing_data_source(self):
        self._assert_does_not_warn([SID_REST] * 3 * SOURCELESS_FRAMES_BEFORE_WARNING)

    def test_an_analyzer_yet_to_tick_is_not_a_missing_data_source(self):
        self._assert_does_not_warn([None, None, None, SID_REST])

    def _assert_does_not_warn(self, features: Sequence[MusicModulation | None]) -> None:
        scene, overlay = self._scene(audio=False)
        with (
            mock.patch.object(scene, "features", side_effect=features),
            self.assertNoLogs("c64cast.scenes.overlays._spectrum", "WARNING"),
        ):
            for _ in features:
                self.assertFalse(np.any(overlay.bands_now(scene)))


class SamplerSpectrumTest(_SpectrumSceneTest):
    """The bars over a sampler video, with the ring driven on a frozen clock."""

    def setUp(self):
        super().setUp()
        self.clock = FrozenClock(1000.0, "monotonic")
        self.enterContext(mock.patch.object(sampler_mod, "time", self.clock))

    def _play(self, smp: UltimateAudioSampler, samples: np.ndarray) -> None:
        smp.push_samples(samples)
        smp.start(hold=True)
        smp._held = False
        smp._running = True
        smp._gate_time = self.clock.monotonic()

    def test_a_tone_lights_its_own_band_at_the_sampler_s_rate(self):
        for display in OVERLAY_FOR_DISPLAY:
            for band in (3, 5, 6):
                with self.subTest(display=display, band=band):
                    scene, overlay = self._scene(display=display)
                    smp = cast(UltimateAudioSampler, scene.audio)
                    rate = smp.effective_rate
                    self._play(smp, _tone(_band_center_hz(band, rate), rate, 1.0))
                    self.clock.advance(0.2)
                    bands = overlay.bands_now(scene)
                    self.assertEqual(int(np.argmax(bands)), band)
                    self.assertGreater(float(bands[band]), 0.1)


if __name__ == "__main__":
    unittest.main()
