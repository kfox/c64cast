"""The Commodore key during a show: `Playlist._change_display` moves the running
scene to its next display mode, and everything that followed the old mode
follows the new one."""

from __future__ import annotations

import tempfile
import time
import unittest
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import cv2
import numpy as np
from _fakes import FakeAPI, new_streamer, quiet_logging, wait_for
from test_display_switch import TR, U64, _machine, _SwitchTestCase
from test_generative import _write_av_clip
from test_hardware_palette import _mock_control
from test_playlist import FakeScene

from c64cast.app.config import SceneCfg
from c64cast.app.playlist import Playlist
from c64cast.audio.audio import AudioStreamer
from c64cast.hw import hardware_palette as hp
from c64cast.hw.backend import C64Backend, LinkError
from c64cast.scenes import scenes
from c64cast.scenes.interstitial import InterstitialScene
from c64cast.scenes.overlays.menu import MenuOverlay
from c64cast.scenes.scenes import Scene, SlideshowScene, VideoScene
from c64cast.video.modes import MCMDisplayMode, MultiHiresDisplayMode
from c64cast.video.palette import ColorMap
from c64cast.video.palette_shots import PaletteShot, PaletteShotTracker
from c64cast.video.video import ensure_pyav

FPS = 30
FRAME_SOURCES = ("video", "slideshow", "webcam", "generative", "wled")
LIVE_SOURCES = ("webcam", "generative", "wled")


def _picture(shift: int = 0) -> np.ndarray:
    ramp = np.linspace(0, 255, 320, dtype=np.uint8)
    img = np.stack([np.tile(np.roll(ramp, k * 100 + shift), (200, 1)) for k in range(3)], axis=-1)
    return cast(np.ndarray, img)


class _Camera:
    """A webcam whose picture never stands still."""

    def __init__(self) -> None:
        self.reads = 0

    def read(self) -> np.ndarray:
        self.reads += 1
        return _picture(self.reads)


class _ShowTestCase(_SwitchTestCase):
    """One real scene of any kind, played by a playlist."""

    clip: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.clip = f"{tmp.name}/clip.mkv"
        if ensure_pyav():
            _write_av_clip(cls.clip, 4.0, fps=FPS, rate=8000, gop=15, ramp=True, chunk_s=0.05)
        for name in ("a.png", "b.png"):
            cv2.imwrite(f"{tmp.name}/{name}", _picture())
        cls.slides = tmp.name

    def _cfg(self, kind: str, display: str) -> SceneCfg:
        if kind == "video" and not ensure_pyav():
            self.skipTest("PyAV (video extra) not installed")
        extra: dict[str, Any] = {
            "video": {"file": self.clip},
            "slideshow": {"file": f"{self.slides}/*.png"},
            "webcam": {},
            "generative": {"source": "plasma"},
            "wled": {},
        }[kind]
        return SceneCfg(type=kind, display=display, **extra)

    def _api(self, profile: Any = TR, **kwargs: Any) -> FakeAPI:
        api = _machine(profile, **kwargs)
        cast(Any, api).stats = {"writes": 0, "skipped": 0, "errors": 0, "bytes": 0}
        cast(Any, api).format_write_latency = lambda: None
        cast(Any, api).link_answers = lambda: True
        cast(Any, api).hardware_palette = None
        if kwargs.get("kawari"):
            machine = cast(Any, api)
            machine.kawari = mock.MagicMock(name="kawari")
            machine.read_memory = lambda address, length, timeout=1.0: bytes(length)
            machine.write_spans = lambda spans: machine.ops.append(("write_spans", spans))
            machine.span_window_bytes = 64
        return api

    def _playlist(self, scene: Scene, api: FakeAPI, **kwargs: Any) -> Playlist:
        return Playlist(
            [scene], cast(C64Backend, api), target_fps=10000.0, heartbeat_interval=0.0, **kwargs
        )

    def _show(
        self, kind: str, display: str, *, api: FakeAPI | None = None, **kwargs: Any
    ) -> tuple[Playlist, Scene, FakeAPI]:
        api = api or self._api()
        scene = self._scene(api, self._cfg(kind, display))
        if kind == "webcam":
            cast(Any, scene).source = _Camera()
        if kind == "wled":
            receiver = mock.Mock(latest=_Camera().read)
            cast(Any, scene).source._receiver = receiver
        pl = self._playlist(scene, api, **kwargs)
        with quiet_logging():
            pl.safe_setup(scene)
        self.assertFalse(pl.setup_failed(scene))
        pl.current = scene
        self._frames(pl, 2)
        return pl, scene, api

    def _frames(self, pl: Playlist, n: int = 1) -> None:
        for _ in range(n):
            assert pl.current is not None
            with quiet_logging():
                pl.run_one_frame(pl.current, time.time())

    def _press(self, pl: Playlist) -> None:
        pl.display_event.set()
        self._frames(pl)
        self.assertFalse(pl.display_event.is_set())


