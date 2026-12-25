"""`[color].hardware_palette_shots`: the split blind push in c64cast.hw.uci,
the stretch tracker in c64cast.video.palette_shots, and the pusher in
c64cast.hw.hardware_palette that times one to the other."""

from __future__ import annotations

import threading
import time
import unittest
from functools import partial
from typing import cast
from unittest import mock

import numpy as np
from _fakes import mock_backend
from test_hardware_palette import (
    MACHINE,
    PaletteSwapTestCase,
    _FakeApi,
    _mock_control,
    _warm_image,
)
from test_uci import PALETTE_BYTES, PALETTE_RGB, _FakeUltimate

from c64cast.audio.audio import AudioStreamer
from c64cast.audio.sampler import UltimateAudioSampler
from c64cast.hw import hardware_palette as hp
from c64cast.hw import uci
from c64cast.hw.api import Ultimate64API
from c64cast.video import palette
from c64cast.video import palette_shots as ps
from c64cast.video.modes import BitmapDisplayMode
from c64cast.video.modes_irq import (
    KAWARI_PALETTE_CUE,
    PALETTE_CUE_STATE_ADDR,
    PALETTE_CUE_STATE_LEN,
    ULTIMATE_PALETTE_CUE,
)

FPS = 25.0


class _Stop:
    def __init__(self, after: int) -> None:
        self.calls = 0
        self.after = after

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls > self.after


class BlindPushTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(uci.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_load_puts_the_command_in_the_fifo_without_pushing_or_reading(self):
        device = _FakeUltimate(reply=b"")
        self.assertTrue(uci.load_palette(device, PALETTE_RGB, stop=lambda: False))
        self.assertEqual(device.commands, [0x04, 0x52, *PALETTE_BYTES])
        self.assertEqual(device.control_writes, [])
        self.assertEqual(device._reads, 0)

    def test_load_trickles_five_bytes_a_flush(self):
        device = _FakeUltimate(reply=b"")
        uci.load_palette(device, PALETTE_RGB, stop=lambda: False)
        self.assertEqual(device.flushes, 10)
        self.assertEqual(self.sleep.call_count, 10)
        self.sleep.assert_called_with(uci.LOAD_GAP_S)

    def test_a_stopped_load_says_so_and_writes_no_more(self):
        device = _FakeUltimate(reply=b"")
        self.assertFalse(uci.load_palette(device, PALETTE_RGB, stop=_Stop(after=3)))
        self.assertEqual(len(device.commands), 3 * uci.LOAD_CHUNK_BYTES)

    def test_go_then_ack_runs_the_command_and_frees_the_interface_unread(self):
        device = _FakeUltimate(reply=b"")
        uci.load_palette(device, PALETTE_RGB, stop=lambda: False)
        flushes = device.flushes
        uci.go(device)
        self.assertEqual(device.flushes, flushes)
        device.state = 0x20  # the firmware has finished the command
        uci.ack(device)
        self.assertEqual(device.control_writes, [uci.CONTROL_PUSH_CMD, uci.CONTROL_NEXT_DATA])
        self.assertTrue(device.released)
        self.assertEqual(device._reads, 0)

    def test_refuses_a_palette_that_is_not_sixteen_triples(self):
        with self.assertRaises(ValueError):
            uci.load_palette(_FakeUltimate(), PALETTE_RGB[:15], stop=lambda: False)


def _solid(bgr, noise: int = 0, seed: int = 0) -> np.ndarray:
    img = np.empty((60, 80, 3), np.int16)
    img[:] = bgr
    if noise:
        img += np.random.default_rng(seed).integers(-noise, noise + 1, img.shape, dtype=np.int16)
    return np.clip(img, 0, 255).astype(np.uint8)


RED = (40, 40, 200)
DIM_RED = tuple(round(v * 0.3) for v in RED)
BLUE = (200, 60, 30)
# Farther from every machine color than HARDWARE_PALETTE_MISS_DISTANCE.
GOLD = (30, 200, 240)


class _Recorder:
    """Collects the stretches handed over, fitting each one as the pusher
    would, so the tracker can measure drift against it."""

    def __init__(self) -> None:
        self.ready: list[ps.PaletteShot] = []

    def __call__(self, shot: ps.PaletteShot) -> None:
        table = palette.derive_hardware_palette(shot.frames, MACHINE)
        assert table is not None
        shot.fitted(table, palette.hardware_palette_baseline(shot.frames, table))
        self.ready.append(shot)


def _track(
    frames,
    min_stretch_s: float = 1.3,
    *,
    lead_s: float | None = None,
    ready_ahead_s: float = 0.5,
) -> tuple[list[float], _Recorder, ps.PaletteShotTracker]:
    """`lead_s` is how far the decode runs ahead of the picture; None is a
    picture that has not started."""
    rec = _Recorder()
    tracker = ps.PaletteShotTracker(
        lambda f: f, rec, min_stretch_s=min_stretch_s, ready_ahead_s=ready_ahead_s
    )
    starts = []
    for i, f in enumerate(frames):
        pts = i / FPS
        found = tracker.observe(pts, f, None if lead_s is None else pts - lead_s)
        if found is not None:
            starts.append(found[0])
    return starts, rec, tracker


def _frames(*parts) -> list[np.ndarray]:
    out = []
    for color, seconds in parts:
        out += [_solid(color, noise=6, seed=len(out) + i) for i in range(int(seconds * FPS))]
    return out


class HardwarePaletteErrorTest(unittest.TestCase):
    def test_dark_pixels_do_not_count(self):
        red = _solid(RED)
        half_dark = red.copy()
        half_dark[:, :40] = palette.HARDWARE_PALETTE_DARK_LEVEL
        self.assertAlmostEqual(
            palette.hardware_palette_error(half_dark, MACHINE).mean,
            palette.hardware_palette_error(red, MACHINE).mean,
            places=4,
        )

    def test_missed_is_the_share_of_lit_pixels_far_from_every_color(self):
        frame = _solid(MACHINE[2])
        frame[:, :20] = GOLD
        frame[:, 20:40] = palette.HARDWARE_PALETTE_DARK_LEVEL
        self.assertAlmostEqual(
            palette.hardware_palette_error(frame, MACHINE).missed, 1 / 3, places=2
        )

    def test_a_frame_with_nothing_lit_has_no_error(self):
        dark = _solid((palette.HARDWARE_PALETTE_DARK_LEVEL,) * 3)
        self.assertEqual(palette.hardware_palette_error(dark, MACHINE), (0.0, 0.0))


class PaletteShotTrackerTest(unittest.TestCase):
    def test_the_first_frame_and_each_cut_start_a_stretch(self):
        starts, rec, _ = _track(_frames((RED, 3), (BLUE, 3), (RED, 3)))
        self.assertEqual(starts, [0.0, 3.0, 6.0])
        self.assertTrue(rec.ready[0].starts_over)
        self.assertFalse(rec.ready[1].starts_over)

    def test_a_stretch_is_fitted_to_its_first_two_seconds(self):
        _, rec, _ = _track(_frames((RED, 3), (BLUE, 3)))
        self.assertEqual(len(rec.ready[0].frames), int(ps.FIT_S * FPS))

    def test_a_stretch_due_on_screen_soon_is_handed_over_with_the_frames_it_has(self):
        _, rec, _ = _track(_frames((RED, 3), (BLUE, 3)), lead_s=1.0, ready_ahead_s=0.4)
        blue = rec.ready[1]
        self.assertEqual(blue.pts, 3.0)
        # Handed over at the frame decoded when the picture reached 2.6 s.
        self.assertEqual(len(blue.frames), int(0.6 * FPS) + 1)

    def test_a_stretch_already_due_is_handed_over_on_its_next_frame(self):
        _, rec, _ = _track(_frames((RED, 3), (BLUE, 3)), lead_s=0.2, ready_ahead_s=0.4)
        window = ps.AdaptiveCutDetector(ratio=ps.SHOT_CUT_RATIO).window
        self.assertEqual(len(rec.ready[1].frames), window + 2)

    def test_before_the_picture_starts_a_stretch_takes_its_full_fit(self):
        _, rec, _ = _track(_frames((RED, 3), (BLUE, 3)), ready_ahead_s=10.0)
        self.assertEqual(len(rec.ready[0].frames), int(ps.FIT_S * FPS))

    def test_a_stalled_decode_hands_the_first_stretch_over_with_the_frames_it_has(self):
        _, rec, tracker = _track(_frames((RED, 1)))
        self.assertEqual(rec.ready, [])
        tracker.decode_stalled()
        tracker.decode_stalled()
        self.assertEqual([len(s.frames) for s in rec.ready], [int(FPS)])

    def test_a_stalled_decode_leaves_a_later_stretch_collecting(self):
        _, rec, tracker = _track(_frames((RED, 1), (BLUE, 0.5)), min_stretch_s=0.5)
        tracker.decode_stalled()
        self.assertEqual([s.pts for s in rec.ready], [0.0])

    def test_a_decode_stalled_before_its_first_frame_hands_nothing_over(self):
        _, rec, tracker = _track([])
        tracker.decode_stalled()
        self.assertEqual(rec.ready, [])

    def test_ready_ahead_s_covers_the_load_and_the_fit(self):
        self.assertAlmostEqual(
            ps.ready_ahead_s(hp.UltimatePaletteWriter.load_time_s), 1.2 + ps.FIT_ALLOWANCE_S
        )

    def test_a_shot_shorter_than_a_load_keeps_the_colors_before(self):
        starts, _, _ = _track(_frames((RED, 3), (BLUE, 1), (RED, 3)))
        self.assertEqual(starts, [0.0, 3.0])

    def test_the_shortest_stretch_follows_the_writers_load_time(self):
        frames = _frames((RED, 3), (BLUE, 1), (RED, 3))
        quick = ps.min_stretch_s(0.02)
        starts, _, _ = _track(frames, min_stretch_s=quick)
        self.assertEqual(starts, [0.0, 3.0, 4.0])

    def test_min_stretch_s_covers_the_turnaround_and_keeps_a_floor(self):
        self.assertAlmostEqual(ps.min_stretch_s(1.2), 1.3)
        self.assertEqual(ps.min_stretch_s(0.02), ps.MIN_STRETCH_FLOOR_S)

    def test_a_short_shot_is_handed_over_with_the_frames_it_has(self):
        _, rec, tracker = _track(_frames((RED, 1.5), (BLUE, 3)))
        self.assertEqual(len(rec.ready[0].frames), int(1.5 * FPS))

    def test_a_fade_the_cut_detector_misses_starts_a_stretch_on_drift(self):
        fade = int(1.0 * FPS)
        frames = _frames((RED, 3))
        for k in range(fade):
            t = (k + 1) / fade
            dim = tuple(round(v * (1 - 0.7 * t)) for v in RED)
            frames.append(_solid(dim, noise=6, seed=1000 + k))
        frames += _frames((DIM_RED, 3))
        starts, _, _ = _track(frames)
        self.assertEqual(len(starts), 2, starts)
        self.assertGreaterEqual(starts[1], 3.0)
        self.assertLess(starts[1], 4.0)

    def test_without_the_drift_check_that_fade_is_one_stretch(self):
        frames = _frames((RED, 3))
        for k in range(int(FPS)):
            dim = tuple(round(v * (1 - 0.7 * (k + 1) / FPS)) for v in RED)
            frames.append(_solid(dim, noise=6, seed=1000 + k))
        frames += _frames((DIM_RED, 3))
        with mock.patch.object(ps.PaletteShotTracker, "_drifted", return_value=False):
            starts, _, _ = _track(frames)
        self.assertEqual(starts, [0.0])

    def test_a_subject_growing_on_black_starts_a_stretch_on_drift(self):
        frames = [_solid(BLUE, noise=40, seed=i) for i in range(int(3 * FPS))]
        for k in range(int(FPS)):
            frames.append((frames[k].astype(np.float32) * (1 - (k + 1) / FPS)).astype(np.uint8))
        frames += [_solid((0, 0, 0)) for _ in range(int(3 * FPS))]
        grow = int(4 * FPS)
        for k in range(grow):
            frame = _solid((0, 0, 0))
            side = 3 + 11 * k // grow
            frame[24 : 24 + side, 34 : 34 + side] = RED
            frames.append(frame)
        starts, _, _ = _track(frames)
        self.assertGreaterEqual(starts[-1], 7.0, starts)

    def test_a_new_color_too_small_to_move_the_mean_starts_a_stretch(self):
        frames = _frames((BLUE, 6))
        for f in frames[int(3 * FPS) :]:
            f[20:25, 30:40] = GOLD
        starts, rec, _ = _track(frames)
        self.assertEqual(len(starts), 2, starts)
        self.assertGreaterEqual(starts[1], 3.0)
        fit = rec.ready[1].fit
        assert fit is not None
        self.assertEqual(palette.hardware_palette_error(frames[-1], fit[0]).missed, 0.0)

    def test_a_cut_just_after_a_drift_start_moves_the_start_to_the_cut(self):
        frames = _frames((RED, 3))
        for k in range(10):
            dim = tuple(round(v * (1 - 0.07 * (k + 1))) for v in RED)
            frames.append(_solid(dim, noise=6, seed=1000 + k))
        cut_pts = len(frames) / FPS
        frames += _frames((BLUE, 3))
        starts, rec, _ = _track(frames)
        self.assertEqual(starts[-1], cut_pts, starts)
        self.assertEqual([s.pts for s in rec.ready], [0.0, cut_pts])
        moved = rec.ready[1]
        self.assertFalse(moved.drifted)
        self.assertEqual(len(moved.frames), int(ps.FIT_S * FPS))
        fit = moved.fit
        assert fit is not None
        self.assertLess(palette.hardware_palette_error(frames[-1], fit[0]).mean, 10.0)

    def test_steady_frames_never_drift(self):
        starts, _, _ = _track(_frames((RED, 8)))
        self.assertEqual(starts, [0.0])

    def test_a_last_shot_shorter_than_the_fit_is_handed_over_when_the_input_ends(self):
        _, rec, tracker = _track(_frames((RED, 3), (BLUE, 1.8)), lead_s=6.0)
        tracker.input_ended()
        self.assertEqual([s.pts for s in rec.ready], [0.0, 3.0])
        self.assertEqual(len(rec.ready[1].frames), int(1.8 * FPS))

    def test_a_seek_after_the_input_ended_hands_over_only_its_own_stretch(self):
        _, rec, tracker = _track(_frames((RED, 3), (BLUE, 1)), lead_s=6.0)
        tracker.input_ended()
        tracker.restart(None)
        tracker.observe(1.0, _solid(RED))
        tracker.input_ended()
        self.assertEqual(
            [(s.pts, s.starts_over) for s in rec.ready], [(0.0, True), (3.0, False), (1.0, True)]
        )

    def test_a_restart_starts_over_on_the_next_frame(self):
        _, rec, tracker = _track(_frames((RED, 3)))
        tracker.restart(None)
        found = tracker.observe(10.0, _solid(RED))
        assert found is not None
        self.assertEqual(found[0], 10.0)
        self.assertTrue(found[1].starts_over)


class _FakeControl:
    """The HardwarePalette surface ShotPusher drives, recording the order."""

    channel_bits = 8

    def __init__(self) -> None:
        self.machine_palette = MACHINE.copy()
        self.calls: list[str] = []
        self.adopted: list[np.ndarray] = []
        self.load_ok = True
        self.adopt_ok = True
        self.ack_wait_s = uci.ACK_DELAY_S
        # Each call's `cued`, so a test sees which way the pusher drove it.
        self.cued: list[bool] = []

    def ack_delay_s(self, cued: bool) -> float:
        self.cued.append(cued)
        return self.ack_wait_s

    def load(self, table, stop) -> bool:
        self.calls.append("load")
        return self.load_ok and not stop()

    def adopt(self, table) -> bool:
        self.calls.append("adopt")
        self.adopted.append(table)
        return self.adopt_ok

    def go(self, cued: bool) -> None:
        self.cued.append(cued)
        self.calls.append("go")

    def ack(self, cued: bool) -> None:
        self.cued.append(cued)
        self.calls.append("ack")

    def abort(self, cued: bool) -> None:
        self.cued.append(cued)
        self.calls.append("abort")


class CueingShotPusherTest(unittest.TestCase):
    """A machine whose swap IRQ starts the copy is cued on the frame that
    carries the push."""

    def setUp(self):
        self.control = _FakeControl()
        self.pusher = hp.ShotPusher(
            cast(hp.HardwarePalette, self.control), lambda: self.control.calls.append("cue")
        )
        self.pusher.start()
        self.addCleanup(self.pusher.stop)

    def test_the_frame_that_carries_the_push_is_cued_after_the_adopt(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.assertTrue(self.pusher.before_render(shot))
        self.assertEqual(self.control.calls, ["load", "adopt", "cue"])

    def test_the_writer_is_told_the_push_is_cued(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.pusher.before_render(shot)
        self.pusher.after_render()
        self.assertTrue(_until(lambda: "ack" in self.control.calls))
        self.pusher.ready(_shot(BLUE, 3.0))
        self.assertTrue(_until(lambda: self.control.calls.count("load") == 2))
        self.pusher.stop()
        self.assertIn("abort", self.control.calls)
        self.assertEqual(set(self.control.cued), {True})

    def test_a_frame_without_a_push_is_not_cued(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.pusher.wait_loaded(5.0)
        self.assertFalse(self.pusher.before_render(None))
        self.assertNotIn("cue", self.control.calls)

    def test_a_refused_adopt_is_not_cued(self):
        self.control.adopt_ok = False
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.pusher.wait_loaded(5.0)
        self.assertFalse(self.pusher.before_render(shot))
        self.assertNotIn("cue", self.control.calls)


def _shot(color, pts: float, **kw) -> ps.PaletteShot:
    shot = ps.PaletteShot(pts, **kw)
    shot.frames = [_solid(color, noise=6, seed=s) for s in range(5)]
    return shot


def _until(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return False


class ShotPusherTest(unittest.TestCase):
    def setUp(self):
        self.control = _FakeControl()
        self.pusher = hp.ShotPusher(cast(hp.HardwarePalette, self.control))
        self.pusher.start()
        self.addCleanup(self.pusher.stop)

    def test_loads_ahead_and_pushes_after_the_first_frame_renders(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.assertEqual(self.control.calls, ["load"])
        self.assertTrue(self.pusher.before_render(shot))
        self.assertEqual(self.control.calls, ["load", "adopt"])
        fit = shot.fit
        assert fit is not None
        np.testing.assert_array_equal(self.control.adopted[0], fit[0])
        self.pusher.after_render()
        self.assertTrue(_until(lambda: self.control.calls == ["load", "adopt", "go", "ack"]))

    def test_the_writer_is_told_the_push_is_not_cued(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.pusher.before_render(shot)
        self.pusher.after_render()
        self.assertTrue(_until(lambda: "ack" in self.control.calls))
        self.pusher.ready(_shot(BLUE, 3.0))
        self.assertTrue(_until(lambda: self.control.calls.count("load") == 2))
        self.pusher.stop()
        self.assertIn("abort", self.control.calls)
        self.assertEqual(set(self.control.cued), {False})

    def test_the_next_table_loads_only_after_the_ack(self):
        first, second = _shot(RED, 0.0), _shot(BLUE, 3.0)
        self.pusher.ready(first)
        self.pusher.ready(second)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        time.sleep(0.05)
        self.assertEqual(self.control.calls, ["load"])
        self.pusher.before_render(first)
        self.pusher.after_render()
        self.assertTrue(_until(lambda: self.control.calls.count("load") == 2))
        self.assertEqual(self.control.calls, ["load", "adopt", "go", "ack", "load"])

    def test_a_table_loaded_after_its_frame_is_pushed_on_a_later_one(self):
        shot = _shot(RED, 0.0)
        self.assertFalse(self.pusher.before_render(shot))
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.assertTrue(self.pusher.before_render(None))

    def test_other_frames_carry_no_push(self):
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.pusher.wait_loaded(5.0)
        self.assertFalse(self.pusher.before_render(None))
        self.assertTrue(self.pusher.before_render(shot))
        self.pusher.after_render()
        self.assertFalse(self.pusher.before_render(None))

    def test_a_loaded_table_whose_stretch_has_passed_is_dropped(self):
        first, second = _shot(RED, 0.0), _shot(BLUE, 3.0)
        self.pusher.ready(first)
        self.pusher.ready(second)
        self.pusher.wait_loaded(5.0)
        self.assertFalse(self.pusher.before_render(second))
        self.assertTrue(_until(lambda: self.control.calls.count("load") == 2))
        self.assertEqual(self.control.calls, ["load", "abort", "load"])
        self.assertTrue(self.pusher.before_render(None))
        fit = second.fit
        assert fit is not None
        np.testing.assert_array_equal(self.control.adopted[0], fit[0])

    def test_a_seek_drops_a_table_loading_from_before_it_ahead_of_any_frame(self):
        loading, gate = threading.Event(), threading.Event()
        load = self.control.load

        def held_load(table, stop):
            if not loading.is_set():
                loading.set()
                gate.wait(5.0)
            return load(table, stop)

        self.control.load = held_load  # type: ignore[method-assign]
        self.pusher.ready(_shot(RED, 0.0))
        self.assertTrue(loading.wait(5.0))
        after = _shot(BLUE, 20.0, starts_over=True)
        self.pusher.ready(after)
        gate.set()
        self.assertTrue(_until(lambda: self.control.calls == ["load", "abort", "load"]))
        self.assertTrue(self.pusher.before_render(after))
        fit = after.fit
        assert fit is not None
        np.testing.assert_array_equal(self.control.adopted[0], fit[0])

    def test_a_table_is_fitted_to_the_bits_its_machine_shows(self):
        self.control.channel_bits = 6
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        fit = shot.fit
        assert fit is not None
        shown = {round(q * 255 / 63) for q in range(64)}
        self.assertLessEqual(set(np.unique(fit[0]).tolist()), shown)

    def test_the_ack_waits_the_writers_ack_delay(self):
        self.control.ack_wait_s = 30.0
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.pusher.before_render(shot)
        self.pusher.after_render()
        self.assertTrue(_until(lambda: "go" in self.control.calls))
        time.sleep(0.2)
        self.assertNotIn("ack", self.control.calls)

    def test_a_failed_load_is_aborted_and_not_pushed(self):
        self.control.load_ok = False
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(_until(lambda: "abort" in self.control.calls))
        self.assertFalse(self.pusher.before_render(shot))

    def test_no_table_loads_between_the_push_and_its_ack(self):
        later = _shot(BLUE, 3.0)

        def go_while_the_next_stretch_comes_in(cued: bool):
            self.control.calls.append("go")
            self.pusher.ready(later)
            _until(lambda: self.control.calls.count("load") == 2, timeout_s=0.5)

        self.control.go = go_while_the_next_stretch_comes_in  # type: ignore[method-assign]
        shot = _shot(RED, 0.0)
        self.pusher.ready(shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.assertTrue(self.pusher.before_render(shot))
        self.pusher.after_render()
        self.assertTrue(_until(lambda: self.control.calls.count("load") == 2))
        self.assertEqual(self.control.calls, ["load", "adopt", "go", "ack", "load"])

    def test_stop_drops_a_loaded_table(self):
        self.pusher.ready(_shot(RED, 0.0))
        self.pusher.wait_loaded(5.0)
        self.pusher.stop()
        self.assertEqual(self.control.calls, ["load", "abort"])

    def test_stop_with_nothing_outstanding_writes_nothing(self):
        self.pusher.stop()
        self.assertEqual(self.control.calls, [])


class BlindControlTest(PaletteSwapTestCase):
    def setUp(self):
        super().setUp()
        palette.set_host_palette(palette.C64_WIKI_PALETTE_BGR, name="c64-wiki")
        self.api = _FakeApi()
        api = cast(Ultimate64API, self.api)
        self.control = hp.HardwarePalette(api, hp.UltimatePaletteWriter(api), MACHINE)
        self.table = MACHINE.copy()
        self.table[8] = (30, 95, 175)

    def test_adopt_points_the_quantizer_at_the_table(self):
        self.assertTrue(self.control.adopt(self.table))
        np.testing.assert_array_equal(palette.C64_PALETTE_BGR, self.table)
        self.assertTrue(palette.host_palette_is_fitted())

    def test_a_link_failure_turns_pushing_off(self):
        with (
            mock.patch.object(hp.uci, "load_palette", side_effect=OSError("link down")),
            self.assertLogs("c64cast.hw.hardware_palette", level="WARNING"),
        ):
            self.assertFalse(self.control.load(self.table, lambda: False))
        self.assertFalse(self.control.adopt(self.table))
        np.testing.assert_array_equal(palette.C64_PALETTE_BGR, palette.C64_WIKI_PALETTE_BGR)

    def test_a_link_failure_after_a_shot_showed_puts_the_machines_table_back(self):
        self.control.adopt(self.table)
        calls = mock.Mock()
        calls.go.side_effect = OSError("link down")
        calls.set_palette_rgb.return_value = True
        with (
            mock.patch.object(hp.uci, "go", calls.go),
            mock.patch.object(hp.uci, "abort", calls.abort),
            mock.patch.object(hp.uci, "set_palette_rgb", calls.set_palette_rgb),
            mock.patch.object(hp, "_withdraw_cue"),
            self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs,
        ):
            self.control.go(False)
        self.assertEqual([c[0] for c in calls.mock_calls], ["go", "abort", "set_palette_rgb"])
        self.assertEqual(calls.set_palette_rgb.call_args.args[1], hp._to_rgb(MACHINE))
        self.assertIn("own palette for the rest of the run", logs.output[0])
        np.testing.assert_array_equal(palette.C64_PALETTE_BGR, palette.C64_WIKI_PALETTE_BGR)

    def test_a_link_still_down_after_giving_up_puts_the_machines_table_back_once(self):
        self.control.adopt(self.table)
        link_down = OSError("link down")
        with (
            mock.patch.object(hp.uci, "go", side_effect=link_down),
            mock.patch.object(hp.uci, "ack", side_effect=link_down),
            mock.patch.object(hp.uci, "abort", side_effect=link_down),
            mock.patch.object(hp.uci, "set_palette_rgb", return_value=True) as push,
            mock.patch.object(hp, "_withdraw_cue"),
            self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs,
        ):
            self.control.go(False)
            self.control.ack(False)
            self.control.abort(False)
        self.assertEqual(push.call_count, 1)
        self.assertEqual(len(logs.output), 1)

    def test_a_put_back_that_fails_too_says_the_colors_may_be_wrong(self):
        self.control.adopt(self.table)
        with (
            mock.patch.object(hp.uci, "go", side_effect=OSError("link down")),
            mock.patch.object(hp.uci, "abort"),
            mock.patch.object(hp.uci, "set_palette_rgb", return_value=False),
            mock.patch.object(hp, "_withdraw_cue"),
            self.assertLogs("c64cast.hw.hardware_palette", level="WARNING") as logs,
        ):
            self.control.go(False)
        self.assertIn("could not be put back", logs.output[0])

    def test_restore_puts_the_machines_table_back_after_an_adopted_one(self):
        self.control.adopt(self.table)
        with mock.patch.object(hp.uci, "set_palette_rgb", return_value=True) as push:
            with self.assertLogs("c64cast.hw.hardware_palette", level="INFO"):
                self.control.restore()
        push.assert_called_once()


class UltimateWriterCueTest(unittest.TestCase):
    """A cued push is run and answered by the swap IRQ, so the host sends
    neither; withdrawing it clears the cue before the C64 can act on it."""

    def setUp(self):
        self.bus = mock.Mock(spec=uci.MemoryBus)
        self.writer = hp.UltimatePaletteWriter(cast(Ultimate64API, self.bus))

    def _writes(self) -> list[tuple[str, str]]:
        return [c.args for c in self.bus.write_memory.call_args_list]

    def test_a_cued_go_and_ack_send_nothing(self):
        self.writer.go(True)
        self.writer.ack(True)
        self.assertEqual(self._writes(), [])

    def test_an_uncued_go_and_ack_drive_the_interface(self):
        self.writer.go(False)
        self.writer.ack(False)
        self.assertEqual(
            self._writes(),
            [
                (f"{uci.UCI_CONTROL:04X}", f"{uci.CONTROL_PUSH_CMD:02X}"),
                (f"{uci.UCI_CONTROL:04X}", f"{uci.CONTROL_NEXT_DATA:02X}"),
            ],
        )

    def test_a_cued_abort_withdraws_the_cue_before_the_abort(self):
        self.writer.abort(True)
        self.assertEqual(
            self._writes(),
            [
                (f"{PALETTE_CUE_STATE_ADDR:04X}", bytes(PALETTE_CUE_STATE_LEN).hex()),
                (f"{uci.UCI_CONTROL:04X}", f"{uci.CONTROL_ABORT:02X}"),
            ],
        )

    def test_an_uncued_abort_leaves_the_cue_alone(self):
        self.writer.abort(False)
        self.assertEqual(self._writes(), [(f"{uci.UCI_CONTROL:04X}", f"{uci.CONTROL_ABORT:02X}")])

    def test_a_cued_ack_waits_past_the_commit(self):
        self.assertGreater(self.writer.ack_delay_s(True), hp.ARM_TO_COMMIT_S)
        self.assertEqual(self.writer.ack_delay_s(False), uci.ACK_DELAY_S)


class FrameRenderPushTest(unittest.TestCase):
    """process_frame hands the stretch whose first frame it shows to the
    pusher before the render, and owes it `after_render` once the frame's
    writes are out, even when they failed."""

    def setUp(self):
        from test_video import _make_video_scene_stub, _StubSource

        self.shot = ps.PaletteShot(0.0)
        source = _StubSource()
        source.shots = [self.shot]  # type: ignore[list-item]
        self.scene = _make_video_scene_stub(source)
        cast(mock.MagicMock, self.scene.api).delivery_epoch = 0
        self.order: list[str] = []
        pusher = mock.Mock(spec=hp.ShotPusher)
        pusher.before_render.side_effect = lambda shot: self.order.append("before") or True
        pusher.after_render.side_effect = lambda: self.order.append("after")
        self.pusher = pusher
        self.scene._shot_pusher = pusher

    def _show(self, render) -> None:
        from c64cast.scenes import scenes

        with mock.patch.object(scenes, "_render_with_overlays", side_effect=render):
            self.scene.process_frame(0.0)

    def test_the_push_follows_the_frames_writes(self):
        self._show(lambda *a, **_: self.order.append("render"))
        self.pusher.before_render.assert_called_once_with(self.shot)
        self.assertEqual(self.order, ["before", "render", "after"])

    def test_a_failed_render_still_sends_the_push(self):
        from c64cast.hw.backend import LinkError

        def fail(*a, **_):
            self.order.append("render")
            raise LinkError("link down")

        with self.assertRaises(LinkError):
            self._show(fail)
        self.assertEqual(self.order, ["before", "render", "after"])


class VideoShotWiringTest(unittest.TestCase):
    def setUp(self):
        from c64cast.app.config import ColorCfg
        from c64cast.scenes.scenes import VideoScene

        self.control = _mock_control()
        api = mock_backend()
        api.hardware_palette = self.control
        self.mode = mock.MagicMock()
        self.mode.cues_palette_changes = False
        self.mode.quantizer_input.side_effect = lambda img, fitted=None: img
        self.scene = VideoScene(
            api=api,
            audio=None,
            display_mode=self.mode,
            file="https://stub.invalid/clip.mp4",
            color=ColorCfg(hardware_palette="source"),
            setup_progress=False,
        )
        patches = [
            mock.patch("c64cast.scenes.scenes.ensure_pyav", return_value=True),
            mock.patch("c64cast.scenes.scenes.AVFileSource"),
            mock.patch("c64cast.scenes.scenes.prescan_source_color", side_effect=self._prescan),
            mock.patch("c64cast.scenes.scenes.FIRST_SHOT_PALETTE_WAIT_S", 0.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _prescan(self, path, **kw):
        kw["frames"].add(_warm_image())
        return None, None

    def test_setup_tracks_shots_and_teardown_stops_the_pusher(self):
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        source = self.scene.source
        assert source is not None
        self.assertIsInstance(source.shot_tracker, ps.PaletteShotTracker)
        pusher = self.scene._shot_pusher
        assert pusher is not None
        self.scene.teardown()
        self.assertIsNone(self.scene._shot_pusher)
        self.assertFalse(pusher._thread.is_alive())

    def test_shots_are_shaped_for_the_fitted_palette_they_are_fitted_into(self):
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        self.mode.quantizer_input.reset_mock()
        tracker.observe(0.0, _solid(RED))
        self.assertEqual(self.mode.quantizer_input.call_args.kwargs, {"fitted": True})

    def test_the_shortest_stretch_is_the_ultimates(self):
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        frames = _frames((RED, 3), (BLUE, 1), (RED, 3))
        starts = []
        for i, f in enumerate(frames):
            found = tracker.observe(i / FPS, f)
            if found is not None:
                starts.append(found[0])
        self.assertEqual(starts, [0.0, 3.0])

    def _min_stretch_s(self) -> float:
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        return tracker.min_stretch_s

    def test_a_cued_ultimates_shortest_stretch_waits_for_the_c64s_answer(self):
        self._cueing_mode()
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        turnaround = hp.CUED_ANSWER_WAIT_S + hp.UltimatePaletteWriter.load_time_s
        self.assertAlmostEqual(self._min_stretch_s(), ps.min_stretch_s(turnaround))

    def test_an_uncued_ultimates_shortest_stretch_waits_for_the_hosts_ack(self):
        self.mode.name = "petscii"
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        turnaround = uci.ACK_DELAY_S + hp.UltimatePaletteWriter.load_time_s
        self.assertAlmostEqual(self._min_stretch_s(), ps.min_stretch_s(turnaround))

    def test_a_stretch_is_handed_over_in_time_for_the_ultimates_load(self):
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        self.assertEqual(
            tracker._ready_ahead_s, ps.ready_ahead_s(hp.UltimatePaletteWriter.load_time_s)
        )

    def test_shots_are_fitted_to_the_whole_picture_the_demux_thread_kept(self):
        # The demux thread hands the tracker what aspect_mode keeps; "fit"
        # keeps a 16:9 frame whole, so its edges are on screen and in the fit.
        self.scene.aspect_mode = "fit"
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        picture = np.zeros((36, 64, 3), np.uint8)
        found = tracker.observe(0.0, picture)
        assert found is not None
        self.assertEqual(found[1].frames[0].shape, picture.shape)

    def test_sound_held_full_loads_the_first_shot_before_setup_returns(self):
        audio = mock.create_autospec(AudioStreamer, instance=True)
        audio.use_reu_pump = False
        audio.can_stream_to_reu = False
        audio.effective_rate = 12000.0
        self.scene.audio = audio

        def decode_until_the_sound_is_full(**_kw) -> None:
            source = self.scene.source
            assert source is not None
            assert isinstance(source.shot_tracker, ps.PaletteShotTracker)
            for i, frame in enumerate(_frames((RED, 1))):
                source.shot_tracker.observe(i / FPS, frame)
            audio.start_for_external_source.call_args.kwargs["on_held_full"]()

        with (
            mock.patch("c64cast.scenes.scenes.AVFileSource") as source_cls,
            mock.patch("c64cast.scenes.scenes.FIRST_SHOT_PALETTE_WAIT_S", 5.0),
            self.assertLogs("c64cast.scenes.scenes", level="INFO"),
        ):
            source_cls.return_value.start.side_effect = decode_until_the_sound_is_full
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        pusher = self.scene._shot_pusher
        assert pusher is not None
        self.assertTrue(pusher.wait_loaded(0.0))

    def test_a_held_sampler_tells_the_tracker_too(self):
        audio = mock.create_autospec(UltimateAudioSampler, instance=True)
        self.scene.audio = audio
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        source = self.scene.source
        assert source is not None
        tracker = source.shot_tracker
        assert isinstance(tracker, ps.PaletteShotTracker)
        audio.start.assert_called_once_with(
            hold=True, on_held_full=tracker.decode_stalled, on_prefill=None
        )

    def test_off_keeps_one_palette_per_video(self):
        self.scene._color.hardware_palette_shots = False
        self.scene.setup()
        self.assertIsNone(self.scene._shot_pusher)
        self.scene.teardown()

    def _cueing_mode(self) -> mock.MagicMock:
        mode = mock.MagicMock(spec=BitmapDisplayMode)
        mode.quantizer_input.side_effect = lambda img, fitted=None: img
        mode.cues_palette_changes = True
        self.scene.display_mode = mode
        return mode

    def _as_kawari(self) -> None:
        self.control.frame_cue = KAWARI_PALETTE_CUE
        self.control.goes_from_host = False

    def _assert_cued_with(self, mode: mock.MagicMock, cue: int) -> None:
        pusher = self.scene._shot_pusher
        assert pusher is not None
        assert isinstance(pusher._cue, partial)
        self.assertEqual((pusher._cue.func, pusher._cue.args), (mode.cue_palette_change, (cue,)))

    def test_a_kawari_is_handed_the_double_buffers_cue(self):
        mode = self._cueing_mode()
        self._as_kawari()
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        self._assert_cued_with(mode, KAWARI_PALETTE_CUE)

    def test_an_ultimate_is_handed_the_double_buffers_cue(self):
        mode = self._cueing_mode()
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        self._assert_cued_with(mode, ULTIMATE_PALETTE_CUE)

    def test_an_ultimate_without_a_double_buffer_goes_from_the_host(self):
        self.mode.name = "petscii"
        with self.assertLogs("c64cast.scenes.scenes", level="INFO"):
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        pusher = self.scene._shot_pusher
        assert pusher is not None
        self.assertIsNone(pusher._cue)

    def test_a_kawari_without_a_double_buffer_keeps_one_palette(self):
        self._as_kawari()
        self.mode.name = "petscii"
        with self.assertLogs("c64cast.scenes.scenes", level="INFO") as cm:
            self.scene.setup()
        self.addCleanup(self.scene.teardown)
        self.assertIsNone(self.scene._shot_pusher)
        self.assertTrue(any("double-buffered" in r.getMessage() for r in cm.records))

    def test_a_machine_whose_writer_cannot_follow_shots_keeps_one_palette(self):
        self.control.follows_shots = False
        self.scene.setup()
        self.assertIsNone(self.scene._shot_pusher)
        self.scene.teardown()


if __name__ == "__main__":
    unittest.main()
