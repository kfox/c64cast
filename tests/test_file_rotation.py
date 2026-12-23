"""FileRotation's order, and each multi-file scene moving on to another file."""

from __future__ import annotations

import math
import os
import tempfile
import unittest
from dataclasses import replace
from typing import cast
from unittest import mock
from unittest.mock import MagicMock

import numpy as np
from _fakes import FakeAPI, make_psid, mock_backend, quiet_logging

from c64cast.hw.backend import C64Backend
from c64cast.scenes import scenes
from c64cast.scenes.file_rotation import FileRotation
from c64cast.scenes.scenes import LauncherScene, SlideshowScene, SourceScene

POOL = ["a", "b", "c", "d", "e"]


def _play(rotation: FileRotation, pool: list[str], times: int) -> list[str]:
    played = []
    for _ in range(times):
        path = rotation.order(pool)[0]
        rotation.take(path)
        played.append(path)
    return played


class FileRotationTest(unittest.TestCase):
    def test_every_file_plays_once_before_any_repeats(self):
        played = _play(FileRotation(), POOL, 4 * len(POOL))
        for start in range(0, len(played), len(POOL)):
            self.assertEqual(sorted(played[start : start + len(POOL)]), POOL)

    def test_a_new_round_never_opens_on_the_file_that_just_played(self):
        for _ in range(50):
            played = _play(FileRotation(), ["a", "b"], 6)
            self.assertTrue(all(x != y for x, y in zip(played, played[1:], strict=False)), played)

    def test_a_file_added_mid_round_plays_in_that_round(self):
        rotation = FileRotation()
        _play(rotation, POOL, len(POOL))
        self.assertEqual(rotation.order([*POOL, "new"])[0], "new")

    def test_a_single_file_repeats(self):
        self.assertEqual(_play(FileRotation(), ["a"], 3), ["a", "a", "a"])

    def test_files_already_played_stay_in_the_order_as_fallbacks(self):
        rotation = FileRotation()
        _play(rotation, POOL, 3)
        self.assertEqual(sorted(rotation.order(POOL)), POOL)


class PlayNextFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        quiet = quiet_logging()
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def _write(self, name: str, data: bytes = b"\x01\x08") -> None:
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(data)

    def test_a_media_scene_ends_to_play_each_other_file(self):
        for name in ("a.prg", "b.prg", "c.prg"):
            self._write(name)
        scene = LauncherScene(mock_backend(), self.dir)
        played = set()
        for _ in range(3):
            scene.prepare_next()
            played.add(os.path.basename(scene.filepath))
            scene.is_done = False
            self.assertTrue(scene.play_next_file())
            self.assertTrue(scene.is_done)
        self.assertEqual(played, {"a.prg", "b.prg", "c.prg"})

    def test_a_media_scene_with_one_file_carries_on(self):
        self._write("a.prg")
        scene = LauncherScene(mock_backend(), self.dir)
        scene.prepare_next()
        self.assertFalse(scene.play_next_file())
        self.assertFalse(scene.is_done)

    def test_a_slideshow_shows_its_next_slide_without_ending(self):
        self._write("a.png")
        self._write("b.png")
        scene = SlideshowScene(
            mock_backend(), MagicMock(frame_target_size=(160, 200)), self.dir, image_duration_s=1e9
        )
        slide = np.zeros((4, 4, 3), dtype=np.uint8)
        with (
            mock.patch.object(scene, "_load_slide", return_value=slide),
            mock.patch.object(scenes, "_render_with_overlays"),
        ):
            scene.setup()
            self.addCleanup(scene.teardown)
            first = scene._current_path
            self.assertTrue(scene.process_frame(scene.start_time))
            self.assertEqual(scene._current_path, first)
            self.assertTrue(scene.play_next_file())
            self.assertFalse(scene.is_done)
            self.assertTrue(scene.process_frame(scene.start_time))
        self.assertNotEqual(scene._current_path, first)
        self.assertGreater(scene._image_start, -math.inf)

    def test_a_slideshow_of_one_picture_has_no_next_file(self):
        self._write("a.png")
        scene = SlideshowScene(mock_backend(), MagicMock(frame_target_size=(160, 200)), self.dir)
        slide = np.zeros((4, 4, 3), dtype=np.uint8)
        with mock.patch.object(scene, "_load_slide", return_value=slide):
            scene.setup()
            self.addCleanup(scene.teardown)
            shown_at = scene._image_start
            self.assertFalse(scene.play_next_file())
        self.assertEqual(scene._image_start, shown_at)

    def test_a_slideshow_that_decoded_nothing_has_no_next_file(self):
        self._write("a.png")
        self._write("b.png")
        scene = SlideshowScene(mock_backend(), MagicMock(frame_target_size=(160, 200)), self.dir)
        scene.setup()
        self.addCleanup(scene.teardown)
        self.assertTrue(scene.is_done)
        self.assertFalse(scene.play_next_file())

    def test_a_sid_scene_ends_only_when_it_has_another_tune(self):
        from c64cast.sid.waveform import WaveformScene

        self._write("a.sid", make_psid())
        alone = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
        self.assertFalse(alone.play_next_file())
        self._write("b.sid", make_psid())
        pool = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
        self.assertTrue(pool.play_next_file())
        self.assertTrue(pool.is_done)

    def test_a_sid_pool_plays_every_tune_before_repeating(self):
        from c64cast.sid.waveform import WaveformScene

        names = {"a.sid", "b.sid", "c.sid", "d.sid"}
        for name in names:
            self._write(name, make_psid())
        scene = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
        for _ in range(3):
            played = []
            for _ in names:
                scene.prepare_next()
                played.append(os.path.basename(scene._sid_file))
            self.assertEqual(set(played), names)

    def test_tunes_that_never_fit_do_not_stall_the_ones_that_do(self):
        from c64cast.sid.waveform import WaveformScene

        fits = {"a.sid", "b.sid", "c.sid"}
        for name in (*fits, "misfit.sid"):
            self._write(name, make_psid())
        scene = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
        scene._pick_api.profile = replace(scene._pick_api.profile, host_sid_tune_match="prefer")
        with mock.patch.object(
            scene, "_host_fit_of", side_effect=lambda path: os.path.basename(path) in fits
        ):
            for _ in range(8):
                played = []
                for _ in fits:
                    scene.prepare_next()
                    played.append(os.path.basename(scene._sid_file))
                self.assertEqual(set(played), fits)

    def test_the_only_tune_that_fits_the_machine_has_no_next_file(self):
        from c64cast.sid.waveform import WaveformScene

        for name in ("fits.sid", "misfit.sid", "other_misfit.sid"):
            self._write(name, make_psid())
        for mode in ("prefer", "require"):
            with self.subTest(mode=mode):
                scene = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
                scene._pick_api.profile = replace(scene._pick_api.profile, host_sid_tune_match=mode)
                with mock.patch.object(
                    scene, "_host_fit_of", side_effect=lambda p: os.path.basename(p) == "fits.sid"
                ):
                    scene.prepare_next()
                self.assertFalse(scene.play_next_file())
                self.assertFalse(scene.is_done)

    def test_misfits_rotate_when_the_only_fitting_tune_does_not_load(self):
        from c64cast.sid.waveform import WaveformScene

        self._write("fits.sid", b"junk")
        for name in ("misfit.sid", "other_misfit.sid"):
            self._write(name, make_psid())
        scene = WaveformScene(cast(C64Backend, FakeAPI()), audio=None, file=self.dir)
        scene._pick_api.profile = replace(scene._pick_api.profile, host_sid_tune_match="prefer")
        with mock.patch.object(
            scene, "_host_fit_of", side_effect=lambda p: os.path.basename(p) == "fits.sid"
        ):
            scene.prepare_next()
        self.assertTrue(scene.play_next_file())

    def test_a_sid_audio_source_gives_its_build_time_pick_a_turn(self):
        from c64cast.audio.audio_source import SidFileAudioSource

        for name in ("a.sid", "b.sid", "c.sid"):
            self._write(name, make_psid())
        for _ in range(8):
            source = SidFileAudioSource(
                cast(C64Backend, FakeAPI()), self.dir, display_mode=MagicMock(is_bitmapped=False)
            )
            played = set()
            for _ in range(3):
                source._pick_and_load()
                played.add(os.path.basename(source._sid_file))
            self.assertEqual(played, {"a.sid", "b.sid", "c.sid"})

    def test_a_generative_scene_asks_its_audio_source(self):
        from c64cast.audio.audio_source import SidFileAudioSource

        self._write("a.sid", make_psid())
        for count, expected in ((1, False), (2, True)):
            if count == 2:
                self._write("b.sid", make_psid())
            source = SidFileAudioSource(
                cast(C64Backend, FakeAPI()),
                self.dir,
                display_mode=MagicMock(is_bitmapped=False),
            )
            scene = SourceScene(mock_backend(), None, MagicMock(), MagicMock(), source, "art")
            self.assertIs(scene.play_next_file(), expected)
            self.assertIs(scene.is_done, expected)


if __name__ == "__main__":
    unittest.main()