class EverySceneTypeTest(_ShowTestCase):
    def test_each_press_shows_the_next_mode_until_the_first_comes_round_again(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, api = self._show(kind, "petscii")
                shown = []
                for _ in range(5):
                    self._press(pl)
                    assert scene.display_mode is not None
                    shown.append(scene.display_mode.name)
                    api.ops.clear()
                    scene.redraw()
                    self.assertTrue(
                        wait_for(lambda pl=pl, api=api: self._frames(pl) or bool(api.ops)),
                        f"{shown[-1]} drew nothing",
                    )
                self.assertEqual(shown, ["mcm", "dmcm", "hires", "mhires", "petscii"])
                self.assertFalse(scene.is_done)
                self.assertIs(pl.current, scene)

    def test_a_forced_palette_and_a_fit_go_with_the_picture(self):
        self.cfg.color.auto_fit = self.cfg.color.force_palette = True
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "mcm")
                old = scene.display_mode
                assert old is not None
                if kind in LIVE_SOURCES:
                    old.set_color_map(ColorMap(np.zeros((8, 8, 8), np.uint8), 5, (0, 1)))
                fit, cmap = old._color_fit, old._color_map
                self.assertIsNotNone(cmap)
                pl._change_display(scene)
                mode = scene.display_mode
                assert mode is not None
                self.assertIsNot(mode, old)
                if kind == "slideshow":  # both found anew in the slide at its new size
                    self.assertIsNotNone(mode._color_map)
                    self.assertIsNotNone(mode._color_fit)
                else:
                    self.assertIs(mode._color_map, cmap)
                    self.assertIs(mode._color_fit, fit)

    def test_a_live_sources_palette_search_runs_only_in_a_mode_that_uses_it(self):
        self.cfg.color.force_palette = True
        for kind in LIVE_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                searches = []
                for display in ("mcm", "dmcm", "hires", "mhires"):
                    self._press(pl)
                    assert scene.display_mode is not None
                    self.assertEqual(scene.display_mode.name, display)
                    searches.append(cast(Any, scene)._rolling_fp)
                mcm, dmcm, hires, mhires = searches
                self.assertIsNotNone(mcm)
                self.assertIsNone(hires)
                self.assertIsNotNone(mhires)
                self.assertFalse(mcm._poll.is_running())
                self.assertIn(dmcm, (None, mcm))

    def test_the_palette_search_keeps_what_it_found_between_modes_that_share_it(self):
        self.cfg.color.force_palette = True
        for kind in LIVE_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "mcm")
                search = cast(Any, scene)._rolling_fp
                self.assertIsNotNone(search)
                assert scene.display_switch is not None
                mode = scene.display_switch.build("mhires")
                with mock.patch.object(scene.display_switch, "next_mode", return_value=mode):
                    self._press(pl)
                self.assertIs(cast(Any, scene)._rolling_fp, search)
                self.assertTrue(search._poll.is_running())

    def test_a_brightness_set_from_an_app_stays(self):
        for kind in FRAME_SOURCES:
            with self.subTest(kind):
                pl, scene, _ = self._show(kind, "petscii")
                assert scene.display_mode is not None
                scene.display_mode.user_dim = 0.4
                self._press(pl)
                self.assertEqual(scene.display_mode.name, "mcm")
                self.assertEqual(scene.display_mode.user_dim, 0.4)

    def test_a_scene_with_its_own_colors_shows_them_in_every_mode(self):
        self.cfg.color.hardware_palette = "source"
        for kind in ("video", "slideshow"):
            for machine, kawari in ((U64, False), (TR, True)):
                with self.subTest(kind, kawari=kawari):
                    control = _mock_control()
                    if kawari:
                        control.goes_from_host = False
                        control.frame_cue = hp.KawariPaletteWriter.frame_cue
                    api = self._api(machine, kawari=kawari)
                    cast(Any, api).hardware_palette = control
                    pl, scene, _ = self._show(kind, "petscii", api=api)
                    for _ in range(5):
                        self._press(pl)
                        self.assertFalse(scene.is_done)
                    control.show_machine.assert_not_called()


