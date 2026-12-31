"""Offline state-machine tests for c64cast.app.playlist.

These exercise Playlist with stub Scene + Api objects -- no U64 hardware,
no webcam, no audio device, no real network. The runtime env still needs
numpy/cv2/requests installed because importing the playlist module loads
them transitively (via .api and .scenes); but no actual call into those
libraries happens in these tests.

Run:    python -m unittest discover tests
   or:  python -m unittest tests.test_playlist
"""

# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
from __future__ import annotations

import logging
import os
import pathlib
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from functools import partial
from typing import Any
from unittest import mock

from _fakes import FakeAPI

from c64cast import _midi
from c64cast._midi import MIDI_AVAILABLE
from c64cast.app import playlist_support
from c64cast.app.playlist import SINGLE_SCENE_START_TRIES, Playlist
from c64cast.control.transport import TransportEvent
from c64cast.hw.backend import LinkError
from c64cast.scenes.scenes import OsdState


def arm_deadline(test: unittest.TestCase, seconds: float, fire: Callable[[], None]) -> None:
    """Fire `fire` after `seconds` unless the test ends first.

    A bare `threading.Timer` outlives the test that armed it whenever the run
    it guards finishes early, which is the normal case. What a thread that
    outlives its test does to the run's output is in `tests/_thread_sandbox.py`.
    """
    timer = threading.Timer(seconds, fire)
    test.addCleanup(timer.cancel)
    timer.start()


class FakeScene:
    """Mirrors the bits of Scene that Playlist relies on."""

    def __init__(
        self,
        name,
        frames_until_done=3,
        raise_on_frame=None,
        raise_on_setup=False,
        raise_on_teardown=False,
        prepare_renames_to=None,
        has_other_files=False,
        unplayable_setups=0,
        raising_setups=0,
        freezes=False,
    ):
        self.name = name
        self.display_mode = None
        self.freezes = freezes
        self.held: list[float] = []
        self.is_done = False
        self.duration_s = 30.0
        self.setup_count = 0
        self.teardown_count = 0
        self.frame_count = 0
        self.frames_until_done = frames_until_done
        self.raise_on_frame = raise_on_frame
        self.raise_on_setup = raise_on_setup
        self.raise_on_teardown = raise_on_teardown
        # Mirrors a randomized scene that picks its file in prepare_next():
        # when set, prepare_next() renames the scene so the interstitial
        # built right after reflects the pick.
        self.prepare_renames_to = prepare_renames_to
        self.has_other_files = has_other_files
        self.unplayable_setups = unplayable_setups
        self.raising_setups = raising_setups
        self.prepare_next_count = 0
        self.keep_pick_count = 0
        # A real Scene always has one (scenes.py), and `safe_setup` re-stamps
        # the run's performance-mode gate onto it every lap.
        self.osd = OsdState()

    def freeze(self):
        return self.freezes

    def unfreeze(self, held_s):
        self.held.append(held_s)

    def prepare_next(self):
        self.prepare_next_count += 1
        if self.prepare_renames_to is not None:
            self.name = self.prepare_renames_to

    def keep_pick_for_resetup(self):
        self.keep_pick_count += 1

    def setup(self):
        if self.raise_on_setup:
            raise RuntimeError(f"setup blew up in {self.name}")
        self.setup_count += 1
        if self.setup_count <= self.raising_setups:
            raise ValueError(f"file {self.setup_count} is unusable")
        self.is_done = self.setup_count <= self.unplayable_setups
        self.frame_count = 0

    def play_next_file(self):
        if self.has_other_files:
            self.is_done = True
        return self.has_other_files

    def process_frame(self, current_time):
        self.frame_count += 1
        if self.raise_on_frame is not None and self.frame_count == self.raise_on_frame:
            raise RuntimeError(f"boom at frame {self.frame_count}")
        return self.frame_count < self.frames_until_done

    def teardown(self):
        if self.raise_on_teardown:
            raise RuntimeError(f"teardown blew up in {self.name}")
        self.teardown_count += 1


class FakeApi:
    """A Playlist's backend: the run loop reads `.stats` (for the heartbeat
    and for the profiler's per-frame write counters) and calls
    `.format_write_latency()` on the profiler's emit cadence, and the pause
    path calls the four machine methods below, which record their own names
    on `.calls`.

    Those four are here rather than assigned onto an instance by the test that
    needs them, because `_handle_pause` runs each inside `except Exception:
    log.exception(...)` — so an attribute this fake is missing surfaces as an
    ERROR record printed in the middle of the run, not as a failure.
    """

    def __init__(self):
        self.stats = {
            "writes": 0,
            "skipped": 0,
            "errors": 0,
            "bytes": 0,
        }
        self.calls = []
        self.writes: list[tuple[str, object]] = []
        # A test simulating a lossy link moves these.
        self._delivery_epoch = 0
        self._thread_losses: dict[int, int] = {}
        self.answers = True

    @property
    def delivery_epoch(self) -> int:
        return self._delivery_epoch

    @delivery_epoch.setter
    def delivery_epoch(self, value: int) -> None:
        """A rise is a lost write, charged to the thread that raised it, as
        `write_loss_mark` charges a real backend's losses."""
        ident = threading.get_ident()
        self._thread_losses[ident] = self._thread_losses.get(ident, 0) + max(
            0, value - self._delivery_epoch
        )
        self._delivery_epoch = value

    def write_loss_mark(self) -> int:
        return self._thread_losses.get(threading.get_ident(), 0)

    def writes_lost_since(self, mark: int) -> bool:
        return self.write_loss_mark() != mark

    def format_write_latency(self):
        return None

    # The cut paths release a raster IRQ the last teardown may have leaked,
    # through these: each write lands in `.writes` as (address, value).
    def write_memory(self, address, value):
        self.writes.append((str(address).upper(), value))

    def write_regs(self, address, *values):
        self.writes.append((str(address).upper(), values))

    def link_answers(self):
        return self.answers

    def flush(self):
        pass

    def pause_idle(self):
        self.calls.append("pause_idle")

    def reset(self):
        self.calls.append("reset")

    def run_basic_clear_loop(self):
        self.calls.append("run_basic_clear_loop")

    def disable_case_switch(self):
        self.calls.append("disable_case_switch")


def _transition_factory():
    """Return (factory, counter) — a Playlist interstitial_factory that
    yields a fast 1-frame FakeScene and tallies calls."""
    counter = {"n": 0}

    def factory(name):
        counter["n"] += 1
        return FakeScene(f"trans:{name}", frames_until_done=1)

    return factory, counter


def _await(condition, timeout=5.0):
    """Poll `condition()` until it's true or the deadline passes; return the
    final answer."""
    deadline = time.time() + timeout
    while not condition() and time.time() < deadline:
        time.sleep(0.002)
    return bool(condition())


def _drive(stop, *steps, timeout=5.0):
    """Script the playlist from a watcher thread while pl.run() occupies the
    test thread, then set `stop`. A step returning a bool is a condition to
    await; a step returning None is an action performed once (e.g.
    pl.skip_event.set). Waiting on observables — frame counts, the run loop
    clearing an event — instead of wall-clock windows means a slow box
    changes a test's duration, not its verdict; this generalizes the fix the
    request_jump tests got when a coverage-instrumented CI runner outran
    their 0.2 s guesses. Returns {"ok", "thread"}: join the thread after
    run() and assert "ok" so a timed-out condition fails the test loudly
    instead of silently weakening the assertions that follow."""
    result = {"ok": True}

    def watch():
        try:
            for step in steps:
                first = step()
                if first is None:
                    continue
                if first is not True and not _await(step, timeout=timeout):
                    result["ok"] = False
                    return
        finally:
            stop.set()

    thread = threading.Thread(target=watch, daemon=True)
    result["thread"] = thread
    thread.start()
    return result


