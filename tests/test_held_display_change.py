"""The Commodore key while the show is paused: `Playlist._show_while_held` shows
the frame the scene stopped at in its next display mode, and stays paused."""

from __future__ import annotations

import time
import unittest
from collections.abc import Callable
from typing import Any, NamedTuple, cast
from unittest import mock

import numpy as np
from _fakes import FakeAPI, quiet_logging, wait_for
from test_display_change import FRAME_SOURCES, LIVE_SOURCES, _ShowTestCase
from test_playlist import FakeScene, ScriptedStopEvent

from c64cast.app.playlist import Playlist
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.scenes import scenes
from c64cast.scenes.effects import FrameEffect, TrailsEffect
from c64cast.scenes.scenes import Scene, VideoScene
from c64cast.scenes.text_surface import message_codes
from c64cast.video.video import DecodeTarget

MOVING_SOURCES = ("video", "webcam", "generative", "wled")


class _Drawn(NamedTuple):
    mode: str
    img: np.ndarray
    t: float


class _ReactsToTheBeat(FrameEffect):
    """Notes what it is given."""

    mod_source = "clock"
    seen: list[Any] = []

    def apply(self, frame: np.ndarray, t: float, modulation: Any = None) -> np.ndarray:
        self.seen.append(modulation)
        return frame


class _HeldTestCase(_ShowTestCase):
    """`_hold` runs a pause whose polls each take the next of its steps."""

    def _show(
        self, kind: str, display: str, *, api: FakeAPI | None = None, **kwargs: Any
    ) -> tuple[Playlist, Scene, FakeAPI]:
        pl, scene, api = super()._show(kind, display, api=api, **kwargs)
        if kind == "video":
            shown = cast(VideoScene, scene)
            self.assertTrue(
                wait_for(lambda: self._frames(pl) or shown._picture_on_screen() is not None)
            )
        return pl, scene, api

    def setUp(self) -> None:
        super().setUp()
        self.drawn: list[_Drawn] = []
        render = scenes._render_with_overlays

        def watched(
            mode: Any, api_: Any, img: Any, overlays: Any, t: float, *rest: Any, add_text: Any
        ) -> None:
            shown = [img]

            def noted(img: np.ndarray, t: float) -> np.ndarray:
                shown.append(add_text(img, t))
                return shown[-1]

            render(mode, api_, img, overlays, t, *rest, add_text=noted)
            self.drawn.append(_Drawn(mode.name, shown[-1], t))

        patcher = mock.patch.object(scenes, "_render_with_overlays", watched)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _hold(self, pl: Playlist, *steps: Callable[[], object]) -> None:
        stop = ScriptedStopEvent()
        stop.steps = [*cast(Any, steps), pl.resume_event.set]
        pl.pause_event.set()
        with mock.patch.object(pl, "stop_event", stop), quiet_logging():
            pl._handle_pause()
        self.assertEqual(stop.steps, [], "the pause ended before its steps did")