class CarriedOverTest(_ShowTestCase):
    def test_the_frame_rate_is_the_new_modes(self):
        pl, scene, _ = self._show("generative", "petscii", api=self._api(U64))
        self.assertIsNone(scene.target_fps)
        for _ in range(4):
            self._press(pl)
        assert scene.display_mode is not None
        self.assertEqual((scene.display_mode.name, scene.target_fps), ("mhires", 30.0))
        self._press(pl)
        self.assertEqual((scene.display_mode.name, scene.target_fps), ("petscii", None))

    def test_a_fade_in_under_way_ends_at_full_brightness(self):
        pl, scene, _ = self._show("generative", "petscii", fade_duration_s=5.0)
        assert scene.display_mode is not None
        self.assertLess(scene.display_mode.fade_alpha, 1.0)
        self._press(pl)
        self._frames(pl, 2)
        self.assertEqual(scene.display_mode.fade_alpha, 1.0)
        self.assertEqual(pl.fades.fade_in_remaining, 0)

    def test_an_open_menu_closes(self):
        pl, scene, api = self._show("generative", "petscii")
        overlay = MenuOverlay(
            scene,
            cast(C64Backend, api),
            can_save=False,
            prompt_to_save=False,
            save_fn=lambda: True,
        )
        pl.menu.overlay = overlay
        scene.overlays.append(overlay)
        pl.menu_active.set()
        self._press(pl)
        self.assertIsNone(pl.menu.overlay)
        self.assertFalse(pl.menu_active.is_set())
        self.assertNotIn(overlay, scene.overlays)

    def test_a_setting_changed_live_is_changed_in_the_next_mode(self):
        pl, scene, _ = self._show("generative", "mcm")
        mode = cast(MCMDisplayMode, scene.display_mode)
        mode.dither_strength = 1.75
        mode.set_live_choice(cast(Any, scene.api), "color_match", "rgb")
        assert scene.display_switch is not None
        with mock.patch.object(
            scene.display_switch, "displays", return_value=("mcm", "mhires", "petscii")
        ):
            self._press(pl)
        after = cast(MultiHiresDisplayMode, scene.display_mode)
        self.assertEqual(after.name, "mhires")
        self.assertEqual(after.dither_strength, 1.75)
        self.assertEqual(after.get_live_choice("color_match"), "rgb")

    def _to(self, pl: Playlist, scene: Scene, display: str) -> Any:
        for _ in range(8):
            self._press(pl)
            assert scene.display_mode is not None
            if scene.display_mode.name == display:
                return scene.display_mode
        self.fail(f"{display} never came round")

    def test_a_live_setting_outlasts_the_modes_that_do_not_have_it(self):
        pl, scene, api = self._show("generative", "mcm")
        mode = cast(MCMDisplayMode, scene.display_mode)
        mode.set_live_choice(cast(Any, api), "palette_mode", "vivid")
        mode.set_live_choice(cast(Any, api), "dither_method", "atkinson")
        mode.dither_strength = 1.75
        for display in ("mhires", "mcm"):
            after = self._to(pl, scene, display)
            self.assertEqual(after.palette_mode, "vivid")
            self.assertEqual(after.get_live_choice("dither_method"), "atkinson")
            self.assertEqual(after.dither_strength, 1.75)

    def test_a_live_setting_put_back_is_carried_as_it_is_now(self):
        pl, scene, api = self._show("generative", "mcm")
        cast(Any, scene.display_mode).set_live_choice(api, "palette_mode", "vivid")
        self._to(pl, scene, "mhires").set_live_choice(api, "palette_mode", "percell")
        self.assertEqual(self._to(pl, scene, "mcm").palette_mode, "percell")

    def test_a_mode_that_pins_a_setting_does_not_undo_it(self):
        pl, scene, api = self._show("generative", "mcm")
        cast(Any, scene.display_mode).set_live_choice(api, "color_match", "rgb")
        assert scene.display_switch is not None
        build = scene.display_switch.build

        def pinning(display: str) -> Any:
            mode = build(display)
            if display == "hires":
                cast(Any, mode)._blend_table = mock.Mock()
                cast(Any, mode)._perceptual = True
            return mode

        with mock.patch.object(scene.display_switch, "build", side_effect=pinning):
            with mock.patch.object(scenes, "move_display", return_value=True):
                for _ in range(2):
                    pl._change_display(scene)
                pinned = scene.display_mode
                pl._change_display(scene)
        self.assertEqual(cast(Any, pinned).get_live_choice("color_match"), "perceptual")
        self.assertEqual(cast(Any, scene.display_mode).get_live_choice("color_match"), "rgb")

    def test_a_forced_palette_turned_off_with_shift_stays_off(self):
        self.cfg.color.force_palette = True
        for presses, palette_mode in ((1, "percell"), (3, "vivid")):
            for kind in ("slideshow", "generative"):
                with self.subTest(kind, palette_mode=palette_mode):
                    pl, scene, api = self._show(kind, "mcm")
                    forced = cast(MCMDisplayMode, scene.display_mode)
                    forced.set_color_map(ColorMap(np.zeros((8, 8, 8), np.uint8), 5, (0, 1)))
                    for _ in range(presses):
                        forced.cycle_style(cast(C64Backend, api))
                    self.assertEqual(
                        (forced.palette_mode, forced._force_palette), (palette_mode, False)
                    )
                    after = self._to(pl, scene, "mhires")
                    self.assertEqual(
                        (after.palette_mode, after._force_palette), (palette_mode, False)
                    )
                    if kind == "generative":
                        self.assertIsNotNone(cast(Any, scene)._rolling_fp)

    def test_a_setting_left_alone_is_the_next_modes_own(self):
        pl, scene, _ = self._show("generative", "mcm")
        assert scene.display_mode is not None
        self.assertEqual(scene.display_mode.get_live_choice("dither_method"), "blue_noise")
        self._press(pl)
        self.assertEqual(scene.display_mode.name, "dmcm")
        self.assertEqual(scene.display_mode.get_live_choice("dither_method"), "ordered")

    def test_a_random_slideshow_keeps_the_chosen_mode_on_its_next_lap(self):
        pl, scene, _ = self._show("slideshow", "random")
        slides = cast(SlideshowScene, scene)
        self._press(pl)
        chosen = slides.display_mode
        assert chosen is not None
        with quiet_logging():
            pl.safe_teardown(scene)
            scene.prepare_next()
            pl.safe_setup(scene)
        self.assertEqual(cast(Any, scene.display_mode).name, chosen.name)
        self.assertEqual(slides.display_spec, chosen.name)

    def test_the_mode_lasts_for_that_scene_and_no_other(self):
        api = self._api()
        first = self._scene(api, self._cfg("generative", "petscii"))
        second = self._scene(api, self._cfg("generative", "petscii"))
        pl = Playlist(
            [first, second], cast(C64Backend, api), target_fps=10000.0, heartbeat_interval=0.0
        )
        before = repr(self.cfg)
        with quiet_logging():
            pl.safe_setup(first)
            pl.current = first
            self._press(pl)
            pl.safe_teardown(first)
            pl.safe_setup(second)
            self.assertEqual(cast(Any, second.display_mode).name, "petscii")
            pl.safe_teardown(second)
            pl.safe_setup(first)
        self.assertEqual(cast(Any, first.display_mode).name, "mcm")
        after = repr(self.cfg)
        self.assertEqual(after, before)

    def test_the_change_is_logged_and_shown(self):
        pl, scene, _ = self._show("generative", "petscii", config=self.cfg)
        with self.assertLogs("c64cast", "INFO") as cap:
            self.assertTrue(pl._change_display(scene))
        self.assertEqual(scene.osd.current(), "display mcm")
        self.assertTrue(any(f"display: {scene.name!r} → mcm" in line for line in cap.output))
        snapshots = [r for r in cap.records if r.name == "c64cast.recording"]
        self.assertEqual(len(snapshots), 1)
        self.assertIn("MCMDisplayMode", snapshots[0].getMessage())