class PlaylistTest(unittest.TestCase):
    def _run_until(self, scenes, *conditions, loop=True):
        """Build a playlist over `scenes`, run it on this thread, and stop
        it once every condition has been observed. Returns the interstitial
        counter."""
        api = FakeApi()
        stop_event = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop_event,
            interstitial_factory=factory,
            loop=loop,
        )
        driven = _drive(stop_event, *conditions)
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "watcher timed out awaiting the run conditions")
        return counter

    def test_two_scene_loops_with_transitions(self):
        # Two scenes cycle A → interstitial → B → interstitial → A.
        a = FakeScene("A", frames_until_done=2)
        b = FakeScene("B", frames_until_done=2)
        # Both scenes re-setting-up implies ≥3 interstitials in between, so
        # the counter assertion below is guaranteed once these are observed.
        counter = self._run_until(
            [a, b],
            lambda: a.setup_count > 1,
            lambda: b.setup_count > 1,
        )
        self.assertGreater(a.setup_count, 1, "scene A should re-setup on each playlist cycle")
        self.assertGreater(b.setup_count, 1, "scene B should re-setup on each playlist cycle")
        self.assertGreater(counter["n"], 2, "transitions should fire between cycles")
        # Every setup should be matched by a teardown (except possibly the
        # very last one, which the finally block in run() handles).
        self.assertGreaterEqual(a.teardown_count, a.setup_count - 1)
        self.assertGreaterEqual(b.teardown_count, b.setup_count - 1)

    def test_prepare_next_runs_before_interstitial(self):
        # A randomized scene renames itself in prepare_next(); the
        # interstitial that announces it must capture the renamed value,
        # proving prepare_next ran before the factory read .name.
        captured = []

        def factory(name):
            captured.append(name)
            return FakeScene(f"trans:{name}", frames_until_done=1)

        a = FakeScene("A", frames_until_done=1)
        b = FakeScene("B-spec", frames_until_done=1, prepare_renames_to="B-picked")
        api = FakeApi()
        stop_event = threading.Event()
        pl = Playlist(
            [a, b],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop_event,
            interstitial_factory=factory,
            loop=True,
        )
        driven = _drive(stop_event, lambda: "B-picked" in captured)
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "prepared name never reached the interstitial factory")
        self.assertGreater(
            b.prepare_next_count, 0, "prepare_next must be called on the upcoming scene"
        )
        self.assertIn(
            "B-picked",
            captured,
            "interstitial must announce the prepared name, not the pre-prepare spec",
        )
        self.assertNotIn("B-spec", captured, "the stale pre-prepare name must never reach the card")

    def test_single_scene_skips_interstitial(self):
        # One scene sets Playlist.single_scene, so interstitial_factory must
        # never be called; running until the scene loops makes that a strong
        # negative.
        s = FakeScene("A", frames_until_done=2)
        counter = self._run_until([s], lambda: s.setup_count >= 2)
        self.assertEqual(counter["n"], 0, "interstitial factory must not run in single-scene mode")
        self.assertGreater(s.setup_count, 0, "the single scene must still run")

    def test_single_scene_loops_indefinitely(self):
        # The scene flips is_done after 2 frames; single-scene mode must
        # re-setup it via teardown+setup so it runs again, not just stop.
        s = FakeScene("A", frames_until_done=2)
        self._run_until([s], lambda: s.teardown_count >= 2)
        self.assertGreater(s.setup_count, 1, "scene should re-setup on each loop iteration")
        # Teardown happens on each loop boundary (and once more in finally).
        self.assertGreater(s.teardown_count, 1, "scene should tear down on each loop iteration")

    def _single_scene_playlist(self, scene, *, loop=True):
        stop = threading.Event()
        pl = Playlist(
            [scene],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            loop=loop,
        )
        return pl, stop

    def test_single_scene_skip_plays_another_file(self):
        s = FakeScene("A", frames_until_done=10_000_000, has_other_files=True)
        pl, stop = self._single_scene_playlist(s)
        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.skip_event.set,
            lambda: s.setup_count == 2 and s.frame_count >= 1,
        )
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the skip never set the scene up again")
        self.assertTrue(any("playing another file" in line for line in cap.output), cap.output)

    def test_skip_to_another_file_outlives_loop_false_once(self):
        # The skip plays another file; that file's own end still stops the run.
        s = FakeScene("A", frames_until_done=10_000_000, has_other_files=True)
        pl, stop = self._single_scene_playlist(s, loop=False)

        def end_second_file():
            s.frames_until_done = 0

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.skip_event.set,
            lambda: s.setup_count == 2 and s.frame_count >= 1,
            end_second_file,
            stop.is_set,
        )
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the skip stopped the run, or the next file's end did not")
        self.assertEqual(s.setup_count, 2)
        self.assertTrue(any("finished and loop=False" in line for line in cap.output), cap.output)

    def test_single_scene_tries_another_file_when_one_cannot_start(self):
        s = FakeScene("A", frames_until_done=10_000_000, has_other_files=True, unplayable_setups=2)
        pl, stop = self._single_scene_playlist(s)
        driven = _drive(stop, lambda: s.frame_count >= 1)
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the playable file never ran")
        self.assertFalse(pl.failed_to_start)
        self.assertEqual(s.setup_count, 3)
        self.assertEqual(s.teardown_count, 3)
        self.assertEqual(sum("could not start" in line for line in cap.output), 2)

    def test_single_scene_tries_another_file_when_a_setup_raises(self):
        s = FakeScene("A", frames_until_done=10_000_000, has_other_files=True, raising_setups=2)
        pl, stop = self._single_scene_playlist(s)
        driven = _drive(stop, lambda: s.frame_count >= 1)
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the playable file never ran")
        self.assertFalse(pl.failed_to_start)
        self.assertEqual(s.setup_count, 3)
        self.assertEqual(s.teardown_count, 3)
        self.assertEqual(sum("could not start" in line for line in cap.output), 2)

    def test_single_scene_stops_when_none_of_its_files_start(self):
        s = FakeScene("A", has_other_files=True, unplayable_setups=10_000)
        pl, stop = self._single_scene_playlist(s)
        arm_deadline(self, 5.0, stop.set)
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl.run()
        self.assertTrue(pl.failed_to_start)
        self.assertEqual(s.setup_count, SINGLE_SCENE_START_TRIES)

    def test_a_skip_leaves_a_clip_over_the_single_scene_alone(self):
        # The skip would mark the lap due on a clip's end, not the scene's.
        pl, _ = self._single_scene_playlist(FakeScene("A", has_other_files=True))
        clip = FakeScene("CLIP", has_other_files=True)
        pl.skip_event.set()
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl._apply_frame_events(clip, still_active=True)
        self.assertFalse(clip.is_done)
        self.assertTrue(any("skip ignored" in line for line in cap.output), cap.output)

    def test_a_skip_cuts_the_fades_only_when_it_ends_the_single_scene(self):
        for ends in (True, False):
            with self.subTest(ends=ends):
                scene = FakeScene("A", has_other_files=True)
                if not ends:
                    scene.play_next_file = lambda: True
                pl, _ = self._single_scene_playlist(scene)
                pl.fades.fade_in_remaining = 5
                pl.skip_event.set()
                with self.assertLogs("c64cast.app.playlist", level="INFO"):
                    pl._apply_frame_events(scene, still_active=True)
                self.assertIs(scene.is_done, ends)
                self.assertIs(pl.fades.ended_via_skip, ends)
                self.assertEqual(pl.fades.fade_in_remaining, 0 if ends else 5)

    def test_a_restart_whose_setup_raises_stops_a_single_scene_as_failed(self):
        scene = FakeScene("A")
        pl, _ = self._single_scene_playlist(scene, loop=False)
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl._advance()
            scene.raise_on_setup = True
            pl._set_up_again_after_restart()
            pl.run_one_frame(scene, 0.0)
            pl._advance()
        self.assertTrue(pl.failed_to_start)
        self.assertTrue(pl.stop_event.is_set())

    def test_single_scene_ignores_skip_event(self):
        # Each skip is fired only after the previous one was consumed (the run
        # loop clears the event), so all five provably went through the skip
        # branch and the teardown assertion can be exact.
        s = FakeScene("A", frames_until_done=10_000_000)
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        steps = [lambda: s.frame_count >= 1]
        for _ in range(5):
            steps += [pl.skip_event.set, lambda: not pl.skip_event.is_set()]
        driven = _drive(stop, *steps)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "watcher timed out — a skip was never consumed")
        self.assertEqual(sum("skip ignored" in line for line in cap.output), 5)
        self.assertEqual(
            counter["n"], 0, "interstitial factory must not run on skip in single-scene mode"
        )
        # The scene is never marked done by an ignored skip → it sets up
        # exactly once, and the only teardown is run()'s finally block.
        self.assertEqual(s.setup_count, 1, "single-scene skip must not re-setup the scene")
        self.assertEqual(s.teardown_count, 1, "single-scene skip should not churn teardowns")
        self.assertFalse(
            pl.skip_event.is_set(), "skip event still gets cleared so it doesn't accumulate"
        )

    def test_multi_scene_rotation_starts_each(self):
        scenes = [FakeScene(c, frames_until_done=2) for c in "ABCD"]
        self._run_until(scenes, lambda: all(s.setup_count > 0 for s in scenes))
        for s in scenes:
            self.assertGreater(s.setup_count, 0, f"{s.name} never ran in rotation")

    def test_single_scene_loop_false_exits_after_one_play(self):
        # loop=False + 1 scene: the scene plays once, marks is_done, and the
        # playlist sets stop_event + tears down instead of re-setting-up.
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        s = FakeScene("ONCE", frames_until_done=2)
        pl = Playlist(
            [s],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
            loop=False,
        )
        # Safety timer in case loop=False is broken and this would spin.
        arm_deadline(self, 2.0, stop.set)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        self.assertEqual(s.setup_count, 1, "scene should set up exactly once with loop=False")
        self.assertEqual(
            s.teardown_count,
            1,
            "scene should tear down exactly once (not in the "
            "run() finally — that path's already been taken)",
        )
        self.assertTrue(stop.is_set(), "loop=False end-of-playlist must set stop_event")
        self.assertEqual(counter["n"], 0, "single-scene mode never builds interstitials")
        self.assertTrue(
            any("finished and loop=False" in line for line in cap.output),
            f"expected loop=False exit log, got: {cap.output!r}",
        )

    def test_multi_scene_loop_false_exits_after_one_pass(self):
        # loop=False + N scenes: walk A → B → C → exit (no wrap back to A).
        scenes = [FakeScene(c, frames_until_done=1) for c in "ABC"]
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
            loop=False,
        )
        arm_deadline(self, 2.0, stop.set)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        for s in scenes:
            self.assertEqual(s.setup_count, 1, f"{s.name} should set up exactly once")
            self.assertEqual(s.teardown_count, 1, f"{s.name} should tear down exactly once")
        self.assertTrue(stop.is_set(), "loop=False end-of-playlist must set stop_event")
        self.assertTrue(
            any("playlist finished and loop=False" in line for line in cap.output),
            f"expected loop=False exit log, got: {cap.output!r}",
        )

    def test_loop_true_is_default(self):
        # Not passing loop= at all: the constructor default must be True.
        s = FakeScene("A", frames_until_done=2)
        pl = Playlist(
            [s],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
        )
        self.assertTrue(pl.loop)

    def test_scene_exception_advances_playlist(self):
        bad = FakeScene("BAD", frames_until_done=100, raise_on_frame=2)
        good = FakeScene("GOOD", frames_until_done=2)
        # The scene crash is logged via log.exception — wrap in assertLogs
        # to both capture (silence) the traceback and verify the recovery path.
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            self._run_until([bad, good], lambda: good.setup_count >= 1)
        self.assertTrue(
            any("scene 'BAD' raised; advancing" in line for line in cap.output),
            f"expected scene-crash log, got: {cap.output!r}",
        )
        self.assertGreater(bad.teardown_count, 0, "crashed scene must still be torn down")
        self.assertGreater(good.setup_count, 0, "playlist must advance to next scene after crash")

    def test_teardown_exception_does_not_kill_loop(self):
        bad_td = FakeScene("A", frames_until_done=1, raise_on_teardown=True)
        ok = FakeScene("B", frames_until_done=1)
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            self._run_until([bad_td, ok], lambda: ok.setup_count >= 1)
        self.assertTrue(
            any("teardown of 'A' failed" in line for line in cap.output),
            f"expected teardown-failure log, got: {cap.output!r}",
        )
        self.assertGreater(bad_td.setup_count, 0)
        self.assertGreater(ok.setup_count, 0, "next scene must still start after teardown raises")

    def test_a_scene_whose_setup_raises_is_ended_and_the_playlist_plays_on(self):
        bad = FakeScene("X", raise_on_setup=True)
        good = FakeScene("GOOD", frames_until_done=2)
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            self._run_until([bad, good], lambda: good.setup_count >= 1)
        self.assertTrue(
            any("scene 'X' could not start (RuntimeError" in line for line in cap.output),
            f"expected the setup failure, got: {cap.output!r}",
        )
        self.assertEqual(bad.frame_count, 0, "a scene that never set up must not render")
        self.assertGreater(bad.teardown_count, 0, "a scene whose setup raised is still torn down")

    def test_a_lone_scene_whose_setup_raises_stops_the_run_after_its_teardown(self):
        bad_setup = FakeScene("X", raise_on_setup=True)
        api = FakeApi()
        factory, _ = _transition_factory()
        stop = threading.Event()
        pl = Playlist(
            [bad_setup],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )
        arm_deadline(self, 5.0, stop.set)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        self.assertTrue(
            any("'X' is the only scene; stopping" in line for line in cap.output),
            f"expected the stop, got: {cap.output!r}",
        )
        self.assertEqual(bad_setup.teardown_count, 1)
        self.assertEqual(bad_setup.frame_count, 0)

    def test_a_looping_clip_whose_setup_raises_returns_to_the_playlist(self):
        from c64cast.control.performance import ClipEvent, PerformanceSession

        base = FakeScene("BASE", frames_until_done=10**9)
        clip = FakeScene("CLIP", raise_on_setup=True)
        stop = threading.Event()
        pl = Playlist(
            [base],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=_transition_factory()[0],
        )
        pl.performance = PerformanceSession([{"slot": 1, "type": "generative", "quantize": "off"}])
        pl.build_performance_scene = lambda _clip: clip
        driven = _drive(
            stop,
            lambda: base.frame_count >= 1,
            lambda: pl.performance.enqueue(ClipEvent(slot=1, pressed=True)),
            lambda: clip.teardown_count >= 1,
            lambda: base.setup_count >= 2,
        )
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the playlist never came back to its own scene")
        self.assertEqual(clip.teardown_count, 1, "a clip that cannot set up was set up again")

    def test_a_looping_clip_whose_setup_ends_it_returns_to_the_playlist(self):
        from c64cast.control.performance import ClipEvent, PerformanceSession

        class EndsInSetup(FakeScene):
            def setup(self):
                super().setup()
                self.is_done = True

        base = FakeScene("BASE", frames_until_done=10**9)
        clip = EndsInSetup("CLIP")
        stop = threading.Event()
        pl = Playlist(
            [base],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=_transition_factory()[0],
        )
        pl.performance = PerformanceSession([{"slot": 1, "type": "generative", "quantize": "off"}])
        pl.build_performance_scene = lambda _clip: clip
        driven = _drive(
            stop,
            lambda: base.frame_count >= 1,
            lambda: pl.performance.enqueue(ClipEvent(slot=1, pressed=True)),
            lambda: clip.setup_count >= 1,
            lambda: base.setup_count >= 2,
            timeout=2.0,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the playlist never came back to its own scene")
        self.assertLessEqual(
            clip.setup_count, 2, "a clip that ends in setup was set up every frame"
        )

    def test_stop_event_halts_the_loop_between_frames(self):
        # What this has to assert is that the run loop re-reads stop_event
        # between frames instead of running the scene to completion. It used
        # to assert that pl.run() returned inside 1.0 s of wall clock, which
        # measures how loaded the box is; the frame count says the same thing
        # about the loop and nothing at all about the machine. Ten million
        # frames from done, so a loop that only looked once would render them
        # all rather than come back under a hundred.
        s = FakeScene("A", frames_until_done=10_000_000)
        stop = threading.Event()
        api = FakeApi()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=60.0,  # real-ish frame time
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )
        driven = _drive(stop, lambda: s.frame_count >= 1)
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the scene never rendered a frame to stop it after")
        self.assertLess(
            s.frame_count,
            100,
            f"the loop ran on past the stop: {s.frame_count} frames rendered",
        )
        self.assertGreater(s.teardown_count, 0, "current scene must be torn down")

    def test_keyboard_interrupt_triggers_clean_teardown(self):
        s = FakeScene("A", frames_until_done=100)
        original_pf = s.process_frame
        n = {"v": 0}

        def pf(t):
            n["v"] += 1
            if n["v"] == 3:
                raise KeyboardInterrupt
            return original_pf(t)

        s.process_frame = pf

        api = FakeApi()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s], api, target_fps=10000.0, heartbeat_interval=0.0, interstitial_factory=factory
        )
        pl.run()  # should NOT re-raise
        self.assertGreater(
            s.teardown_count, 0, "KeyboardInterrupt must still teardown the current scene"
        )

    def test_heartbeat_emits_when_interval_set(self):
        s = FakeScene("A", frames_until_done=10_000)
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.05,
            stop_event=stop,
            interstitial_factory=factory,
        )
        # assertLogs' handler appends to cap.records live, so the watcher can
        # stop the run when the first heartbeat lands rather than gambling on
        # a wall-clock window.
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            driven = _drive(
                stop, lambda: any("writes=" in r.getMessage() for r in list(cap.records))
            )
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "no heartbeat line arrived within the deadline")
        self.assertTrue(
            any("writes=" in line for line in cap.output),
            f"no heartbeat lines in captured logs: {cap.output!r}",
        )

    def test_heartbeat_disabled_when_interval_zero(self):
        s = FakeScene("A", frames_until_done=10_000)
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        # Bump a stat so we'd see traffic if the heartbeat ran.
        api.stats["writes"] = 100
        pl = Playlist(
            [s],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )
        # Run until the loop has provably rendered several frames.
        driven = _drive(stop, lambda: s.frame_count >= 5)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            # Inject one log so assertLogs doesn't error on "no logs captured".
            import logging

            logging.getLogger("c64cast.app.playlist").info("sentinel")
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "playlist never rendered the probe frames")
        heartbeat_lines = [line for line in cap.output if "writes=" in line]
        self.assertEqual(heartbeat_lines, [], "no heartbeat lines expected when interval=0")

    def test_skip_event_advances_current_scene(self):
        # skip_event after the first frame must force is_done, so the playlist
        # advances to an interstitial and then the next scene.
        s = FakeScene("A", frames_until_done=10_000_000)
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            [s, FakeScene("B", frames_until_done=1)],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.skip_event.set,
            lambda: counter["n"] > 1,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "skip never advanced to a new interstitial")
        self.assertGreaterEqual(s.teardown_count, 1, "skip should tear down the current scene")
        self.assertGreater(counter["n"], 1, "skip should land on a new interstitial")

    def test_request_jump_single_scene_is_noop(self):
        pl = Playlist(
            [FakeScene("A", frames_until_done=10_000_000)],
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=threading.Event(),
            interstitial_factory=_transition_factory()[0],
        )
        pl.request_jump(0)
        self.assertIsNone(pl._jump_target)
        self.assertFalse(pl.skip_event.is_set())

    def test_request_jump_out_of_range_raises(self):
        pl = Playlist(
            [FakeScene("A", frames_until_done=1), FakeScene("B", frames_until_done=1)],
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=threading.Event(),
            interstitial_factory=_transition_factory()[0],
        )
        with self.assertRaises(ValueError):
            pl.request_jump(5)

    def test_request_jump_last_write_wins(self):
        pl = Playlist(
            [FakeScene(n, frames_until_done=1) for n in "ABC"],
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=threading.Event(),
            interstitial_factory=_transition_factory()[0],
        )
        pl.request_jump(1)
        pl.request_jump(2)
        self.assertEqual(pl._jump_target, 2)

    def test_request_jump_lands_on_target_index(self):
        # A long-running scene at index 0: the walk-forward index+1 path must
        # never reach index 2 on its own within this window.
        scenes = [
            FakeScene("A", frames_until_done=10_000_000),
            FakeScene("B", frames_until_done=1),
            FakeScene("C", frames_until_done=10_000_000),
        ]
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: scenes[0].setup_count >= 1,
            lambda: pl.request_jump(2),
            lambda: scenes[2].setup_count >= 1,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "jump never landed on the target scene")
        self.assertGreaterEqual(scenes[2].setup_count, 1, "jump should land on scene C")
        self.assertEqual(scenes[1].setup_count, 0, "jump must skip scene B entirely")

    def test_request_jump_skip_interstitial_bypasses_the_card(self):
        # Both scenes run "forever" (target_fps=200 over 0.25 s cannot reach
        # 10M frames), so the jump is the only scene transition possible and
        # no natural completion can add an unrelated interstitial.
        scenes = [
            FakeScene("A", frames_until_done=10_000_000),
            FakeScene("B", frames_until_done=10_000_000),
        ]
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        result: dict[str, int | None] = {"baseline": None}

        # Wait past the startup interstitial — every playlist enters scene 0
        # via one "UP NEXT" card — so the baseline reflects a settled scene A.
        # Assertions run in the main thread after pl.run() returns.
        driven = _drive(
            stop,
            lambda: scenes[0].setup_count >= 1,
            lambda: result.__setitem__("baseline", counter["n"]),
            lambda: pl.request_jump(1, skip_interstitial=True),
            lambda: scenes[1].setup_count >= 1,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cut jump never landed on the target scene")
        baseline = result["baseline"]
        assert baseline is not None, "startup interstitial never completed"
        self.assertEqual(counter["n"], baseline, "a cut jump must never build an interstitial")
        self.assertGreaterEqual(scenes[1].setup_count, 1)

    def _on_card_announcing_b(self) -> tuple[Playlist, list[FakeScene], Callable[[], int]]:
        scenes = [FakeScene(n, frames_until_done=10_000_000) for n in "ABC"]
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            interstitial_factory=factory,
        )
        pl.current = scenes[0]
        scenes[0].is_done = True
        pl._advance()
        self.assertTrue(pl.on_card)
        self.assertEqual(pl.index, 1)
        return pl, scenes, lambda: counter["n"]

    def test_a_cut_requested_during_the_card_lands_on_its_target(self):
        pl, scenes, _ = self._on_card_announcing_b()
        card = pl.current
        assert card is not None
        pl.request_jump(2, skip_interstitial=True)
        pl._apply_frame_events(card, still_active=True)
        pl._advance()
        self.assertIs(pl.current, scenes[2])
        self.assertEqual(pl.index, 2)
        self.assertEqual(scenes[1].setup_count, 0, "the announced scene must not play")
        self.assertIsNone(pl._jump_target, "the jump must not wait for the next scene to end")

    def test_a_carded_jump_requested_during_the_card_announces_its_target(self):
        pl, scenes, cards_built = self._on_card_announcing_b()
        card = pl.current
        assert card is not None
        before = cards_built()
        pl.request_jump(2, skip_interstitial=False)
        pl._apply_frame_events(card, still_active=True)
        pl._advance()
        self.assertTrue(pl.on_card)
        self.assertEqual(pl.index, 2)
        self.assertEqual(cards_built(), before + 1)
        self.assertEqual(scenes[1].setup_count, 0)
        self.assertIsNone(pl._jump_target)

    def test_a_reload_cannot_land_between_a_jumps_bounds_check_and_its_write(self):
        reloaded = [FakeScene("X"), FakeScene("Y")]
        reload_done = threading.Event()
        pl: Playlist

        def apply_reload():
            pl._apply_reload()
            reload_done.set()

        class ReloadOnFirstLen(list):
            armed = False

            def __len__(self):
                if ReloadOnFirstLen.armed:
                    ReloadOnFirstLen.armed = False
                    reloader = threading.Thread(target=apply_reload)
                    self_test.addCleanup(reloader.join)
                    reloader.start()
                    reload_done.wait(0.5)
                return super().__len__()

        self_test = self
        scenes = ReloadOnFirstLen(FakeScene(n, frames_until_done=10_000_000) for n in "ABC")
        pl = Playlist(
            scenes,
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
        )
        pl.current = scenes[0]
        pl.request_reload(reloaded)
        ReloadOnFirstLen.armed = True
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl.request_jump(2)
            self.assertTrue(reload_done.wait(5.0))
        self.assertEqual([s.name for s in pl.scenes], ["X", "Y"])
        self.assertIsNone(pl._jump_target, "a jump checked against the old list must not survive")

    def test_a_reload_drops_a_jump_aimed_at_the_old_scene_list(self):
        scenes = [FakeScene(n, frames_until_done=10_000_000) for n in "ABC"]
        pl = Playlist(
            scenes,
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
        )
        pl.current = scenes[0]
        pl.request_jump(2)
        reloaded = [FakeScene("X"), FakeScene("Y")]
        pl.request_reload(reloaded)
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl._apply_reload()
            pl._advance()
            card = pl.current
            assert card is not None and pl.on_card
            card.is_done = True
            pl._advance()
            self.assertIs(pl.current, reloaded[0])
            reloaded[0].is_done = True
            pl._advance()
        self.assertTrue(pl.on_card)
        self.assertEqual(pl.index, 1, "the reloaded list walks on from X to Y")

    def _writes_seen_by_the_next_setup(self, cut: str) -> list[tuple[str, object]]:
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        if cut == "lap":
            scenes = scenes[:1]
        api = FakeApi()
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        pl.current = scenes[0]
        nxt = scenes[-1]
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = nxt.setup
        nxt.setup = lambda: (seen_at_setup.append(list(api.writes)), setup())
        if cut == "jump":
            pl.request_jump(1, skip_interstitial=True)
            scenes[0].is_done = True
            pl._advance_after_scene()
        elif cut == "clip":
            self.assertTrue(pl.perf_swap_scene(nxt))
        else:
            nxt.is_done = True
            pl._advance_single_scene()
        self.assertEqual(len(seen_at_setup), 1)
        return seen_at_setup[0]

    def test_the_first_setup_of_a_run_sends_no_release(self):
        # Nothing has been torn down yet, so there is nothing to release.
        scenes = [FakeScene("A")]
        api = FakeApi()
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        pl._advance_single_scene()
        self.assertEqual(scenes[0].setup_count, 1)
        self.assertEqual(api.writes, [])

    def test_the_scene_after_its_card_sends_no_second_release(self):
        # The card's own setup runs the release, with its REU drain.
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        factory, _ = _transition_factory()
        pl = Playlist(
            scenes, api, target_fps=200.0, heartbeat_interval=0.0, interstitial_factory=factory
        )
        pl.current = scenes[0]
        scenes[0].is_done = True
        pl._advance_after_scene()
        card = pl.current
        assert card is not None and pl.on_card
        card.is_done = True
        pl._advance()
        self.assertIs(pl.current, scenes[1])
        self.assertEqual(api.writes, [])

    def test_a_pause_releases_a_leaked_raster_irq_before_it_idles(self):
        # The TeensyROM's idle does not reset, and the press that resumes needs SCNKEY.
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        stop = threading.Event()
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0, stop_event=stop)
        pl.current = scenes[0]
        seen_at_idle: list[list[tuple[str, object]]] = []
        api.pause_idle = lambda: (seen_at_idle.append(list(api.writes)), stop.set())
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl._handle_pause()
        self.assertEqual(len(seen_at_idle), 1)
        self.assertIn(("0314", (0x31, 0xEA)), seen_at_idle[0])
        self.assertEqual(seen_at_idle[0][-1], ("DC0D", "81"))

    def test_a_cut_releases_a_leaked_raster_irq_before_the_next_setup(self):
        # The card is what re-arms CIA #1 after a teardown left it masked; a
        # cut has no card, so it has to do the same itself.
        for cut in ("jump", "clip", "lap"):
            with self.subTest(cut=cut):
                writes = self._writes_seen_by_the_next_setup(cut)
                self.assertIn(("0314", (0x31, 0xEA)), writes)
                self.assertEqual(writes[-1], ("DC0D", "81"), "the keyboard is re-armed last")

    def test_a_release_the_link_lost_is_retried_with_the_setup(self):
        # A teardown leaks a handler by losing writes, so the release after it
        # can lose them too; the card's release is retried with its setup.
        from unittest import mock

        self.enterContext(mock.patch("c64cast.app.playlist.SETUP_RETRY_S", 0.0))
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        lossy = [True]
        write_regs = api.write_regs

        def lossy_write_regs(address, *values):
            if lossy[0]:
                api.delivery_epoch += 1
            write_regs(address, *values)

        api.write_regs = lossy_write_regs
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        pl.current = scenes[0]
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = scenes[1].setup

        def setup_b():
            seen_at_setup.append(list(api.writes))
            setup()
            if lossy[0]:
                lossy[0] = False
                api.delivery_epoch += 1

        scenes[1].setup = setup_b
        pl.request_jump(1, skip_interstitial=True)
        scenes[0].is_done = True
        with self.assertLogs("c64cast", level="WARNING"):
            pl._advance_after_scene()
        self.assertEqual(len(seen_at_setup), 2)
        self.assertNotIn(("DC0D", "81"), seen_at_setup[0], "a lost restore must not unmask")
        retried = seen_at_setup[1][len(seen_at_setup[0]) :]
        self.assertIn(("0314", (0x31, 0xEA)), retried)
        self.assertEqual(retried[-1], ("DC0D", "81"), "the retried release re-arms the keyboard")

    def test_a_release_the_link_lost_is_retried_when_the_setup_lands(self):
        # The release runs ahead of the setup's loss mark, so a setup that lands
        # cannot be what keeps a lost restore from being kept as the scene plays.
        from unittest import mock

        self.enterContext(mock.patch("c64cast.app.playlist.SETUP_RETRY_S", 0.0))
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        lossy = [True]
        write_regs = api.write_regs

        def lossy_write_regs(address, *values):
            if lossy[0]:
                api.delivery_epoch += 1
            write_regs(address, *values)

        api.write_regs = lossy_write_regs
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        pl.current = scenes[0]
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = scenes[1].setup

        def setup_b():
            lossy[0] = False
            seen_at_setup.append(list(api.writes))
            setup()

        scenes[1].setup = setup_b
        pl.request_jump(1, skip_interstitial=True)
        scenes[0].is_done = True
        with self.assertLogs("c64cast", level="WARNING"):
            pl._advance_after_scene()
        self.assertEqual(len(seen_at_setup), 2)
        self.assertNotIn(("DC0D", "81"), seen_at_setup[0], "a lost restore must not unmask")
        retried = seen_at_setup[1][len(seen_at_setup[0]) :]
        self.assertIn(("0314", (0x31, 0xEA)), retried)
        self.assertEqual(retried[-1], ("DC0D", "81"), "the retried release re-arms the keyboard")
        self.assertFalse(pl._irq_release_owed)

    def test_a_release_that_lost_its_bank_pin_is_retried_with_the_setup(self):
        # The restore landed, but a lost pin leaves a static scene on bank 2.
        from unittest import mock

        self.enterContext(mock.patch("c64cast.app.playlist.SETUP_RETRY_S", 0.0))
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        lossy = [True]
        write_memory = api.write_memory

        def lossy_write_memory(address, value):
            if lossy[0] and str(address).upper() == "DD00":
                api.delivery_epoch += 1
            write_memory(address, value)

        api.write_memory = lossy_write_memory
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        pl.current = scenes[0]
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = scenes[1].setup

        def setup_b():
            lossy[0] = False
            seen_at_setup.append(list(api.writes))
            setup()

        scenes[1].setup = setup_b
        pl.request_jump(1, skip_interstitial=True)
        scenes[0].is_done = True
        with self.assertLogs("c64cast", level="WARNING"):
            pl._advance_after_scene()
        self.assertEqual(len(seen_at_setup), 2, "a release that lost its pin is retried")
        retried = seen_at_setup[1][len(seen_at_setup[0]) :]
        self.assertIn(("DD00", "97"), retried)
        self.assertFalse(pl._irq_release_owed)

    def test_a_card_kept_after_lossy_setups_leaves_the_release_owed(self):
        # The card's release may be among the writes it lost, and the card's
        # teardown owes nothing for the scene behind it.
        from unittest import mock

        self.enterContext(mock.patch("c64cast.app.playlist.SETUP_RETRY_S", 0.0))
        scenes = [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")]
        api = FakeApi()
        factory, _ = _transition_factory()
        pl = Playlist(
            scenes, api, target_fps=200.0, heartbeat_interval=0.0, interstitial_factory=factory
        )
        pl.current = scenes[0]
        built = factory

        def lossy_card(name):
            card = built(name)
            setup = card.setup

            def lossy_setup():
                setup()
                api.delivery_epoch += 1

            card.setup = lossy_setup
            return card

        pl.interstitial_factory = lossy_card
        scenes[0].is_done = True
        with self.assertLogs("c64cast", level="WARNING"):
            pl._advance_after_scene()
        card = pl.current
        assert card is not None and pl.on_card
        self.assertTrue(pl._irq_release_owed)
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = scenes[1].setup
        scenes[1].setup = lambda: (seen_at_setup.append(list(api.writes)), setup())
        card.is_done = True
        pl._advance()
        self.assertIs(pl.current, scenes[1])
        self.assertEqual(len(seen_at_setup), 1)
        self.assertIn(("0314", (0x31, 0xEA)), seen_at_setup[0])

    def test_a_setup_retry_releases_what_its_teardown_may_have_leaked(self):
        # The retry's teardown unhooks on the link that just lost the setup's writes.
        from unittest import mock

        self.enterContext(mock.patch("c64cast.app.playlist.SETUP_RETRY_S", 0.0))
        scenes = [FakeScene("A")]
        api = FakeApi()
        pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = scenes[0].setup

        def lossy_once():
            seen_at_setup.append(list(api.writes))
            setup()
            if len(seen_at_setup) == 1:
                api.delivery_epoch += 1

        scenes[0].setup = lossy_once
        with self.assertLogs("c64cast.app.playlist", level="WARNING"):
            pl._advance_single_scene()
        self.assertEqual(seen_at_setup[0], [], "the first setup of a run has nothing to release")
        self.assertIn(("0314", (0x31, 0xEA)), seen_at_setup[1])
        self.assertEqual(seen_at_setup[1][-1], ("DC0D", "81"))

    def test_a_setup_after_a_restart_sends_no_release(self):
        # The restart already put $0314 and CIA #1 back.
        for found in ("as the scene ended", "before the setup"):
            with self.subTest(found=found):
                scenes = [FakeScene("A")]
                api = FakeApi()
                pl = Playlist(scenes, api, target_fps=200.0, heartbeat_interval=0.0)
                pl.current = scenes[0]
                scenes[0].is_done = True
                if found == "as the scene ended":
                    pl._restore_after_teardown = True
                    pl._advance_single_scene()
                else:
                    restarts = iter([True])
                    pl.restart_watch.restarted_before_setup = lambda r=restarts: next(r, False)
                    with self.assertLogs("c64cast.app.playlist", level="WARNING"):
                        pl._advance_single_scene()
                self.assertEqual(scenes[0].setup_count, 1)
                self.assertEqual(api.writes, [])

    def test_a_reload_releases_a_leaked_raster_irq_before_the_next_setup(self):
        # A one-scene reload sets its scene up with no card between.
        api = FakeApi()
        pl = Playlist(
            [FakeScene("A", frames_until_done=10_000_000), FakeScene("B")],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
        )
        pl.current = pl.scenes[0]
        reloaded = FakeScene("C")
        seen_at_setup: list[list[tuple[str, object]]] = []
        setup = reloaded.setup
        reloaded.setup = lambda: (seen_at_setup.append(list(api.writes)), setup())
        pl.request_reload([reloaded])
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl._apply_reload()
            pl._advance()
        self.assertEqual(len(seen_at_setup), 1)
        self.assertIn(("0314", (0x31, 0xEA)), seen_at_setup[0])
        self.assertEqual(seen_at_setup[0][-1], ("DC0D", "81"))

    def test_request_jump_interstitial_transition_uses_the_card(self):
        scenes = [
            FakeScene("A", frames_until_done=10_000_000),
            FakeScene("B", frames_until_done=10_000_000),
        ]
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            scenes,
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        result: dict[str, int | None] = {"baseline": None}

        driven = _drive(
            stop,
            lambda: scenes[0].setup_count >= 1,
            lambda: result.__setitem__("baseline", counter["n"]),
            lambda: pl.request_jump(1, skip_interstitial=False),
            lambda: scenes[1].setup_count >= 1,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "routed jump never landed on the target scene")
        baseline = result["baseline"]
        assert baseline is not None, "startup interstitial never completed"
        self.assertGreater(
            counter["n"], baseline, "an interstitial-routed jump must build the card"
        )
        self.assertGreaterEqual(scenes[1].setup_count, 1, "must still land on the target scene")

    def test_jump_to_audio_gated_scene_waits_on_the_same_gate_as_looping(self):
        # A jump target competing for the ensemble audio lock must block via
        # _wait_for_audio_claim rather than fall through to
        # _resolve_next_index's skip-past-gated-scenes behavior. stop_event is
        # pre-set so the wait exits with current=None instead.
        from _fakes import fake_system_stack as _stack

        from c64cast.app.ensemble import Ensemble

        class AudioGatedScene(FakeScene):
            def competes_for_audio_lock(self):
                return True

        a = FakeScene("A", frames_until_done=1)
        b = AudioGatedScene("B", frames_until_done=1)
        stop_event = threading.Event()
        pl = Playlist(
            [a, b],
            FakeApi(),
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop_event,
            interstitial_factory=_transition_factory()[0],
        )
        ens = Ensemble(stacks=[_stack("sys"), _stack("other")], stop_event=stop_event)
        ens.try_claim_audio("other")  # slot held elsewhere
        pl.ensemble = ens
        pl.current = a
        a.is_done = True
        stop_event.set()  # wait loop inside _wait_for_audio_claim exits immediately
        pl.request_jump(1)
        pl._advance()
        self.assertIsNone(pl.current)

    def test_busy_overlay_defers_scene_teardown(self):
        # The scene finishes after 1 frame, but a busy overlay keeps it
        # running until is_busy() flips False.
        scene = FakeScene("A", frames_until_done=1)

        class FakeOverlay:
            name = "fake"
            PAINTS_INTO_BUFFERS = False
            disabled = False
            _busy = True
            setup_count = 0
            teardown_count = 0
            frame_count = 0

            def setup(self, api, scene):
                self.setup_count += 1

            def process_frame(self, api, scene, t):
                self.frame_count += 1
                # Flip busy off after a few extra frames so the test ends.
                if self.frame_count >= 5:
                    self._busy = False

            def teardown(self, api, scene):
                self.teardown_count += 1

            def is_busy(self):
                return self._busy

        overlay = FakeOverlay()
        scene.overlays = [overlay]
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [scene],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )
        driven = _drive(stop, lambda: overlay.teardown_count >= 1)
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "busy overlay never unblocked into a teardown")
        self.assertGreater(overlay.frame_count, 1, "busy overlay should have deferred teardown")
        self.assertGreater(
            overlay.teardown_count, 0, "overlay should still tear down once unblocked"
        )

    def test_ctrl_skip_overrides_busy_overlay(self):
        # Busy plus skip_event: CTRL wins and the scene tears down.
        scene = FakeScene("A", frames_until_done=10_000_000)

        class StuckOverlay:
            name = "stuck"
            PAINTS_INTO_BUFFERS = False
            disabled = False

            def setup(self, api, scene):
                pass

            def process_frame(self, api, scene, t):
                pass

            def teardown(self, api, scene):
                pass

            def is_busy(self):
                return True  # never finishes

        scene.overlays = [StuckOverlay()]
        api = FakeApi()
        stop = threading.Event()
        factory, counter = _transition_factory()
        pl = Playlist(
            [scene, FakeScene("B", frames_until_done=1)],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: scene.frame_count >= 1,
            pl.skip_event.set,
            lambda: counter["n"] > 1,
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "CTRL skip never cut through the busy overlay")
        self.assertGreaterEqual(scene.teardown_count, 1, "CTRL skip should override busy overlay")
        self.assertGreater(counter["n"], 1, "CTRL skip should advance to a new interstitial")

    def test_cycle_event_calls_display_mode_cycle_style(self):
        # SHIFT calls display_mode.cycle_style(api) and logs the style name.
        class FakeMode:
            name = "fake"
            calls = 0

            def cycle_style(self, api):
                self.calls += 1
                return "palette_mode=vivid"

        fake_mode = FakeMode()
        s = FakeScene("A", frames_until_done=10_000_000)
        s.display_mode = fake_mode
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertEqual(
            fake_mode.calls, 1, "cycle_event should invoke display_mode.cycle_style once"
        )
        self.assertTrue(
            any("cycle:" in line and "palette_mode=vivid" in line for line in cap.output),
            f"expected cycle log line, got {cap.output!r}",
        )
        self.assertFalse(pl.cycle_event.is_set(), "cycle event must be cleared after use")

    def test_cycle_event_ignored_during_interstitial(self):
        # SHIFT during the interstitial transition is a no-op (cycling the
        # interstitial's bg mid-flight isn't a useful UX).
        class CycleCounter:
            calls = 0

            def cycle_style(self, api):
                self.calls += 1
                return "x"

        counter = CycleCounter()
        a = FakeScene("A", frames_until_done=1)
        a.display_mode = counter
        b = FakeScene("B", frames_until_done=1)
        b.display_mode = counter
        api = FakeApi()
        stop = threading.Event()

        # A long-lived interstitial, recorded so the watcher can wait until
        # the card is provably on screen before firing the cycle.
        built: list[FakeScene] = []

        def factory(name):
            scene = FakeScene(f"trans:{name}", frames_until_done=10_000_000)
            built.append(scene)
            return scene

        pl = Playlist(
            [a, b],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        # The run loop clears the event even when it drops it, so "consumed"
        # is the observable that makes this negative sound.
        driven = _drive(
            stop,
            lambda: bool(built) and built[0].frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed during the interstitial")
        self.assertEqual(counter.calls, 0, "cycle must not dispatch on an interstitial scene")

    def test_cycle_event_also_broadcasts_to_overlays(self):
        # SHIFT cycle should reach every attached overlay that opts in.
        class CycleMode:
            def cycle_style(self, api):
                return "mode_x"

        class CycleOverlay:
            name = "decorated"
            PAINTS_INTO_BUFFERS = False
            disabled = False
            cycle_calls = 0

            def setup(self, api, scene):
                pass

            def process_frame(self, api, scene, t):
                pass

            def teardown(self, api, scene):
                pass

            def is_busy(self):
                return False

            def cycle_style(self, api, scene):
                self.cycle_calls += 1
                return "ovl_y"

        s = FakeScene("A", frames_until_done=10_000_000)
        s.display_mode = CycleMode()
        overlay = CycleOverlay()
        s.overlays = [overlay]
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertEqual(overlay.cycle_calls, 1, "cycle_event must dispatch to opt-in overlays")
        # Log should mention both the display and overlay labels.
        self.assertTrue(
            any("display=mode_x" in line and "decorated=ovl_y" in line for line in cap.output),
            f"expected combined cycle label, got {cap.output!r}",
        )

    def test_cycle_event_no_op_when_mode_returns_none(self):
        # Default DisplayMode.cycle_style returns None → playlist logs
        # at debug level (not info) and clears the event without crashing.
        class StaticMode:
            def cycle_style(self, api):
                return None

        s = FakeScene("A", frames_until_done=10_000_000)
        s.display_mode = StaticMode()
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        pl.run()  # must not raise
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertFalse(pl.cycle_event.is_set())

    def test_cycle_event_catches_exception(self):
        # cycle_style raising must not crash the run loop.
        class BadMode:
            def cycle_style(self, api):
                raise RuntimeError("kaboom")

        s = FakeScene("A", frames_until_done=10_000_000)
        s.display_mode = BadMode()
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertTrue(
            any("cycle_style failed" in line for line in cap.output),
            f"expected cycle_style failure log, got {cap.output!r}",
        )
        self.assertGreater(s.teardown_count, 0, "scene still tears down cleanly after cycle error")

    def test_cycle_event_dispatches_to_scene_when_no_display_mode(self):
        # Scenes without a display_mode (waveform, midi) still participate
        # in SHIFT cycling via their own cycle_style(api) method.
        class SceneWithCycle(FakeScene):
            def __init__(self, name):
                super().__init__(name, frames_until_done=10_000_000)
                self.display_mode = None
                self.cycle_calls = 0

            def cycle_style(self, api):
                self.cycle_calls += 1
                return "song 2/5"

        s = SceneWithCycle("WAVE")
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertEqual(s.cycle_calls, 1, "cycle_event must invoke scene.cycle_style once")
        self.assertTrue(
            any("scene=song 2/5" in line for line in cap.output),
            f"expected scene cycle log, got {cap.output!r}",
        )

    def test_cycle_event_scene_exception_does_not_crash_loop(self):
        # A scene-level cycle_style raising must be caught too.
        class BadScene(FakeScene):
            def __init__(self, name):
                super().__init__(name, frames_until_done=10_000_000)
                self.display_mode = None

            def cycle_style(self, api):
                raise RuntimeError("scene cycle kaboom")

        s = BadScene("WAVE")
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=200.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )

        driven = _drive(
            stop,
            lambda: s.frame_count >= 1,
            pl.cycle_event.set,
            lambda: not pl.cycle_event.is_set(),
        )
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "cycle event was never consumed")
        self.assertTrue(
            any("cycle_style failed on scene" in line for line in cap.output),
            f"expected scene cycle failure log, got {cap.output!r}",
        )

    def test_skip_event_is_cleared_after_use(self):
        # Skipping once shouldn't leak into permanently rapid-firing.
        s = FakeScene("A", frames_until_done=2)
        api = FakeApi()
        stop = threading.Event()
        factory, _ = _transition_factory()
        pl = Playlist(
            [s],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=factory,
        )
        pl.skip_event.set()
        driven = _drive(stop, lambda: not pl.skip_event.is_set())
        pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "skip event was never consumed")
        self.assertFalse(pl.skip_event.is_set())


