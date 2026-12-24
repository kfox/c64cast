"""scripts/diags/_offline_video.py decodes a clip the way playback does; the
offline mhires and cut-detection tools all read their frames through it."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from c64cast.app.config import ColorCfg
from c64cast.video.video import ensure_pyav

WIDE = (640, 360)
CLIP_FPS = 25


def _wide_image() -> np.ndarray:
    img = np.zeros((WIDE[1], WIDE[0], 3), np.uint8)
    img[..., 0] = np.linspace(0, 255, WIDE[0], dtype=np.uint8)[None, :]
    img[..., 1] = 160
    return img


def _write_wide_clip(path: str, frames: int = 3) -> None:
    _write_clip(path, [_wide_image()] * frames)


def _moving_bar(frames: int) -> list[np.ndarray]:
    images = []
    for n in range(frames):
        img = np.full((WIDE[1], WIDE[0], 3), 60, np.uint8)
        img[:, 40 + 40 * n : 100 + 40 * n] = 200
        images.append(img)
    return images


def _tinted(frames: int, channel: int) -> list[np.ndarray]:
    """A still of ramps in one BGR channel over gray."""
    img = np.full((WIDE[1], WIDE[0], 3), 40, np.uint8)
    img[..., channel] = np.linspace(40, 230, WIDE[0], dtype=np.uint8)[None, :]
    return [img] * frames


def _restore_palette_after(case: unittest.TestCase) -> None:
    from c64cast.video import palette

    colors, name = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
    case.addCleanup(lambda: palette.set_host_palette(colors, name=name))


def _write_clip(path: str, images: list[np.ndarray]) -> None:
    import av

    container = av.open(path, "w")
    try:
        stream = container.add_stream("mpeg4", rate=CLIP_FPS)
        stream.codec_context.width, stream.codec_context.height = WIDE
        stream.codec_context.pix_fmt = "yuv420p"
        for img in images:
            frame = av.VideoFrame.from_ndarray(img[..., ::-1].copy(), "rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    finally:
        container.close()


def _aspect(img: np.ndarray) -> float:
    h, w = img.shape[:2]
    return w / h


@unittest.skipUnless(ensure_pyav(), "PyAV (video extra) not installed")
class IterFramesTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "wide.mp4")
        _write_wide_clip(self.path)

    def test_crop_trims_each_frame_to_the_screen(self):
        from scripts.diags._offline_video import ASPECT, iter_frames

        ticks = list(iter_frames(self.path, aspect_mode="crop"))
        self.assertTrue(ticks)
        self.assertAlmostEqual(_aspect(ticks[0].frame), ASPECT, delta=0.02)

    def test_an_interpolation_override_trims_the_same_way(self):
        from scripts.diags._offline_video import ASPECT, iter_frames

        ticks = list(iter_frames(self.path, interpolation="AREA", aspect_mode="crop"))
        self.assertTrue(ticks)
        self.assertAlmostEqual(_aspect(ticks[0].frame), ASPECT, delta=0.02)

    def test_fit_frames_keep_the_whole_picture(self):
        from scripts.diags._offline_video import iter_frames

        ticks = list(iter_frames(self.path, reference=True, aspect_mode="fit"))
        self.assertAlmostEqual(_aspect(ticks[0].frame), WIDE[0] / WIDE[1], delta=0.02)
        reference = ticks[0].reference
        assert reference is not None
        self.assertEqual(reference.shape[:2], (200, 320))
        self.assertEqual(int(reference[0].max()), 0)
        self.assertGreater(int(reference[100].max()), 0)


class OfflineVideoFramingTest(unittest.TestCase):
    def setUp(self):
        from c64cast.video import palette

        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))

    def test_a_wide_picture_is_letterboxed_and_its_mask_leaves_out_the_bars(self):
        from scripts.diags._offline_video import OfflineVideo, picture

        renderer = OfflineVideo(aspect_mode="fit")
        renderer.show(picture(_wide_image(), "fit"), 0.0)
        mask = renderer.picture_mask
        self.assertEqual(mask.shape, (200, 320))
        self.assertFalse(mask[0].any())
        self.assertFalse(mask[-1].any())
        self.assertTrue(mask[100].all())
        self.assertEqual(int(renderer.render()[0].max()), 0)

    def test_a_cropped_picture_fills_the_screen(self):
        from scripts.diags._offline_video import OfflineVideo, picture

        renderer = OfflineVideo(aspect_mode="crop")
        renderer.show(picture(_wide_image(), "crop"), 0.0)
        self.assertTrue(renderer.picture_mask.all())

    def test_the_default_colors_get_the_online_fit(self):
        from scripts.diags._offline_video import OfflineVideo

        renderer = OfflineVideo()
        dim = np.tile(np.linspace(40, 120, 640, dtype=np.uint8)[None, :, None], (400, 1, 3))
        renderer.show(dim, 0.0)
        self.assertIsNotNone(renderer.mode._color_fit)


class DisplayTest(unittest.TestCase):
    def setUp(self):
        _restore_palette_after(self)

    def test_hires_keeps_detail_one_pixel_wide_and_mhires_does_not(self):
        from scripts.diags._offline_video import OfflineVideo

        stripes = np.zeros((200, 320, 3), np.uint8)
        stripes[:, ::2] = 255
        for display, one_pixel in (("hires", True), ("mhires", False)):
            with self.subTest(display=display):
                renderer = OfflineVideo(color=ColorCfg(auto_fit=False), display=display)
                renderer.show(stripes, 0.0)
                out = renderer.render()
                self.assertEqual(bool((out[:, ::2] != out[:, 1::2]).any()), one_pixel)
                target = renderer.quantizer_target()
                self.assertEqual(target.shape, (200, 320, 3))
                self.assertEqual(bool((target[:, ::2] != target[:, 1::2]).any()), one_pixel)


@unittest.skipUnless(ensure_pyav(), "PyAV (video extra) not installed")
class CompareCopiesTest(unittest.TestCase):
    """Two copies of one video, and a video whose colors change at a cut."""

    def setUp(self):
        _restore_palette_after(self)
        self.dir = tempfile.mkdtemp()

    def _clip(self, name: str, images: list[np.ndarray]) -> str:
        path = os.path.join(self.dir, name)
        _write_clip(path, images)
        return path

    def _score(self, path: str, **options):
        from scripts.diags import mhires_video_eval as ev

        variant = ev.Variant(
            label="t",
            color={},
            interpolation=None,
            fps=None,
            sigma=1.0,
            still_delta=0.01,
            still_frames=1,
            ema_alpha=None,
            at_cut=[],
            post_cut=1,
            host_palette="u64",
            **options,
        )
        self.addCleanup(cv2.setNumThreads, cv2.getNumThreads())
        return ev.score_clip(ev.Clip(name="t", path=path), variant, [])

    def test_a_copy_stamped_a_frame_early_is_scored_against_the_same_pictures(self):
        moving = _moving_bar(12)
        whole = self._clip("whole.mkv", moving)
        early = self._clip("early.mkv", moving[1:])
        own = self._score(early)
        against = self._score(early, reference=whole)
        self.assertEqual(own["alignment"], {})
        self.assertAlmostEqual(
            against["alignment"]["reference_offset_ms"], 1000 / CLIP_FPS, delta=20.0
        )
        for mine, other in zip(own["rows"], against["rows"], strict=True):
            self.assertAlmostEqual(mine.fid_src, other.fid_src, delta=0.05 * mine.fid_src)

    def test_the_score_is_against_the_reference_not_the_clip(self):
        clip = self._clip("clip.mkv", _moving_bar(4))
        other = self._clip("other.mkv", [255 - img for img in _moving_bar(4)])
        own, against = self._score(clip), self._score(clip, reference=other)
        self.assertGreater(against["rows"][0].fid_src, 2 * own["rows"][0].fid_src)

    def test_each_shot_is_shown_in_colors_fitted_to_it(self):
        from c64cast.video import palette
        from scripts.diags._offline_video import OfflineVideo

        shot = round(2.4 * CLIP_FPS)
        path = self._clip("cut.mkv", _tinted(shot, 0) + _tinted(shot, 2))
        real_install = OfflineVideo.install_palette
        installed: list[np.ndarray] = []

        def record(renderer, table):
            installed.append(table)
            real_install(renderer, table)

        with mock.patch.object(OfflineVideo, "install_palette", record):
            self._score(path, shot_palettes=True)
        self.assertEqual(len(installed), 2)
        blue, red = (table.astype(int) for table in installed)
        self.assertGreater((blue[:, 0] - blue[:, 2]).max(), (red[:, 0] - red[:, 2]).max())
        self.assertGreater((red[:, 2] - red[:, 0]).max(), (blue[:, 2] - blue[:, 0]).max())
        self.assertTrue(np.array_equal(palette.C64_PALETTE_BGR, installed[-1]))


class ScoreArgumentsTest(unittest.TestCase):
    def _refusal(self, *args: str) -> str:
        from scripts.diags import mhires_video_eval as ev

        clips, cuts = (os.path.join(tempfile.mkdtemp(), f"{n}.json") for n in ("clips", "cuts"))
        with open(clips, "w") as fh:
            json.dump([{"name": "t", "path": "still.png"}], fh)
        with open(cuts, "w") as fh:
            json.dump({"t": [0.0]}, fh)
        with self.assertRaises(SystemExit) as cm:
            ev.main(["score", "--clips", clips, "--label", "t", "--cuts", cuts, *args])
        return str(cm.exception)

    def test_an_image_is_refused_under_a_reference(self):
        self.assertIn("not images", self._refusal("--reference", "clip.mkv"))

    def test_hires_has_no_pick_state_to_reset(self):
        refusal = self._refusal("--display", "hires", "--at-cut", "reset")
        self.assertIn("needs --display mhires", refusal)


class AlignmentOffsetTest(unittest.TestCase):
    def test_pictures_that_never_change_are_left_where_they_are(self):
        from scripts.diags import _mhires_metrics as m

        times = np.arange(5) / 25
        still = np.stack([m.thumbnail(_wide_image())] * 5)
        self.assertEqual(m.alignment_offset(times, still, times, still), 0.0)


class MaskedMetricsTest(unittest.TestCase):
    def test_a_mask_scores_only_the_pixels_it_marks(self):
        from scripts.diags import _mhires_metrics as m

        a = np.zeros((200, 320, 3), np.uint8)
        b = a.copy()
        b[:20] = 255
        mask = np.zeros((200, 320), bool)
        mask[40:160] = True
        self.assertGreater(m.oklab_mse(m.oklab(a), m.oklab(b)), 0.0)
        self.assertEqual(m.oklab_mse(m.oklab(a), m.oklab(b), mask), 0.0)
        self.assertLess(m.ssim(m.oklab(a)[..., 0], m.oklab(b)[..., 0]), 1.0)
        self.assertAlmostEqual(m.ssim(m.oklab(a)[..., 0], m.oklab(b)[..., 0], mask), 1.0)

    def test_cells_touched_marks_every_cell_holding_a_masked_pixel(self):
        from scripts.diags import _mhires_metrics as m

        mask = np.zeros((200, 320), bool)
        mask[12, 3] = True
        touched = m.cells_touched(mask)
        self.assertEqual(int(touched.sum()), 1)
        self.assertTrue(touched[1, 0])

    def test_still_cells_count_only_the_picture(self):
        from c64cast.video import palette
        from scripts.diags import mhires_video_eval as ev

        before = palette.C64_PALETTE_BGR.copy(), palette.active_host_palette_name()
        self.addCleanup(lambda: palette.set_host_palette(before[0], name=before[1]))
        still = os.path.join(tempfile.mkdtemp(), "wide.png")
        cv2.imwrite(still, _wide_image())
        variant = ev.Variant(
            label="t",
            color={"auto_fit": False},
            interpolation=None,
            fps=None,
            sigma=1.0,
            still_delta=1.0,
            still_frames=2,
            ema_alpha=None,
            at_cut=[],
            post_cut=1,
            host_palette="pepto",
            aspect_mode="fit",
        )
        (row,) = ev.score_clip(ev.Clip(name="t", path=still), variant, [])["rows"]
        self.assertLess(row.picture_cells, ev.m.CELL_ROWS * ev.m.CELL_COLS)
        self.assertEqual(row.still_cells, row.picture_cells)


if __name__ == "__main__":
    unittest.main()