class PitchTest(_ShowTestCase):
    """The host-fed DAC plays each display mode's own pitch correction."""

    MULTIPLIERS = {"petscii": 1.0, "mcm": 1.07}

    def _with_dac(self, *, adaptive: bool) -> tuple[Playlist, AudioStreamer]:
        st = new_streamer(host_dma_servo=True)
        st.nmi_rate_adaptive = adaptive
        st._worker_thread = cast(Any, SimpleNamespace(is_alive=lambda: True, join=lambda *_: None))
        self.addCleanup(setattr, st, "_worker_thread", None)
        pl, scene, _ = self._show("generative", "petscii")
        pl.audio, pl.audio_calibration = st, self.MULTIPLIERS
        with quiet_logging():
            pl._set_nmi_rate_for(scene)
        st.nmi.started = True
        st.nmi.latch = st.nmi.requested_compensated_latch()
        return pl, st

    def test_a_switch_writes_the_new_modes_timer_latch(self):
        pl, st = self._with_dac(adaptive=False)
        before = st.nmi.latch
        self._press(pl)
        self.assertEqual(st.nmi.pitch_multiplier, 1.07)
        self.assertLess(st.nmi.latch, before)
        self.assertEqual(st.nmi.latch, st.nmi.compensated_latch())

    def test_a_switch_starts_the_adaptive_loop_at_the_new_modes_seed(self):
        pl, st = self._with_dac(adaptive=True)
        self.assertEqual(st.nmi.mode, "petscii")
        self._press(pl)
        self.assertEqual(st.nmi.mode, "mcm")
        self.assertEqual(st.nmi.latch, st.nmi.seed_latch_for_mode("mcm"))

    def test_a_mode_that_did_not_come_up_keeps_the_old_rate(self):
        pl, st = self._with_dac(adaptive=False)
        assert pl.current is not None
        with mock.patch.object(pl.current, "move_to_display", return_value=False):
            self._press(pl)
        self.assertEqual(st.nmi.pitch_multiplier, 1.0)