class _DisturbanceAudio:
    """Records note_playback_disturbance() calls (the only audio method the
    frame-drop path touches)."""

    def __init__(self):
        self.disturbances = 0

    def note_playback_disturbance(self):
        self.disturbances += 1


class FrameDropDisturbanceTest(unittest.TestCase):
    """A large deadline snap-forward signals the audio loop; a small one doesn't."""

    def _playlist(self, audio):
        return Playlist(
            [FakeScene("A", frames_until_done=10_000)],
            FakeApi(),
            target_fps=10000.0,  # frame_time = 1e-4 s
            heartbeat_interval=0.0,
            stop_event=threading.Event(),
            interstitial_factory=_transition_factory()[0],
            audio=audio,
        )

    def test_large_drop_signals_audio(self):
        audio = _DisturbanceAudio()
        pl = self._playlist(audio)
        # Deadline ~1 s in the past → drops ≫ _AUDIO_DISTURBANCE_DROP_S of frames.
        pl.run_one_frame(pl.scenes[0], time.time() - 1.0)
        self.assertEqual(audio.disturbances, 1)

    def test_small_drop_does_not_signal(self):
        audio = _DisturbanceAudio()
        pl = self._playlist(audio)
        # ~10 ms behind: a real (>2 frame) drop, but well under the 0.5 s bar.
        pl.run_one_frame(pl.scenes[0], time.time() - 0.01)
        self.assertEqual(audio.disturbances, 0)

    def test_no_audio_is_safe(self):
        pl = self._playlist(None)
        pl.run_one_frame(pl.scenes[0], time.time() - 1.0)  # must not raise