class HeldPictureTest(_HeldTestCase):
    def test_a_press_draws_the_frame_on_screen_again_in_the_next_mode(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                self._frames(pl)
                picture, t = scene._picture_on_screen(), scene._drawn_at
                self.drawn.clear()
                still_paused = []

                def look(pl: Playlist = pl, still_paused: list[bool] = still_paused) -> None:
                    still_paused.append(pl.pause_event.is_set() and not pl.resume_event.is_set())

                self._hold(pl, pl.display_event.set, lambda: None, look, look)
                assert scene.display_mode is not None and picture is not None
                self.assertEqual(scene.display_mode.name, "mcm")
                self.assertEqual({d.mode for d in self.drawn}, {"mcm"})
                self.assertEqual({d.t for d in self.drawn}, {t})
                self.assertEqual(still_paused, [True, True])
                self.assertIs(pl.current, scene)
                self.assertIsNone(scene.held_at)
                if kind not in ("video", "slideshow"):  # these read theirs again, finer
                    self.assertIs(scene._picture_on_screen(), picture)

    def test_each_press_shows_the_next_mode_and_the_scene_plays_on_in_the_last(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, api = self._show(kind, "petscii")
                self.drawn.clear()
                presses = [pl.display_event.set, lambda: None] * 5
                self._hold(pl, *presses)
                modes = list(dict.fromkeys(d.mode for d in self.drawn))
                self.assertEqual(modes, ["mcm", "dmcm", "hires", "mhires", "petscii"])
                api.ops.clear()
                scene.redraw()
                self.assertTrue(
                    wait_for(lambda pl=pl, api=api: self._frames(pl) or bool(api.ops)),
                    "nothing was drawn after the pause",
                )
                self.assertFalse(scene.is_done)
                self._press(pl)
                assert scene.display_mode is not None
                self.assertEqual(scene.display_mode.name, "mcm")

    def test_nothing_is_drawn_until_a_press_and_once_after_it(self):
        pl, scene, _ = self._show("generative", "petscii")
        self.drawn.clear()
        counts = []

        def count() -> None:
            counts.append(len(self.drawn))

        with mock.patch.object(pl, "post_osd"):
            self._hold(pl, count, count, pl.display_event.set, count, count, count)
        self.assertEqual(counts, [0, 0, 1, 1, 1])

    def test_the_new_modes_name_leaves_the_picture_again(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "hires")
                self.drawn.clear()

                def expire(scene: Scene = scene) -> None:
                    self.assertEqual(scene.osd.current(), "mhires")
                    scene.osd._expires_at = 0.0

                self._hold(pl, pl.display_event.set, expire, lambda: None)
                self.assertGreaterEqual(len(self.drawn), 2)
                named, plain = self.drawn[0].img, self.drawn[-1].img
                self.assertTrue(named.shape != plain.shape or bool(np.any(named != plain)))

    def test_a_write_the_link_lost_is_made_good(self):
        pl, _, api = self._show("generative", "petscii")
        self.drawn.clear()

        def lose_one() -> None:
            cast(Any, api).delivery_epoch += 1

        with mock.patch.object(pl, "post_osd"):
            self._hold(pl, pl.display_event.set, lose_one, lambda: None, lambda: None)
        self.assertEqual(len(self.drawn), 2)

    def test_a_picture_is_drawn_until_its_mode_has_shown_it(self):
        pl, scene, _ = self._show("generative", "petscii")
        self.drawn.clear()

        def wanted(again: bool) -> None:
            assert scene.display_mode is not None
            scene.display_mode.push_again = again

        with mock.patch.object(pl, "post_osd"):
            self._hold(
                pl,
                pl.display_event.set,
                lambda: wanted(True),
                lambda: None,
                lambda: wanted(False),
                lambda: None,
            )
        self.assertEqual(len(self.drawn), 3)

    def test_a_video_shows_the_finer_picture_once_it_is_decoded(self):
        def target(scene: VideoScene, aspect: float) -> DecodeTarget | None:
            assert scene.display_mode is not None
            return DecodeTarget(8, 8, 1.0) if scene.display_mode.name == "petscii" else None

        patcher = mock.patch.object(VideoScene, "decode_target", target)
        patcher.start()
        self.addCleanup(patcher.stop)
        pl, scene, _ = self._show("video", "petscii")
        source = cast(VideoScene, scene).source
        assert source is not None
        coarse = source.shown_picture()
        assert coarse is not None

        def finer() -> None:
            self.assertTrue(
                wait_for(lambda: cast(np.ndarray, source.shown_picture()).shape > coarse.shape)
            )

        self.drawn.clear()
        with mock.patch.object(pl, "post_osd"):
            self._hold(pl, pl.display_event.set, finer, lambda: None, lambda: None)
        self.assertGreater(self.drawn[-1].img.shape, coarse.shape)
        self.assertLessEqual(len(self.drawn), 2)

    def test_the_debug_label_stays_the_frames_own(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "mcm")
                scene.show_frame_numbers = True
                scene.redraw()
                labels: list[str] = []

                def label(img: np.ndarray, text: str, labels: list[str] = labels) -> np.ndarray:
                    labels.append(text)
                    return img

                with mock.patch.object(scenes, "_annotate_frame_number", label):
                    self._frames(pl)
                    before = labels[-1]
                    labels.clear()
                    self._hold(pl, lambda: time.sleep(0.3), pl.display_event.set, lambda: None)
                self.assertEqual(set(labels), {before})

    def test_a_live_picture_gets_a_forced_palette_the_old_mode_had_none_of(self):
        self.cfg.color.force_palette = True
        for kind in LIVE_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                maps: list[Any] = []

                def found(scene: Scene = scene, maps: list[Any] = maps) -> None:
                    assert scene.display_mode is not None
                    maps.append(scene.display_mode._color_map)
                    self.assertTrue(
                        wait_for(
                            lambda: cast(Any, scene)._rolling_fp._pending is not None,
                            timeout_s=20.0,
                        )
                    )
                    self.drawn.clear()

                with mock.patch.object(pl, "post_osd"):
                    self._hold(pl, pl.display_event.set, found, lambda: None, lambda: None)
                assert scene.display_mode is not None
                self.assertEqual(maps, [None])
                self.assertIsNotNone(scene.display_mode._color_map)
                self.assertEqual(len(self.drawn), 1)

    def test_the_effects_are_those_of_the_frame_it_stopped_at(self):
        pl, scene, _ = self._show("generative", "petscii")
        trails, beat = TrailsEffect(), _ReactsToTheBeat()
        beat.seen.clear()
        scene.effects = [trails, beat]
        scene.clock_modulation = mock.Mock(features=mock.Mock(side_effect=range(100)))
        self._frames(pl, 2)
        trail, heard = trails._prev, beat.seen[-1]
        self._hold(pl, pl.display_event.set, lambda: None)
        self.assertIs(trails._prev, trail)
        self.assertEqual(beat.seen[2:], [heard] * len(beat.seen[2:]))
        self.assertGreater(len(beat.seen), 2)
        self._frames(pl)
        self.assertNotEqual(beat.seen[-1], heard)
        self.assertIsNot(trails._prev, trail)

    def test_an_effect_keeps_none_of_the_text_drawn_over_the_picture(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "mcm")
                trails = TrailsEffect()
                scene.effects = [trails]
                texts: list[Any] = []

                def text(img: np.ndarray, *text: Any, texts: Any = texts) -> np.ndarray:
                    texts.append(text)
                    return np.full_like(img, 255)

                scene.show_frame_numbers = True
                scene.osd.post("PALETTE VIVID", 60.0)
                scene.redraw()
                with (
                    mock.patch.object(scenes, "_annotate_osd", text),
                    mock.patch.object(scenes, "_annotate_frame_number", text),
                ):
                    self._frames(pl)
                assert trails._prev is not None
                self.assertIn("PALETTE VIVID", [t[0] for t in texts])
                self.assertGreater(len(texts), 1)
                self.assertFalse((trails._prev == 255).all())

    def test_a_petscii_screen_spells_the_text_in_characters(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                scene.show_frame_numbers = True
                scene.osd.post("mcm", 60.0)
                scene.redraw()
                self._frames(pl)
                assert scene.display_mode is not None
                buffers = cast(dict[str, np.ndarray], scene.display_mode.last_buffers)
                screen = buffers["screen"].reshape(25, 40)
                color = buffers["color"].reshape(25, 40)
                label = message_codes(scene._frame_label(scene._drawn_at), 40)
                name = message_codes("mcm", 40)
                rows, cols = name.shape
                np.testing.assert_array_equal(screen[-rows:, :cols], name)
                self.assertEqual(set(color[-rows:, :cols].flat), {1})
                np.testing.assert_array_equal(screen[: len(label), : label.shape[1]], label)

    def test_music_reactive_pictures_keep_the_level_they_were_drawn_at(self):
        pl, scene, _ = self._show("generative", "petscii")
        heard = object()
        cast(Any, scene)._shown_modulation = heard
        with (
            mock.patch.object(cast(Any, scene).audio_source, "features", return_value=object()),
            mock.patch.object(scenes, "_render_with_overlays") as render,
        ):
            self._hold(pl, pl.display_event.set, lambda: None)
        self.assertIs(render.call_args.args[-1], heard)


class HeldPlaceTest(_HeldTestCase):
    def test_nothing_moves_on_while_the_picture_changes(self):
        for kind in MOVING_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                playing = cast(Any, scene)
                reader = playing.source
                name = "current_frame" if kind == "video" else "read"
                with mock.patch.object(reader, name, wraps=getattr(reader, name)) as read:
                    self._hold(pl, pl.display_event.set, lambda: None, lambda: None)
                read.assert_not_called()

    def test_a_slide_keeps_the_time_it_had_left(self):
        pl, scene, _ = self._show("slideshow", "petscii")
        slides = cast(Any, scene)
        shown_for = scene._drawn_at - slides._image_start
        path = slides._current_path
        self._hold(pl, pl.display_event.set, lambda: time.sleep(0.2))
        self.assertEqual(slides._current_path, path)
        # Drawn at the frame's own time, so only the pause itself is between them.
        self.assertGreater(slides._image_start + shown_for, scene._drawn_at + 0.15)

    def test_the_other_ways_out_of_a_pause_still_work_after_a_change(self):
        for kind in FRAME_SOURCES:
            for name, ends_unfrozen in (("skip_event", True), ("reload_event", False)):
                with self.subTest(kind, ends=name):
                    pl, scene, _ = self._show(kind, "petscii")
                    stop = ScriptedStopEvent()
                    stop.steps = [
                        cast(Any, pl.display_event.set),
                        cast(Any, getattr(pl, name).set),
                    ]
                    self.addCleanup(stop.set)
                    pl.pause_event.set()
                    with (
                        mock.patch.object(pl, "stop_event", stop),
                        mock.patch.object(scene, "unfreeze", wraps=scene.unfreeze) as unfreeze,
                        quiet_logging(),
                    ):
                        pl._handle_pause()
                        self.assertEqual(unfreeze.called, ends_unfrozen)
                        pl.drop_current()
                    assert scene.display_mode is not None
                    self.assertEqual(scene.display_mode.name, "mcm")
                    self.assertFalse(pl.pause_event.is_set())

    def test_the_sound_waits_for_the_resume(self):
        pl, scene, _ = self._show("webcam", "petscii")
        scene.audio = sound = mock.MagicMock()
        resumed = []

        def look() -> None:
            resumed.append(sound.resume_output.called)

        self._hold(pl, pl.display_event.set, look, look)
        self.assertEqual(resumed, [False, False])
        sound.resume_output.assert_called_once_with()

    def test_the_pitch_is_set_once_the_sound_goes_on(self):
        pl, scene, _ = self._show("generative", "petscii")
        rates = []
        with mock.patch.object(pl, "_set_nmi_rate_for") as rate:
            self._hold(
                pl,
                pl.display_event.set,
                lambda: rates.append(rate.called),
                lambda: rates.append(rate.called),
            )
            self.assertEqual(rates, [False, False])
            rate.assert_called_once_with(scene)
            rate.reset_mock()
            self._hold(pl, lambda: None)
            rate.assert_not_called()


class HeldChangeGoneWrongTest(_HeldTestCase):
    def test_a_mode_that_did_not_come_up_leaves_the_old_picture_and_the_pause(self):
        pl, scene, _ = self._show("generative", "petscii")
        mode = scene.display_mode
        self.drawn.clear()
        paused = []
        with mock.patch.object(scenes, "move_display", return_value=False):
            self._hold(pl, pl.display_event.set, lambda: paused.append(pl.pause_event.is_set()))
        self.assertEqual(paused, [True])
        self.assertIs(scene.display_mode, mode)
        self.assertEqual([d.mode for d in self.drawn], ["petscii"])

    def test_a_scene_with_no_other_mode_stays_paused_and_untouched(self):
        pl, scene, api = self._show("generative", "petscii")
        assert scene.display_switch is not None
        self.drawn.clear()
        api.ops.clear()
        writes = []
        with mock.patch.object(scene.display_switch, "displays", return_value=("petscii",)):
            self._hold(pl, pl.display_event.set, lambda: None, lambda: writes.append(list(api.ops)))
        self.assertEqual((self.drawn, writes), ([], [[]]))

    def test_a_link_that_is_down_is_tried_again(self):
        pl, scene, _ = self._show("generative", "petscii")
        draw = scene._draw
        tries = []

        def down_at_first(img: np.ndarray, t: float) -> None:
            tries.append(t)
            if len(tries) == 1:
                raise LinkError("down")
            draw(img, t)

        with (
            mock.patch.object(scene, "_draw", down_at_first),
            mock.patch.object(pl, "post_osd"),
        ):
            self._hold(pl, pl.display_event.set, lambda: None, lambda: None, lambda: None)
        self.assertEqual(len(tries), 2)
        self.assertFalse(scene.is_done)

    def _hold_until_it_ends(self, pl: Playlist) -> None:
        stop = ScriptedStopEvent()
        stop.steps = [pl.display_event.set]
        self.addCleanup(stop.set)
        pl.pause_event.set()
        with mock.patch.object(pl, "stop_event", stop):
            pl._handle_pause()
        self.assertFalse(pl.pause_event.is_set())

    def test_a_picture_that_cannot_be_drawn_ends_the_scene(self):
        pl, scene, _ = self._show("generative", "petscii")
        with (
            mock.patch.object(scene, "_draw", side_effect=RuntimeError("no picture")),
            mock.patch.object(scene, "unfreeze") as unfreeze,
            self.assertLogs("c64cast.app.playlist", "ERROR") as cap,
        ):
            self._hold_until_it_ends(pl)
        self.assertIn("ending it", cap.output[-1])
        self.assertTrue(scene.is_done)
        unfreeze.assert_not_called()

    def test_a_link_that_took_both_pictures_plays_the_scene_from_its_start(self):
        pl, scene, _ = self._show("generative", "petscii")
        with (
            mock.patch.object(scene, "move_to_display", side_effect=LinkError("gone")),
            mock.patch.object(scene, "unfreeze") as unfreeze,
            self.assertLogs("c64cast.app.playlist", "WARNING"),
        ):
            self._hold_until_it_ends(pl)
        unfreeze.assert_not_called()
        self.assertIs(pl.current, scene)
        self.assertIsNone(scene.held_at)
        self._frames(pl)
        self.assertFalse(scene.is_done)


class TornDownPauseTest(_HeldTestCase):
    def _playlist_of(self, scene: Any, **kwargs: Any) -> Playlist:
        return Playlist(
            cast(Any, [scene]),
            cast(C64Backend, self._api()),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            loop=False,
            **kwargs,
        )

    def test_a_pause_says_when_it_left_no_picture_to_change(self):
        for freezes in (True, False):
            with self.subTest(freezes=freezes):
                scene = FakeScene("A", freezes=freezes)
                pl = self._playlist_of(scene)
                pl.current = cast(Any, scene)
                cast(Any, pl.api).pause_idle = lambda: None
                cast(Any, pl.api).reset = lambda: None
                cast(Any, pl.api).run_basic_clear_loop = lambda: None
                idled = []
                self._hold(pl, lambda pl=pl, idled=idled: idled.append(pl.pause_idled.is_set()))
                self.assertEqual(idled, [not freezes])
                self.assertFalse(pl.pause_idled.is_set())

    def test_each_controller_is_told(self):
        poller, vision = mock.Mock(), mock.Mock()
        pl = self._playlist_of(FakeScene("A"), key_poller=poller, vision_controller=vision)
        with quiet_logging():
            pl.run()
        for controller in (poller, vision):
            self.assertIs(controller.start.call_args.kwargs["pause_idled"], pl.pause_idled)


del _ShowTestCase


if __name__ == "__main__":
    unittest.main()