class NothingToSwitchTest(_ShowTestCase):
    def test_a_press_over_a_scene_with_one_picture_does_nothing(self):
        blank_video = SceneCfg(type="video", file=self.clip, display="blank")
        for cfg in (SceneCfg(type="blank"), blank_video):
            with self.subTest(type=cfg.type):
                api = self._api()
                scene = self._scene(api, cfg)
                pl = self._playlist(scene, api)
                with quiet_logging():
                    pl.safe_setup(scene)
                pl.current = scene
                mode = scene.display_mode
                with mock.patch.object(scene, "move_to_display") as move:
                    self._press(pl)
                move.assert_not_called()
                self.assertIs(scene.display_mode, mode)
                self.assertFalse(scene.is_done)

    def test_a_scene_no_other_mode_fits_stays_as_it_is(self):
        pl, scene, _ = self._show("generative", "petscii")
        mode = scene.display_mode
        assert scene.display_switch is not None
        with mock.patch.object(scene.display_switch, "displays", return_value=("petscii",)):
            self._press(pl)
        self.assertIs(scene.display_mode, mode)
        self.assertFalse(scene.is_done)

    def test_a_scene_on_its_last_frame_is_not_switched(self):
        for how in ("done", "skipped"):
            with self.subTest(how):
                pl, scene, _ = self._show("generative", "petscii")
                if how == "skipped":
                    pl.single_scene = False
                    pl.skip_event.set()
                pl.display_event.set()
                with mock.patch.object(pl, "_change_display") as change, quiet_logging():
                    pl._apply_frame_events(scene, still_active=how != "done")
                change.assert_not_called()
                self.assertFalse(pl.display_event.is_set())

    def test_a_scene_kept_only_for_its_overlay_is_not_switched(self):
        """Its content is over, so nothing would draw a picture in the new mode."""
        pl, scene, _ = self._show("generative", "petscii")
        scene.overlays.append(cast(Any, SimpleNamespace(is_busy=lambda: True)))
        pl.display_event.set()
        with mock.patch.object(pl, "_change_display") as change:
            pl._apply_frame_events(scene, still_active=False)
        self.assertFalse(scene.is_done)
        change.assert_not_called()

    def test_a_press_during_a_setup_is_not_for_the_scene_set_up(self):
        pl, scene, _ = self._show("generative", "petscii")
        pl.display_event.set()
        with quiet_logging():
            pl.safe_teardown(scene)
            pl.safe_setup(scene)
        self.assertFalse(pl.display_event.is_set())

    def test_a_press_on_the_up_next_card_is_dropped(self):
        pl, scene, api = self._show("generative", "petscii")
        card = InterstitialScene(cast(C64Backend, api), "Next")
        pl.current = pl._card = cast(Any, card)
        pl.display_event.set()
        pl._apply_frame_events(card, still_active=True)
        self.assertFalse(pl.display_event.is_set())
        self.assertFalse(card.is_done)