class SceneRecordingMetadataTest(unittest.TestCase):
    """_safe_setup logs one SCENE_CONFIG_JSON line per activation when a
    Config is attached, and stays silent without one."""

    def _playlist(self, config):
        return Playlist(
            [FakeScene("A", frames_until_done=3)],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
            config=config,
        )

    def test_logs_once_per_setup_with_config(self):
        from c64cast.app.config import Config
        from c64cast.app.recording_metadata import SCENE_CONFIG_MARKER

        pl = self._playlist(Config())
        with self.assertLogs("c64cast.recording", level="INFO") as cap:
            pl.safe_setup(pl.scenes[0])
        self.assertEqual(len(cap.output), 1)
        self.assertIn(SCENE_CONFIG_MARKER, cap.output[0])

    def test_no_config_logs_nothing(self):
        pl = self._playlist(None)
        with self.assertNoLogs("c64cast.recording", level="INFO"):
            pl.safe_setup(pl.scenes[0])


class PlaylistUserDimTest(unittest.TestCase):
    """The persistent WLED brightness dim lives on the Playlist and is
    re-stamped onto each fresh scene's display mode at setup, so a dim set via
    the app survives scene auto-advance (mode instances are per-scene)."""

    class _Mode:
        def __init__(self, user_dim: float = 1.0):
            self.user_dim = user_dim

    def _playlist(self, scenes):
        return Playlist(
            scenes,
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
            fade_duration_s=0.0,
        )

    def test_default_user_dim_is_full_brightness(self):
        self.assertEqual(self._playlist([FakeScene("A")]).user_dim, 1.0)

    def test_safe_setup_gives_the_scene_the_fade_length(self):
        scene = FakeScene("A")
        pl = self._playlist([scene])
        pl.fades.duration_s = 0.7
        pl.safe_setup(scene)
        self.assertEqual(scene.fade_duration_s, 0.7)

    def test_safe_setup_stamps_dim_onto_each_fresh_mode(self):
        a, b = FakeScene("A"), FakeScene("B")
        a.display_mode = self._Mode()
        b.display_mode = self._Mode()
        pl = self._playlist([a, b])
        pl.user_dim = 0.4
        pl.safe_setup(a)
        pl.safe_setup(b)  # a later auto-advance re-applies the same dim
        self.assertEqual(a.display_mode.user_dim, 0.4)
        self.assertEqual(b.display_mode.user_dim, 0.4)

    def test_full_brightness_leaves_mode_untouched(self):
        # At the 1.0 default the stamp is skipped, so a mode dimmed for any
        # other reason isn't clobbered — only a real dim is pushed.
        a = FakeScene("A")
        a.display_mode = self._Mode(user_dim=0.7)
        pl = self._playlist([a])  # user_dim stays 1.0
        pl.safe_setup(a)
        self.assertEqual(a.display_mode.user_dim, 0.7)