class FailedMoveTest(_ShowTestCase):
    def _fail(self, scene: Scene, error: Exception) -> Any:
        return mock.patch.object(scene, "move_to_display", side_effect=error)

    def test_a_link_that_took_both_pictures_sets_the_scene_up_again(self):
        for held in (False, True):
            with self.subTest(audio_slot=held):
                pl, scene, _ = self._show("generative", "petscii")
                if held:
                    scene.__dict__["_audio_lock_held"] = True
                with (
                    self._fail(scene, LinkError("gone")),
                    mock.patch.object(pl, "_set_up_again", wraps=pl._set_up_again) as again,
                    self.assertLogs("c64cast.app.playlist", "WARNING") as cap,
                ):
                    if held:
                        again.side_effect = lambda *a, **k: None
                    self.assertFalse(pl._change_display(scene))
                self.assertIn("setting it up again", cap.output[0])
                again.assert_called_once_with(scene, claim_audio=held, after_restart=False)
                self.assertFalse(scene.is_done)
                self.assertIs(pl.current, scene)
                scene.__dict__.pop("_audio_lock_held", None)

    def test_the_run_ends_when_a_stop_comes_before_that_setup(self):
        pl, scene, _ = self._show("generative", "petscii")
        with quiet_logging():
            pl.safe_teardown(scene)

        def gone(_mode: Any) -> bool:
            pl.stop_event.set()
            raise LinkError("gone")

        with mock.patch.object(scene, "move_to_display", side_effect=gone):
            pl.display_event.set()
            with quiet_logging():
                pl.run()
        self.assertIsNone(pl.current)

    def test_any_other_error_ends_the_scene(self):
        pl, scene, _ = self._show("generative", "petscii")
        with (
            self._fail(scene, RuntimeError("no frame")),
            self.assertLogs("c64cast.app.playlist", "ERROR") as cap,
        ):
            self.assertFalse(pl._change_display(scene))
        self.assertIn("ending it", cap.output[0])
        self.assertTrue(scene.is_done)

    def test_a_mode_that_did_not_come_up_leaves_rate_and_brightness_alone(self):
        pl, scene, _ = self._show("generative", "petscii", api=self._api(U64))
        scene.target_fps = 17.0
        with mock.patch.object(scenes, "move_display", return_value=False):
            self._press(pl)
        self.assertEqual(scene.target_fps, 17.0)
        self.assertIsNone(scene.osd.current())


class ShotPalettesTest(_ShowTestCase):
    """A video or slideshow whose machine palette changes with its picture."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg.color.hardware_palette = "source"
        self.cfg.color.hardware_palette_shots = True
        self.control = _mock_control()
        self.control.load.return_value = True
        self.control.adopt.return_value = True

    def _palette_show(
        self, kind: str, display: str, *, kawari: bool
    ) -> tuple[Playlist, Scene, FakeAPI]:
        if kawari:
            self.control.goes_from_host = False
            self.control.frame_cue = hp.KawariPaletteWriter.frame_cue
        api = self._api(TR if kawari else U64, kawari=kawari)
        cast(Any, api).hardware_palette = self.control
        return self._show(kind, display, api=api)

    def _to(self, pl: Playlist, display: str) -> None:
        assert pl.current is not None and pl.current.display_switch is not None
        mode = pl.current.display_switch.build(display)
        with mock.patch.object(pl.current.display_switch, "next_mode", return_value=mode):
            self._press(pl)
        assert pl.current is not None
        self.assertIs(pl.current.display_mode, mode)

    def test_an_ultimates_video_follows_its_shots_across_a_switch(self):
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        video = cast(VideoScene, scene)
        pusher, source = video._shot_pusher, video.source
        assert pusher is not None and source is not None
        tracker = source.shot_tracker
        self.assertIsInstance(tracker, PaletteShotTracker)
        self._to(pl, "mcm")
        self.assertIs(video._shot_pusher, pusher)
        self.assertIs(source.shot_tracker, tracker)
        self.assertTrue(pusher._thread.is_alive())
        self.control.show.assert_called_once()

    def test_new_shots_are_shaped_by_the_mode_on_screen(self):
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        self._to(pl, "mcm")
        assert scene.display_mode is not None
        source = cast(VideoScene, scene).source
        assert source is not None and isinstance(source.shot_tracker, PaletteShotTracker)
        with mock.patch.object(scene.display_mode, "quantizer_input") as shape:
            source.shot_tracker._shape(_picture())
        shape.assert_called_once_with(mock.ANY, fitted=True)

    def test_the_shortest_stretch_is_the_new_modes(self):
        """A change that rides a frame is answered later than one sent behind it."""
        self.control.ack_delay_s.side_effect = lambda cued: 4.0 if cued else 0.5
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        source = cast(VideoScene, scene).source
        assert source is not None and isinstance(source.shot_tracker, PaletteShotTracker)
        sent_behind = source.shot_tracker.min_stretch_s
        self._to(pl, "mhires")
        assert scene.display_mode is not None
        self.assertTrue(scene.display_mode.cues_palette_changes)
        self.assertGreater(source.shot_tracker.min_stretch_s, sent_behind)

    def test_a_kawaris_video_is_cued_by_whichever_mode_commits(self):
        pl, scene, _ = self._palette_show("video", "kawari160", kawari=True)
        video = cast(VideoScene, scene)
        pusher = video._shot_pusher
        assert pusher is not None
        self._to(pl, "kawari320")
        self.assertIs(video._shot_pusher, pusher)
        cue = cast(Any, pusher._cue)
        self.assertIs(cue.func.__self__, scene.display_mode)

    def test_a_kawari_mode_that_cannot_cue_gets_one_palette_and_a_later_one_follows_again(self):
        pl, scene, _ = self._palette_show("video", "kawari160", kawari=True)
        video = cast(VideoScene, scene)
        first, source = video._shot_pusher, video.source
        assert first is not None and source is not None
        self.control.show.reset_mock()
        self._to(pl, "petscii")
        self.assertIsNone(video._shot_pusher)
        self.assertIsNone(source.shot_tracker)
        self.assertFalse(first._thread.is_alive())
        self.control.show.assert_called_once()
        self._to(pl, "kawari320")
        self.assertIsNotNone(video._shot_pusher)
        self.assertIsNotNone(source.shot_tracker)

    def test_with_shots_off_a_switch_starts_no_following(self):
        self.cfg.color.hardware_palette_shots = False
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        self._to(pl, "mcm")
        self.assertIsNone(cast(VideoScene, scene)._shot_pusher)

    def test_a_kawaris_slides_bring_their_colors_in_a_mode_that_cues_them(self):
        pl, scene, _ = self._palette_show("slideshow", "petscii", kawari=True)
        slides = cast(SlideshowScene, scene)
        self.assertIsNone(slides._slide_pusher)
        self._to(pl, "kawari160")
        cueing = slides._slide_pusher
        assert cueing is not None
        self.assertIs(cast(Any, cueing._cue).func.__self__, scene.display_mode)
        self._to(pl, "petscii")
        self.assertIsNone(slides._slide_pusher)
        self.assertFalse(cueing._thread.is_alive())

    def test_a_move_that_failed_carries_the_changes_on(self):
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        pusher = cast(VideoScene, scene)._shot_pusher
        assert pusher is not None
        with mock.patch.object(scenes, "move_display", return_value=False):
            self._press(pl)
        self.assertTrue(pusher._thread.is_alive())

    def test_nothing_is_sent_while_the_modes_change(self):
        pl, scene, _ = self._palette_show("video", "petscii", kawari=False)
        pusher = cast(VideoScene, scene)._shot_pusher
        assert pusher is not None
        alive = []
        move = scenes.move_display

        def watched(*args: Any) -> bool:
            alive.append(pusher._thread.is_alive())
            return move(*args)

        with mock.patch.object(scenes, "move_display", side_effect=watched):
            self._press(pl)
        self.assertEqual(alive, [False])


class _Control:
    """What a `ShotPusher` sends its machine, in order."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.machine_palette = _mock_control().machine_palette
        self.channel_bits = hp.UltimatePaletteWriter.channel_bits
        self.delay_s = 0.0
        self.loading: Callable[[Callable[[], bool]], bool] = lambda stop: True

    def ack_delay_s(self, cued: bool) -> float:
        return self.delay_s

    def load(self, table: np.ndarray, stop: Callable[[], bool]) -> bool:
        self.calls.append("load")
        return self.loading(stop)

    def adopt(self, table: np.ndarray) -> bool:
        self.calls.append("adopt")
        return True

    def go(self, cued: bool) -> None:
        self.calls.append(f"go cued={cued}")

    def ack(self, cued: bool) -> None:
        self.calls.append("ack")

    def abort(self, cued: bool) -> None:
        self.calls.append("abort")


class HeldPusherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.control = _Control()
        self.pusher = hp.ShotPusher(cast(hp.HardwarePalette, self.control))
        self.pusher.start()
        self.addCleanup(self.pusher.stop)
        self.shot = PaletteShot(0.0)
        self.shot.frames = [_picture()]

    def _show(self) -> None:
        self.assertTrue(self.pusher.before_render(self.shot))
        self.pusher.after_render()

    def test_a_loaded_table_loads_again_for_the_frame_still_to_come(self):
        self.pusher.ready(self.shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self.pusher.hold()
        self.assertEqual(self.control.calls, ["load", "abort"])
        self.pusher.carry_on(None)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self._show()
        self.assertEqual(self.control.calls[2:5], ["load", "adopt", "go cued=False"])

    def test_a_load_cut_short_is_made_again(self):
        self.control.loading = lambda stop: not wait_for(stop)
        self.pusher.ready(self.shot)
        self.assertTrue(wait_for(lambda: self.control.calls == ["load"]))
        self.pusher.hold()
        self.control.loading = lambda stop: True
        self.pusher.carry_on(None)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self._show()

    def test_a_change_on_its_way_is_answered_first(self):
        self.control.delay_s = 0.15
        self.pusher.ready(self.shot)
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self._show()
        began = time.monotonic()
        with mock.patch.object(hp, "HOLD_WAIT_S", 20.0):
            self.pusher.hold()
        self.assertLess(time.monotonic() - began, 10.0)
        self.assertEqual(self.control.calls, ["load", "adopt", "go cued=False", "ack"])

    def test_a_shot_found_meanwhile_waits_for_the_new_mode(self):
        self.pusher.hold()
        self.pusher.ready(self.shot)
        self.assertEqual(self.control.calls, [])
        self.pusher.carry_on(lambda: self.control.calls.append("cue"))
        self.assertTrue(self.pusher.wait_loaded(5.0))
        self._show()
        self.assertEqual(self.control.calls[:4], ["load", "adopt", "cue", "go cued=True"])


class RunLoopTest(_ShowTestCase):
    def test_the_playlist_hands_its_event_to_each_controller(self):
        scene = FakeScene("A")
        poller, vision = mock.Mock(), mock.Mock()
        pl = Playlist(
            cast(Any, [scene]),
            cast(Any, self._api()),
            target_fps=10000.0,
            heartbeat_interval=0.0,
            key_poller=poller,
            vision_controller=vision,
            loop=False,
        )
        with quiet_logging():
            pl.run()
        for controller in (poller, vision):
            self.assertIs(controller.start.call_args.kwargs["display_event"], pl.display_event)


if __name__ == "__main__":
    unittest.main()