class OverlayDisabledPerActivationTest(unittest.TestCase):
    def test_an_overlay_disabled_on_an_earlier_lap_runs_again_after_setup(self):
        from c64cast.scenes.overlays import Overlay

        scene = FakeScene("A")
        overlay = Overlay()
        scene.overlays = [overlay]
        pl = Playlist(
            [scene],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
            fade_duration_s=0.0,
        )
        overlay.disabled = True
        pl.safe_setup(scene)
        self.assertFalse(overlay.disabled)


class PlaylistAudioTempoDriveTest(unittest.TestCase):
    """tempo_source = "audio": the playlist forwards the current scene's analyzer
    BPM into its TempoClock each frame, so the detected beat drives the grid."""

    class _FeatureScene(FakeScene):
        def __init__(self, name, bpm):
            super().__init__(name)
            self._bpm = bpm

        def features(self):
            from c64cast.scenes.modulation import MusicModulation

            if self._bpm is None:
                return None
            return MusicModulation(
                level=0.5,
                onset=0.0,
                beat_phase=0.0,
                bpm=self._bpm,
                voice_freqs=(0.0, 0.0, 0.0),
                voice_gates=(False, False, False),
            )

    def _playlist(self, tempo_source):
        from types import SimpleNamespace

        perf = SimpleNamespace(tempo_source=tempo_source, bpm=120.0, beats_per_bar=4)
        return Playlist(
            [FakeScene("A")],
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
            performance=perf,
        )

    def test_flag_off_for_internal(self):
        pl = self._playlist("internal")
        self.assertFalse(pl._tempo_audio_drive)

    def test_flag_on_for_audio(self):
        pl = self._playlist("audio")
        self.assertTrue(pl._tempo_audio_drive)

    def test_scene_bpm_drives_the_clock(self):
        pl = self._playlist("audio")
        self.assertFalse(pl.tempo.running)  # idle until a tempo locks
        pl._drive_tempo_from_audio(self._FeatureScene("A", 132.0), now=0.0)
        self.assertTrue(pl.tempo.running)
        self.assertAlmostEqual(pl.tempo.bpm, 132.0, places=6)
        self.assertEqual(pl.tempo.source, "audio")

    def test_scene_without_features_freezes_the_grid(self):
        pl = self._playlist("audio")
        pl._drive_tempo_from_audio(self._FeatureScene("A", 120.0), now=0.0)
        self.assertTrue(pl.tempo.running)
        # A non-audio scene reports no features -> the grid holds, no phantom tempo.
        pl._drive_tempo_from_audio(self._FeatureScene("B", None), now=1.0)
        self.assertFalse(pl.tempo.running)

    def test_a_tap_between_frames_keeps_the_phase_on_the_grid(self):
        pl = self._playlist("audio")
        scene = self._FeatureScene("A", 120.0)
        pl._drive_tempo_from_audio(scene, now=time.time())
        pl.tempo.tap(time.monotonic())
        pl._drive_tempo_from_audio(scene, now=time.time())
        self.assertLess(pl.tempo.beat_phase, 4.0)


class ScriptedStopEvent(threading.Event):
    """A stop event that runs the next step of `steps` in place of blocking and
    records the timeout of every `wait`, so a test can drive a wait loop
    through its states and assert which waits rode this event."""

    def __init__(self) -> None:
        super().__init__()
        self.steps: list[Callable[[], None]] = []
        self.timeouts: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.timeouts.append(timeout)
        if self.steps:
            self.steps.pop(0)()
        return self.is_set()


class PauseResumeTest(unittest.TestCase):
    def test_pause_waits_ride_the_stop_event(self):
        """Both waits in the pause path — the idle loop and the settle after
        resume — go through `stop_event.wait`, so a SIGTERM during either one
        returns instead of running its timeout down."""
        api = FakeApi()
        stop_event = ScriptedStopEvent()
        factory, _ = _transition_factory()
        pl = Playlist(
            [FakeScene("only")],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop_event,
            interstitial_factory=factory,
        )
        stop_event.steps = [pl.resume_event.set, stop_event.set]
        arm_deadline(self, 2.0, stop_event.set)

        pl._handle_pause()

        self.assertEqual(
            stop_event.timeouts,
            [0.1, 1.0],
            "the idle poll and the post-resume settle must both wait on stop_event",
        )
        self.assertEqual(
            api.calls,
            ["pause_idle", "reset", "run_basic_clear_loop", "disable_case_switch"],
        )


class FreezeInPlaceTest(unittest.TestCase):
    """A pause holds a scene that can be held, instead of tearing it down."""

    def _paused(self, *steps: Callable[[Playlist], None]) -> tuple[Playlist, Any, FakeApi]:
        api = FakeApi()
        stop_event = ScriptedStopEvent()
        scene: Any = FakeScene("held", frames_until_done=10_000, freezes=True)
        pl = Playlist(
            [scene, FakeScene("next")],
            api,
            target_fps=60.0,
            heartbeat_interval=0.0,
            stop_event=stop_event,
        )
        pl.current = scene
        pl.pause_event.set()
        stop_event.steps = [partial(step, pl) for step in steps]
        arm_deadline(self, 2.0, stop_event.set)
        return pl, scene, api

    def test_a_resume_carries_on_with_the_same_scene(self):
        pl, scene, api = self._paused(lambda pl: None, lambda pl: pl.resume_event.set())
        pl._handle_pause()
        self.assertIs(pl.current, scene)
        self.assertEqual(scene.teardown_count, 0)
        self.assertEqual(len(scene.held), 1)
        self.assertEqual(api.calls, [])
        self.assertFalse(pl.pause_event.is_set())
        self.assertFalse(pl.resume_event.is_set())

    def test_the_overlays_are_told_how_long_they_were_held(self):
        pl, scene, _ = self._paused(lambda pl: pl.resume_event.set())
        overlay = mock.Mock()
        scene.overlays = [overlay]
        pl._handle_pause()
        overlay.unfreeze.assert_called_once_with(scene.held[0])

    def test_a_skip_or_a_jump_ends_the_pause(self):
        requests: list[Callable[[Playlist], None]] = [
            lambda pl: pl.skip_event.set(),
            lambda pl: pl.request_jump(1),
        ]
        for request in requests:
            with self.subTest(request=request):
                pl, scene, _ = self._paused(request)
                pl._handle_pause()
                self.assertEqual(len(scene.held), 1)
                self.assertTrue(pl.skip_event.is_set(), "the run loop still has to apply it")
                self.assertFalse(pl.pause_event.is_set())

    def test_what_drops_the_scene_does_not_let_it_sound_first(self):
        def broadcast(pl: Playlist) -> None:
            pl.broadcast_interrupt = threading.Event()
            pl.broadcast_interrupt.set()

        ends: list[Callable[[Playlist], None]] = [
            lambda pl: pl.stop_event.set(),
            lambda pl: pl.reload_event.set(),
            broadcast,
        ]
        for end in ends:
            with self.subTest(end=end):
                pl, scene, _ = self._paused(end)
                pl._handle_pause()
                self.assertEqual(scene.held, [])

    def test_a_freeze_the_link_failed_still_holds_the_scene(self):
        pl, scene, api = self._paused(lambda pl: pl.resume_event.set())
        scene.freeze = mock.Mock(side_effect=LinkError("down"))
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl._handle_pause()
        self.assertEqual(len(scene.held), 1)
        self.assertEqual(api.calls, [])

    def test_an_unfreeze_that_raises_ends_the_scene(self):
        pl, scene, _ = self._paused(lambda pl: pl.resume_event.set())
        scene.unfreeze = mock.Mock(side_effect=LinkError("down"))
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl._handle_pause()
        self.assertTrue(scene.is_done)

    def test_a_resume_sent_while_playing_does_not_undo_the_next_pause(self):
        pl, scene, _ = self._paused()
        pl.pause_event.clear()
        pl.resume_event.set()
        holds: list[str] = []

        def frame(current: Any, deadline: float) -> float:
            pl.pause_event.set()
            return deadline

        def hold(held: Any, paused_at: float) -> None:
            holds.append("ended at once" if pl._pause_ended() else "held")
            pl.stop_event.set()

        with (
            mock.patch.object(pl, "run_one_frame", frame),
            mock.patch.object(pl, "_hold_frozen", hold),
        ):
            pl.run()
        self.assertEqual(holds, ["held"])


class ToggledScrubOnAReusedSceneTest(unittest.TestCase):
    """A one-scene show sets the same Scene object up again, so a scrub that no
    release will end has to end with the teardown."""

    def _scrubbing(self, stop_event: threading.Event) -> tuple[Playlist, mock.Mock]:
        scene: Any = FakeScene("only", frames_until_done=10_000)
        scene.transport_position = lambda: 50.0
        scene.transport_seek = mock.Mock()
        pl = Playlist(
            [scene], FakeApi(), target_fps=60.0, heartbeat_interval=0.0, stop_event=stop_event
        )
        pl._advance()
        pl.transport.enqueue(TransportEvent(action="ff", no_release=True))
        pl.transport.tick(pl, 1.0)
        pl.transport.tick(pl, 1.1)
        scene.transport_seek.assert_called_once()
        scene.transport_seek.reset_mock()
        return pl, scene.transport_seek

    def test_a_pause_ends_it(self):
        stop_event = ScriptedStopEvent()
        pl, seek = self._scrubbing(stop_event)
        stop_event.steps = [pl.resume_event.set, lambda: None]
        pl._handle_pause()
        pl._advance()
        pl.transport.tick(pl, 1.2)
        seek.assert_not_called()

    def test_the_end_of_the_scene_ends_it(self):
        pl, seek = self._scrubbing(threading.Event())
        assert pl.current is not None
        pl.current.is_done = True
        pl._advance()
        pl.transport.tick(pl, 1.2)
        seek.assert_not_called()


class PerformanceModeTest(unittest.TestCase):
    """Performance mode: the C64 output is in front of an audience, so no OSD
    line may draw over it. Owned by the Playlist rather than the scene for the
    same reason `user_dim` is — an OsdState is per-scene, so a hide applied to
    one scene alone comes back on the next auto-advance."""

    def _scene(self, name):
        return FakeScene(name)

    def _playlist(self, scenes):
        return Playlist(
            scenes,
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            interstitial_factory=_transition_factory()[0],
            fade_duration_s=0.0,
        )

    def test_off_by_default(self):
        self.assertFalse(self._playlist([self._scene("A")]).performance_mode)

    def test_it_survives_a_scene_advance(self):
        # An OsdState is per-scene, so a hide written to the live scene alone
        # came back on the next auto-advance; the `osd.position` pad's
        # double-tap routes through here for that reason.
        a, b = self._scene("A"), self._scene("B")
        pl = self._playlist([a, b])
        pl.safe_setup(a)
        pl.set_performance_mode(True)
        pl.safe_setup(b)
        self.assertTrue(b.osd.suppressed)
        b.osd.post("SEEK 1:04")
        self.assertIsNone(b.osd.current())

    def test_a_pad_hide_does_not_strand_the_scene_it_was_pressed_on(self):
        # `suppressed` is per-scene but the mode is per-run, and the mode is
        # turned back off from whichever scene is live then, so the
        # pressed-on scene kept a set flag nothing cleared and its OSD was
        # dead for good on a looping playlist.
        a, b = self._scene("A"), self._scene("B")
        pl = self._playlist([a, b])

        pl.current = a
        pl.safe_setup(a)
        pl.cycle_osd(double_tap=True)
        self.assertTrue(a.osd.suppressed)

        pl.current = b
        pl.safe_setup(b)
        self.assertTrue(b.osd.suppressed)
        pl.cycle_osd(double_tap=False)
        self.assertFalse(pl.performance_mode)
        self.assertTrue(b.osd.visible)

        pl.current = a
        pl.safe_setup(a)
        self.assertTrue(a.osd.visible)
        a.osd.post("SEEK 1:04")
        self.assertIsNotNone(a.osd.current())

    def test_the_pad_reopens_a_scene_the_run_gate_left_shut(self):
        # The re-show branch clears `suppressed` on the scene rather than
        # inferring it from `performance_mode`, which is already off here.
        a = self._scene("A")
        pl = self._playlist([a])
        pl.current = a
        a.osd.suppressed = True
        self.assertFalse(pl.performance_mode)

        pl.cycle_osd(double_tap=False)
        self.assertTrue(a.osd.visible)

    def test_it_silences_every_poster_not_just_transport(self):
        a = self._scene("A")
        pl = self._playlist([a])
        pl.safe_setup(a)
        pl.set_performance_mode(True)
        pl.post_osd("dither 0.40")  # the live-tune path
        self.assertIsNone(a.osd.current())

    def test_off_restores_the_config_baseline_rather_than_assuming_on(self):
        # `[midi_control].osd = "off"` is a setting performance mode must not
        # overwrite, which is why `suppressed` is a second flag.
        a = self._scene("A")
        a.osd.enabled = False
        pl = self._playlist([a])
        pl.safe_setup(a)
        pl.set_performance_mode(True)
        pl.set_performance_mode(False)
        self.assertFalse(a.osd.enabled)
        a.osd.post("dither 0.40")
        self.assertIsNone(a.osd.current())

    def test_off_lets_the_osd_back_through_on_a_normal_run(self):
        a = self._scene("A")
        pl = self._playlist([a])
        pl.safe_setup(a)
        pl.set_performance_mode(True)
        pl.set_performance_mode(False)
        a.osd.post("dither 0.40")
        self.assertEqual(a.osd.current(), "dither 0.40")

    def test_a_normal_run_leaves_the_scene_untouched(self):
        # Only written when set, mirroring the `user_dim < 1.0` guard, so an
        # OSD disabled for any other reason is not clobbered.
        a = self._scene("A")
        pl = self._playlist([a])
        pl.safe_setup(a)
        self.assertFalse(a.osd.suppressed)


class ConfigSaveBackupTest(unittest.TestCase):
    """`PlaylistMenu.save_config`'s `.bak` preserves the hand-written original
    once. It used to copy on every save, and `session._maybe_save_live_tune`
    calls save_config on every exit under `--overwrite` — so two runs of a
    tuned show left no pristine copy, while the log said "(backup .bak)"."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = os.path.join(self.tmp.name, "show.toml")
        self.backup = self.cfg_path + ".bak"

    def test_the_first_save_preserves_the_original(self):
        with open(self.cfg_path, "w") as fh:
            fh.write("hand-written\n")
        note = playlist_support._preserve_original(self.cfg_path, self.backup)
        with open(self.backup) as fh:
            self.assertEqual(fh.read(), "hand-written\n")
        self.assertIn("original preserved", note)

    def test_a_later_save_leaves_the_original_intact(self):
        with open(self.cfg_path, "w") as fh:
            fh.write("hand-written\n")
        playlist_support._preserve_original(self.cfg_path, self.backup)
        # What the serializer would have left behind, then another save.
        with open(self.cfg_path, "w") as fh:
            fh.write("machine-generated\n")
        note = playlist_support._preserve_original(self.cfg_path, self.backup)
        with open(self.backup) as fh:
            self.assertEqual(fh.read(), "hand-written\n")
        self.assertIn("not overwritten", note)

    def test_no_original_means_no_backup(self):
        note = playlist_support._preserve_original(self.cfg_path, self.backup)
        self.assertFalse(os.path.exists(self.backup))
        self.assertIn("no original", note)

    def _menu_over(self, cfg):
        """A `PlaylistMenu` bound to a Playlist holding `cfg` at `cfg_path`.

        Driven through the public `save_config` rather than the private
        helper, because the helper being right is not the fix — the fix is
        that the repeat-save path *reaches* it. `machine_baseline` is stubbed
        so the serializer never reads this machine's real settings file."""
        from unittest import mock

        from c64cast.app import config as cfgmod

        pl = Playlist.__new__(Playlist)
        pl.config = cfg
        pl.config_path = self.cfg_path
        pl.log = logging.getLogger("c64cast.app.playlist")
        menu = playlist_support.PlaylistMenu(pl)
        self.enterContext(mock.patch.object(cfgmod, "machine_baseline", lambda: cfgmod.Config()))
        return menu

    def test_two_save_config_calls_leave_the_hand_written_original(self):
        # The regression itself: --overwrite calls save_config on every exit,
        # so the second run's .bak used to be the first run's generated output.
        from c64cast.app import config as cfgmod

        with open(self.cfg_path, "w") as fh:
            fh.write("# hand-written, irreplaceable\n")
        menu = self._menu_over(cfgmod.Config())

        with self.assertLogs("c64cast.app.playlist", "INFO"):
            self.assertTrue(menu.save_config())
            first_save = pathlib.Path(self.cfg_path).read_text()
            self.assertTrue(menu.save_config())

        self.assertEqual(pathlib.Path(self.backup).read_text(), "# hand-written, irreplaceable\n")
        self.assertNotEqual(pathlib.Path(self.backup).read_text(), first_save)

    def test_save_config_logs_what_became_of_the_backup(self):
        from c64cast.app import config as cfgmod

        with open(self.cfg_path, "w") as fh:
            fh.write("# hand-written\n")
        menu = self._menu_over(cfgmod.Config())

        with self.assertLogs("c64cast.app.playlist", "INFO") as logs:
            menu.save_config()
            menu.save_config()
        self.assertIn("original preserved at", logs.output[0])
        self.assertIn("not overwritten", logs.output[1])


class SingleSceneThatFailsToStartTest(unittest.TestCase):
    """A one-scene playlist whose scene comes back from its setup already
    done stops the run with an ERROR naming the scene and the cause, looping
    or not."""

    def _missing_video(self):
        from unittest.mock import MagicMock

        from c64cast.scenes.scenes import VideoScene

        dm = MagicMock()
        dm.default_target_fps = None
        dm.supports_compose = False
        missing = os.path.join(tempfile.mkdtemp(), "missing.mp4")
        return VideoScene(MagicMock(), None, dm, missing), missing

    def test_a_missing_video_stops_the_run_with_its_cause(self):
        for loop in (True, False):
            with self.subTest(loop=loop):
                scene, missing = self._missing_video()
                pl = Playlist(
                    [scene], FakeApi(), target_fps=30.0, heartbeat_interval=0.0, loop=loop
                )
                setups: list[int] = []
                setup = scene.setup

                def counted_setup(setup=setup, setups=setups, pl=pl) -> None:
                    setups.append(1)
                    if len(setups) >= 3:
                        pl.stop_event.set()
                    setup()

                scene.setup = counted_setup
                with self.assertLogs("c64cast", level="INFO") as cap:
                    pl.run()
                errors = [
                    r.getMessage()
                    for r in cap.records
                    if r.name.startswith("c64cast.app.playlist") and r.levelno == logging.ERROR
                ]
                self.assertEqual(len(setups), 1)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(repr(scene.name), errors[0])
                self.assertIn(missing, errors[0])
                self.assertTrue(pl.failed_to_start)
                self.assertIsNone(pl.current)

    def test_a_setup_that_raises_stops_the_run_with_its_exception(self):
        for loop in (True, False):
            with self.subTest(loop=loop):
                scene = FakeScene("A", raise_on_setup=True)
                pl = Playlist(
                    [scene], FakeApi(), target_fps=30.0, heartbeat_interval=0.0, loop=loop
                )
                with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
                    pl.run()
                errors = [r.getMessage() for r in cap.records]
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("'A'", errors[0])
                self.assertIn("setup blew up in A", errors[0])
                self.assertTrue(pl.failed_to_start)
                self.assertIsNone(pl.current)

    def test_a_lap_that_fails_to_start_stops_the_run(self):
        scene = FakeScene("A", frames_until_done=10_000_000)
        setup = scene.setup

        def second_setup_fails() -> None:
            setup()
            scene.is_done = scene.setup_count >= 2

        scene.setup = second_setup_fails
        pl = Playlist([scene], FakeApi(), target_fps=30.0, heartbeat_interval=0.0, loop=True)
        with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
            pl._advance()
            self.assertFalse(pl.failed_to_start)
            scene.is_done = True
            pl._advance()
        self.assertEqual(scene.setup_count, 2)
        self.assertTrue(pl.failed_to_start)
        self.assertTrue(pl.stop_event.is_set())
        self.assertTrue(
            [r for r in cap.records if r.levelno == logging.ERROR and "'A'" in r.getMessage()]
        )

    def test_a_stop_while_the_setup_waits_on_the_link_is_no_failure(self):
        from c64cast.hw.backend import LinkError

        scene = FakeScene("A", frames_until_done=10_000_000)

        def setup_on_a_dead_link() -> None:
            scene.setup_count += 1
            scene.is_done = True
            raise LinkError("link down")

        scene.setup = setup_on_a_dead_link
        api = FakeApi()
        api.answers = False
        pl = Playlist([scene], api, target_fps=30.0, heartbeat_interval=0.0, loop=True)
        pl.stop_event.set()
        with self.assertLogs("c64cast", level="INFO") as cap:
            pl._advance()
        self.assertFalse(pl.failed_to_start)
        self.assertFalse([r for r in cap.records if r.levelno >= logging.ERROR])


class _PlaylistFakeAPI(FakeAPI):
    """The scene-facing fake, plus what the run loop itself reads."""

    def __init__(self):
        super().__init__()
        self.stats = {"writes": 0, "skipped": 0, "errors": 0, "bytes": 0}

    def format_write_latency(self):
        return None

    def link_answers(self):
        return True


@unittest.skipUnless(MIDI_AVAILABLE, "mido not installed (midi extra)")
class SetupFailureOfARealSceneTest(unittest.TestCase):
    def test_a_midi_scene_whose_port_is_gone_is_torn_down_and_skipped(self):
        from c64cast.sid.midi_scene import MidiScene

        api = _PlaylistFakeAPI()
        midi = MidiScene(api, None, port="Keystation")
        good = FakeScene("GOOD", frames_until_done=2)
        stop = threading.Event()
        pl = Playlist(
            [midi, good],
            api,
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=_transition_factory()[0],
            loop=False,
        )
        arm_deadline(self, 5.0, stop.set)
        with (
            mock.patch.object(_midi, "mido") as fake_mido,
            self.assertLogs("c64cast.app.playlist", level="ERROR") as cap,
        ):
            fake_mido.get_input_names.return_value = ["IAC Driver Bus 1"]
            pl.run()
        self.assertTrue(
            any("scene 'MIDI' could not start (RuntimeError" in line for line in cap.output),
            f"expected the setup failure, got: {cap.output!r}",
        )
        self.assertEqual(good.setup_count, 1, "the scene after it must still play")
        self.assertIn("SILENCE", api.regs, "the SID its setup programmed must be silenced")


class LoneSceneWhoseOwnGuardIsGoneTest(unittest.TestCase):
    """A raise that a scene used to catch in its own setup reaches the
    playlist, which names the scene and the cause."""

    def test_a_lone_launcher_whose_launch_raises_fails_to_start(self):
        from c64cast.scenes.scenes import LauncherScene

        tmp = tempfile.mkdtemp()
        prg = os.path.join(tmp, "demo.prg")
        with open(prg, "wb") as f:
            f.write(b"\x01\x08")
        api = _PlaylistFakeAPI()
        api.launch_program = mock.Mock(side_effect=RuntimeError("upload refused"))
        api.reset = mock.Mock()
        scene = LauncherScene(api, prg, input_source="none", reset_before_launch=False)
        pl = Playlist([scene], api, target_fps=10000.0, heartbeat_interval=0.0)
        arm_deadline(self, 5.0, pl.stop_event.set)
        with self.assertLogs("c64cast.app.playlist", level="ERROR") as cap:
            pl.run()
        errors = [r.getMessage() for r in cap.records]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(repr(scene.name), errors[0])
        self.assertIn("upload refused", errors[0])
        self.assertTrue(pl.failed_to_start)


class _EndsAtSetup(FakeScene):
    """A scene whose setup records why it cannot start and ends it, as a
    missing file does."""

    setup_failure = "its file is missing"

    def setup(self):
        super().setup()
        self.is_done = True


class PlaylistWithNoSceneThatStartsTest(unittest.TestCase):
    """A multi-scene playlist skips a scene that cannot start, but one where
    no scene can start has nothing to play."""

    def _playlist(self, scenes, loop):
        stop = threading.Event()
        pl = Playlist(
            scenes,
            FakeApi(),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            stop_event=stop,
            interstitial_factory=_transition_factory()[0],
            loop=loop,
        )
        arm_deadline(self, 5.0, stop.set)
        return pl

    def test_a_pass_in_which_no_scene_starts_stops_the_run(self):
        for loop in (True, False):
            with self.subTest(loop=loop):
                raising = FakeScene("X", raise_on_setup=True)
                ending = _EndsAtSetup("Y")
                pl = self._playlist([raising, ending], loop)
                with self.assertLogs("c64cast.app.playlist", level="INFO") as cap:
                    pl.run()
                errors = [r.getMessage() for r in cap.records if r.levelno == logging.ERROR]
                self.assertTrue(pl.failed_to_start)
                self.assertEqual(ending.setup_count, 1, "a second pass was started")
                self.assertTrue(any("none of the 2 scenes" in e for e in errors), errors)
                self.assertTrue(any("setup blew up in X" in e for e in errors), errors)

    def test_failures_spread_over_passes_with_starts_between_are_skipped(self):
        first_fails = FakeScene("X", frames_until_done=2)
        later_fail = FakeScene("Y", frames_until_done=2)
        attempts = {"X": 0, "Y": 0}

        def failing_when(scene, fails):
            setup = scene.setup

            def attempt():
                attempts[scene.name] += 1
                scene.raise_on_setup = fails(attempts[scene.name])
                setup()

            scene.setup = attempt

        failing_when(first_fails, lambda n: n == 1)
        failing_when(later_fail, lambda n: n >= 2)
        pl = self._playlist([first_fails, later_fail], loop=True)
        driven = _drive(pl.stop_event, lambda: first_fails.setup_count >= 3)
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl.run()
        driven["thread"].join(timeout=10.0)
        self.assertTrue(driven["ok"], "the playlist stopped playing X")
        self.assertFalse(pl.failed_to_start)

    def test_a_failure_before_a_reload_does_not_count_against_the_new_list(self):
        pl = self._playlist([FakeScene("OLD", raise_on_setup=True), FakeScene("OLD2")], loop=True)
        with self.assertLogs("c64cast.app.playlist", level="ERROR"):
            pl._set_up_listed_scene(pl.scenes[0])
        new = [FakeScene("NEW", raise_on_setup=True), FakeScene("NEW2")]
        pl.request_reload(new)
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            pl._apply_reload()
            pl._set_up_listed_scene(new[0])
        self.assertFalse(pl.failed_to_start)


if __name__ == "__main__":
    unittest.main()
