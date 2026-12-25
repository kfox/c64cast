"""Tests for the on-C64 MenuOverlay: context-sensitive option model, nav
state machine, live-apply wiring, save flow, and mode-dispatched rendering."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import cast
from unittest import mock

import numpy as np
from _fakes import FakeAPI, quiet_logging

from c64cast.app.config import Config, SceneCfg
from c64cast.app.playlist import Playlist
from c64cast.hw.backend import BufferedWriteBackend, C64Backend, LinkError
from c64cast.hw.c64 import KEYBUF, SCREEN
from c64cast.scenes.overlays.menu import MenuItem, MenuOverlay, build_menu_items, can_show_menu
from c64cast.scenes.scenes import Scene
from c64cast.video.modes import MultiHiresDisplayMode


class BitmapMode:
    """mhires-like display: supports set_palette_mode, no set_style."""

    name = "mhires"
    use_reu_staged = False

    def __init__(self):
        self.palette_mode = "percell"
        self.calls: list[str] = []

    def set_palette_mode(self, api, v, *, force_palette=None):
        self.palette_mode = v
        self.calls.append(v)
        return f"palette_mode={v}"

    def shown_pages(self):
        return SCREEN.BITMAP, SCREEN.RAM


class PetsciiMode:
    """petscii-like display: supports set_style, no set_palette_mode."""

    name = "petscii"

    def __init__(self):
        self.style = "default"
        self.calls: list[str] = []

    def set_style(self, api, v):
        self.style = v
        self.calls.append(v)
        return f"style={v}"


class FakeScene:
    def __init__(self, cfg, mode, *, duration_s=20.0, target_fps=None):
        self._cfg = cfg
        self.display_mode = mode
        self.overlays: list = []
        self.duration_s = duration_s
        self.target_fps = target_fps
        self.name = "scene"
        self.redraw_due = False

    def redraw(self):
        self.redraw_due = True

    def teardown(self):
        pass


def _api():
    return cast(C64Backend, FakeAPI())


def _overlay(scene, *, can_save=True, prompt_to_save=True, save_fn=None):
    return MenuOverlay(
        cast(Scene, scene),
        _api(),
        can_save=can_save,
        prompt_to_save=prompt_to_save,
        save_fn=save_fn or (lambda: True),
    )


def _items(scene):
    return build_menu_items(cast(Scene, scene), _api())


class OptionModelTest(unittest.TestCase):
    def test_generative_mhires_offers_palette_not_style(self):
        cfg = SceneCfg(type="generative", display="mhires", source="plasma")
        scene = FakeScene(cfg, BitmapMode())
        header, items = _items(scene)
        labels = [it.label for it in items]
        self.assertIn("PALETTE", labels)
        self.assertNotIn("STYLE", labels)  # mhires has no set_style
        self.assertIn("DURATION", labels)
        self.assertIn("FPS", labels)
        self.assertTrue(any("generative" in h for h in header))

    def test_petscii_offers_style_not_palette(self):
        cfg = SceneCfg(type="webcam", display="petscii")
        scene = FakeScene(cfg, PetsciiMode())
        _header, items = _items(scene)
        labels = [it.label for it in items]
        self.assertIn("STYLE", labels)
        self.assertNotIn("PALETTE", labels)  # petscii has no set_palette_mode

    def test_can_show_menu_gates_on_display(self):
        self.assertTrue(
            can_show_menu(cast(Scene, FakeScene(SceneCfg(type="webcam"), PetsciiMode())))
        )
        self.assertTrue(
            can_show_menu(cast(Scene, FakeScene(SceneCfg(type="webcam"), BitmapMode())))
        )

        class McmMode:
            name = "mcm"

        self.assertFalse(can_show_menu(cast(Scene, FakeScene(SceneCfg(type="webcam"), McmMode()))))

    def test_a_staged_bitmap_cannot_show_the_menu(self):
        mode = BitmapMode()
        mode.use_reu_staged = True
        self.assertFalse(can_show_menu(cast(Scene, FakeScene(SceneCfg(type="video"), mode))))


class LiveApplyTest(unittest.TestCase):
    def test_palette_change_updates_cfg_and_mode(self):
        cfg = SceneCfg(type="generative", display="mhires", source="plasma")
        mode = BitmapMode()
        scene = FakeScene(cfg, mode)
        _h, items = _items(scene)
        pal = next(it for it in items if it.label == "PALETTE")
        self.assertEqual(pal.get(), "percell")
        pal.change(+1)  # percell → cheap (next in choices)
        self.assertEqual(cfg.palette_mode, mode.palette_mode)  # cfg + live in lockstep
        self.assertEqual(mode.calls[-1], mode.palette_mode)
        self.assertNotEqual(mode.palette_mode, "percell")

    def test_enum_cycle_wraps_both_directions(self):
        choices = ("a", "b", "c")
        box = {"v": "a"}
        it = MenuItem(
            "X",
            "enum",
            get=lambda: box["v"],
            set=lambda v: box.__setitem__("v", v),
            choices=choices,
        )
        it.change(-1)  # a → c (wrap)
        self.assertEqual(box["v"], "c")
        it.change(+1)  # c → a (wrap)
        self.assertEqual(box["v"], "a")

    def test_numeric_step_and_none_default(self):
        box = {"v": None}
        it = MenuItem(
            "FPS",
            "int",
            get=lambda: box["v"],
            set=lambda v: box.__setitem__("v", v),
            step=5.0,
            minimum=1.0,
            default_when_none=30.0,
        )
        it.change(+1)  # None → 30 base + 5
        self.assertEqual(box["v"], 35)
        self.assertIsInstance(box["v"], int)

    def test_numeric_clamps_to_minimum(self):
        box = {"v": 3.0}
        it = MenuItem(
            "D",
            "float",
            get=lambda: box["v"],
            set=lambda v: box.__setitem__("v", v),
            step=5.0,
            minimum=1.0,
        )
        it.change(-1)  # 3 - 5 = -2 → clamp to 1
        self.assertEqual(box["v"], 1.0)


class NavTest(unittest.TestCase):
    def _scene(self):
        cfg = SceneCfg(type="generative", display="mhires", source="plasma")
        return FakeScene(cfg, BitmapMode())

    def test_crsr_down_up_moves_selection(self):
        # Direction rides on the decoded code: CRSR-down = next, CRSR-up
        # (kernal's SHIFT+CRSR-down decode) = previous, both wrap.
        ov = _overlay(self._scene())
        n = len(ov.items)
        self.assertGreater(n, 1)
        ov.on_key(KEYBUF.CRSR_DOWN)
        self.assertEqual(ov.sel, 1)
        ov.on_key(KEYBUF.CRSR_UP)  # reverse
        self.assertEqual(ov.sel, 0)
        ov.on_key(KEYBUF.CRSR_UP)  # wrap to last
        self.assertEqual(ov.sel, n - 1)

    def test_the_pause_row_comes_first_and_has_no_value_to_change(self):
        ov = _overlay(self._scene())
        self.assertIn(">PAUSE", " ".join(text for text, _ in ov._panel_lines()))
        for code in (KEYBUF.CRSR_RIGHT, KEYBUF.CRSR_LEFT):
            ov.on_key(code)
        self.assertFalse(ov.dirty)
        self.assertFalse(ov.closed)

    def test_return_on_a_value_does_nothing(self):
        ov = _overlay(self._scene())
        ov.on_key(KEYBUF.CRSR_DOWN)
        ov.on_key(KEYBUF.RETURN)
        self.assertFalse(ov.closed)

    def test_crsr_right_changes_value_and_marks_dirty(self):
        scene = self._scene()
        ov = _overlay(scene)
        ov.sel = next(i for i, it in enumerate(ov.items) if it.label == "PALETTE")
        self.assertFalse(ov.dirty)
        ov.on_key(KEYBUF.CRSR_RIGHT)
        self.assertTrue(ov.dirty)
        self.assertNotEqual(scene.display_mode.palette_mode, "percell")

    def test_crsr_left_reverses_value_change(self):
        # CRSR-left (kernal's SHIFT+CRSR-right decode) steps the value the
        # opposite way from CRSR-right.
        scene = self._scene()
        ov = _overlay(scene)
        ov.sel = next(i for i, it in enumerate(ov.items) if it.label == "PALETTE")
        ov.on_key(KEYBUF.CRSR_RIGHT)
        forward = scene.display_mode.palette_mode
        ov.on_key(KEYBUF.CRSR_LEFT)
        self.assertEqual(scene.display_mode.palette_mode, "percell")
        self.assertNotEqual(forward, "percell")


class CloseAndSaveTest(unittest.TestCase):
    def _scene(self):
        return FakeScene(
            SceneCfg(type="generative", display="mhires", source="plasma"), BitmapMode()
        )

    def test_toggle_clean_closes_immediately(self):
        ov = _overlay(self._scene())
        self.assertTrue(ov.on_toggle())
        self.assertTrue(ov.closed)
        self.assertEqual(ov.state, "browse")

    def test_toggle_dirty_enters_confirm_then_saves_on_return(self):
        calls = []
        ov = _overlay(self._scene(), save_fn=lambda: (calls.append(1), True)[1])
        ov.dirty = True
        closed = ov.on_toggle()
        self.assertFalse(closed)
        self.assertEqual(ov.state, "confirm")
        self.assertFalse(ov.closed)
        ov.on_key(KEYBUF.RETURN)  # YES
        self.assertEqual(calls, [1])
        self.assertTrue(ov.closed)

    def test_confirm_non_return_discards_without_saving(self):
        calls = []
        ov = _overlay(self._scene(), save_fn=lambda: (calls.append(1), True)[1])
        ov.dirty = True
        ov.on_toggle()
        self.assertEqual(ov.state, "confirm")
        ov.on_key(KEYBUF.CRSR_DOWN)  # anything but RETURN = discard
        self.assertEqual(calls, [])
        self.assertTrue(ov.closed)

    def test_prompt_to_save_false_closes_without_confirm(self):
        calls = []
        ov = _overlay(
            self._scene(), prompt_to_save=False, save_fn=lambda: (calls.append(1), True)[1]
        )
        ov.dirty = True
        self.assertTrue(ov.on_toggle())
        self.assertTrue(ov.closed)
        self.assertEqual(ov.state, "browse")
        self.assertEqual(calls, [])

    def test_cannot_save_closes_without_confirm(self):
        calls = []
        ov = _overlay(self._scene(), can_save=False, save_fn=lambda: (calls.append(1), True)[1])
        ov.dirty = True
        self.assertTrue(ov.on_toggle())
        self.assertTrue(ov.closed)
        self.assertEqual(calls, [])


class RenderTest(unittest.TestCase):
    def test_char_scene_writes_screen_and_color(self):
        scene = FakeScene(SceneCfg(type="webcam", display="petscii"), PetsciiMode())
        api = FakeAPI()
        ov = MenuOverlay(
            cast(Scene, scene),
            cast(C64Backend, api),
            can_save=True,
            prompt_to_save=True,
            save_fn=lambda: True,
        )
        ov.process_frame(cast(C64Backend, api), cast(Scene, scene), 0.0)
        # Wrote into screen RAM ($0400+) and color RAM ($D800+) ranges.
        self.assertTrue(any(SCREEN.RAM <= a < SCREEN.RAM + 1000 for a in api.regions))
        self.assertTrue(any(SCREEN.COLOR_RAM <= a < SCREEN.COLOR_RAM + 1000 for a in api.regions))

    def test_bitmap_scene_writes_bitmap(self):
        scene = FakeScene(
            SceneCfg(type="generative", display="mhires", source="plasma"), BitmapMode()
        )
        api = FakeAPI()
        ov = MenuOverlay(
            cast(Scene, scene),
            cast(C64Backend, api),
            can_save=True,
            prompt_to_save=True,
            save_fn=lambda: True,
        )
        ov.process_frame(cast(C64Backend, api), cast(Scene, scene), 0.0)
        self.assertTrue(any(SCREEN.BITMAP <= a < SCREEN.BITMAP + 8000 for a in api.regions))

    def _painted(self, mode: MultiHiresDisplayMode) -> set[int]:
        scene = FakeScene(SceneCfg(type="generative", display="mhires", source="plasma"), mode)
        api = FakeAPI()
        ov = MenuOverlay(
            cast(Scene, scene),
            cast(C64Backend, api),
            can_save=True,
            prompt_to_save=True,
            save_fn=lambda: True,
        )
        ov.process_frame(cast(C64Backend, api), cast(Scene, scene), 0.0)
        # The 1 KB pages the panel wrote, which tell the banks and screens apart.
        return {addr & 0xFC00 for addr in api.regions}

    def test_page_flipped_scene_gets_the_panel_in_the_bank_it_shows(self):
        mode = MultiHiresDisplayMode(double_buffer=True)
        for bank, screen, bitmap in ((0, 0x0400, 0x2000), (1, 0x8400, 0xA000)):
            with self.subTest(bank=bank):
                mode._displayed_bank = bank
                painted = self._painted(mode)
                self.assertIn(screen, painted)
                self.assertIn(bitmap, painted)
                self.assertEqual({page & 0x8000 for page in painted}, {screen & 0x8000})

    def test_panel_repaints_every_frame_over_dynamic_scene(self):
        # Regression: a scene that re-renders the panel's addresses every frame
        # (e.g. generative plasma) would clobber the panel, and the panel's own
        # per-region cache would then treat its unchanged content as a no-op
        # and skip the repaint — leaving the menu invisible after frame 1. The
        # overlay must invalidate its regions so write_region re-pushes each
        # frame. This fake models BufferedWriteBackend's per-region skip.
        class SkipCacheAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self._region_cache: dict[int, bytes] = {}
                self.region_pushes: dict[int, int] = {}

            def write_region(self, addr, data, region_id=None):
                key = region_id if region_id is not None else addr
                b = bytes(data)
                if self._region_cache.get(key) == b:
                    return 0  # unchanged → skip, like the real cache
                self._region_cache[key] = b
                self.region_pushes[key] = self.region_pushes.get(key, 0) + 1
                return len(b)

            def invalidate_region(self, region_id):
                super().invalidate_region(region_id)
                self._region_cache.pop(region_id, None)

        api = SkipCacheAPI()
        scene = FakeScene(
            SceneCfg(type="generative", display="mhires", source="plasma"), BitmapMode()
        )
        ov = MenuOverlay(
            cast(Scene, scene),
            cast(C64Backend, api),
            can_save=False,
            prompt_to_save=False,
            save_fn=lambda: True,
        )
        ov.process_frame(cast(C64Backend, api), cast(Scene, scene), 0.0)
        self.assertTrue(api.region_pushes, "panel pushed something on frame 1")
        regions_frame1 = set(api.region_pushes)
        # Frame 2 with identical panel content: every region must push AGAIN.
        ov.process_frame(cast(C64Backend, api), cast(Scene, scene), 0.1)
        for region in regions_frame1:
            self.assertGreaterEqual(
                api.region_pushes[region], 2, f"region {region} not repainted on frame 2"
            )


class PanelLifetimeTest(unittest.TestCase):
    """The playlist's half of the menu: which scene the panel belongs to and
    what of it is left on the screen."""

    def _open_over(self, scene, api) -> Playlist:
        self.enterContext(quiet_logging())
        pl = Playlist(
            [cast(Scene, scene)],
            cast(C64Backend, api),
            target_fps=30.0,
            menu_cfg=SimpleNamespace(enabled=True, prompt_to_save=True),
            config=Config(),
            config_path="show.toml",
        )
        pl.current = cast(Scene, scene)
        pl.menu_event.set()
        pl.menu.service()
        self.assertTrue(pl.menu_active.is_set())
        return pl

    def test_a_scene_torn_down_under_the_menu_keeps_no_panel(self):
        scene = FakeScene(SceneCfg(type="slideshow", display="mhires"), BitmapMode())
        pl = self._open_over(scene, FakeAPI())
        pl.safe_teardown(cast(Scene, scene))
        self.assertEqual(scene.overlays, [])
        self.assertFalse(pl.menu_active.is_set())
        self.assertIsNone(pl.menu.overlay)

    def test_the_save_prompt_wipes_the_longer_panel_over_a_still_picture(self):
        class Ram(BufferedWriteBackend):
            """The real region cache over 64 KB of C64 memory."""

            def __init__(self):
                super().__init__()
                self.ram = bytearray(0x10000)

            def _emit(self, addr, payload):
                self.ram[addr : addr + len(payload)] = payload

            def flush(self):
                pass

            def close(self):
                pass

            def format_write_latency(self):
                return None

        api = Ram()
        mode = MultiHiresDisplayMode()
        scene = FakeScene(SceneCfg(type="slideshow", display="mhires"), mode)
        still = mode.compose(np.zeros((200, 320, 3), dtype=np.uint8))

        def frame():
            mode.push(cast(C64Backend, api), still)
            for ov in scene.overlays:
                ov.process_frame(api, scene, 0.0)

        pl = self._open_over(scene, api)
        frame()
        rows_browsing = len(pl.menu.overlay._panel_lines())  # type: ignore[union-attr]
        pl.nav_queue.extend((KEYBUF.CRSR_DOWN, KEYBUF.CRSR_RIGHT))
        pl.menu.service()
        frame()
        pl.menu_event.set()
        pl.menu.service()
        frame()
        rows_confirming = len(pl.menu.overlay._panel_lines())  # type: ignore[union-attr]
        self.assertLess(rows_confirming, rows_browsing)
        below = SCREEN.RAM + (2 + rows_confirming) * SCREEN.W_CHARS
        end = SCREEN.RAM + (2 + rows_browsing) * SCREEN.W_CHARS
        screen = still["screen"].tobytes()
        self.assertEqual(bytes(api.ram[below:end]), screen[below - SCREEN.RAM : end - SCREEN.RAM])

    def _mhires_menu(self) -> tuple[FakeScene, FakeAPI, Playlist]:
        scene = FakeScene(SceneCfg(type="slideshow", display="mhires"), BitmapMode())
        api = FakeAPI()
        return scene, api, self._open_over(scene, api)

    def _draw_and_service(self, scene: FakeScene, pl: Playlist) -> None:
        pl.menu.repaint = False
        scene.redraw_due = False
        pl.menu.service()

    def test_moving_the_selection_draws_the_panel_and_leaves_the_picture(self):
        scene, api, pl = self._mhires_menu()
        for key in (KEYBUF.CRSR_DOWN, KEYBUF.CRSR_UP):
            with self.subTest(key=key):
                self._draw_and_service(scene, pl)
                api.regions.clear()
                pl.nav_queue.append(key)
                pl.menu.service()
                self.assertFalse(pl.menu.repaint or scene.redraw_due)
                pl.menu.draw_panel()
                self.assertTrue(api.regions)
                api.regions.clear()
                pl.menu.draw_panel()
                self.assertFalse(api.regions)

    def test_the_run_loop_shows_a_moved_selection_without_a_frame(self):
        scene, api, pl = self._mhires_menu()
        self._draw_and_service(scene, pl)
        api.regions.clear()
        pl.nav_queue.append(KEYBUF.CRSR_DOWN)
        drawn: list[int] = []

        def stop_after_one_tick(_scene, next_deadline):
            drawn.append(len(api.regions))
            pl.stop_event.set()
            return next_deadline

        with (
            mock.patch.object(pl, "_advance"),
            mock.patch.object(pl, "_idle_pace", stop_after_one_tick),
            mock.patch.object(pl, "run_one_frame", side_effect=stop_after_one_tick) as frame,
        ):
            pl.run()
        frame.assert_not_called()
        self.assertGreater(drawn[0], 0)

    def test_a_changed_value_draws_the_picture_again(self):
        scene, _, pl = self._mhires_menu()
        self._draw_and_service(scene, pl)
        pl.nav_queue.extend((KEYBUF.CRSR_DOWN, KEYBUF.CRSR_RIGHT))
        pl.menu.service()
        self.assertTrue(pl.menu.repaint and scene.redraw_due)

    def test_the_panel_waits_for_a_link_that_is_down(self):
        scene, api, pl = self._mhires_menu()
        self._draw_and_service(scene, pl)
        pl.nav_queue.append(KEYBUF.CRSR_DOWN)
        pl.menu.service()
        with mock.patch.object(api, "write_region", side_effect=LinkError("down")):
            pl.menu.draw_panel()
        api.regions.clear()
        pl.menu.draw_panel()
        self.assertTrue(api.regions)

    def test_return_on_the_first_row_closes_the_menu_and_pauses(self):
        scene, _, pl = self._mhires_menu()
        scene.redraw_due = False
        pl.nav_queue.append(KEYBUF.RETURN)
        pl.menu.service()
        self.assertFalse(pl.menu_active.is_set())
        self.assertEqual(scene.overlays, [])
        self.assertTrue(scene.redraw_due)
        self.assertFalse(pl.pause_event.is_set(), "the panel stays in the held picture")
        self._draw_and_service(scene, pl)
        self.assertTrue(pl.pause_event.is_set())

    def test_a_menu_opened_again_before_the_pause_calls_it_off(self):
        scene, _, pl = self._mhires_menu()
        pl.nav_queue.append(KEYBUF.RETURN)
        pl.menu.service()
        pl.menu_event.set()
        pl.menu.service()
        self._draw_and_service(scene, pl)
        self.assertTrue(pl.menu_active.is_set())
        self.assertFalse(pl.pause_event.is_set())

    def test_a_web_console_pause_before_the_menus_own_is_the_only_one(self):
        scene, _, pl = self._mhires_menu()
        pl.nav_queue.append(KEYBUF.RETURN)
        pl.menu.service()
        pl.pause_event.set()
        pl.resume_event.set()
        with (
            quiet_logging(),
            mock.patch.object(scene, "freeze", return_value=True, create=True),
            mock.patch.object(scene, "unfreeze", create=True),
        ):
            pl._handle_pause()
        self.assertFalse(pl.pause_event.is_set())
        self._draw_and_service(scene, pl)
        self.assertFalse(pl.pause_event.is_set())

    def test_a_change_is_offered_for_saving_before_the_pause(self):
        for answer in ("yes", "no"):
            with self.subTest(answer=answer):
                scene, _, pl = self._mhires_menu()
                with mock.patch.object(pl.menu, "save_config", return_value=True) as save:
                    pl.menu.overlay.save_fn = save  # type: ignore[union-attr]
                    pl.nav_queue.extend(
                        (KEYBUF.CRSR_DOWN, KEYBUF.CRSR_RIGHT, KEYBUF.CRSR_UP, KEYBUF.RETURN)
                    )
                    pl.menu.service()
                    self.assertTrue(pl.menu_active.is_set())
                    self.assertFalse(pl.pause_event.is_set())
                    if answer == "yes":
                        pl.nav_queue.append(KEYBUF.RETURN)
                    else:
                        pl.menu_event.set()
                    pl.menu.service()
                self._draw_and_service(scene, pl)
                self.assertTrue(pl.pause_event.is_set())
                self.assertFalse(pl.menu_active.is_set())
                self.assertEqual(save.called, answer == "yes")

    def test_a_scene_that_ends_under_the_save_prompt_is_not_paused(self):
        scene, _, pl = self._mhires_menu()
        pl.nav_queue.extend((KEYBUF.CRSR_DOWN, KEYBUF.CRSR_RIGHT, KEYBUF.CRSR_UP, KEYBUF.RETURN))
        pl.menu.service()
        pl.safe_teardown(cast(Scene, scene))
        pl.menu.service()
        self.assertFalse(pl.pause_event.is_set())

    def test_keys_behind_the_one_that_closed_it_change_nothing(self):
        for close in ("RETURN", "SPACE"):
            with self.subTest(close=close):
                _, _, pl = self._mhires_menu()
                knobs = pl.menu.overlay.items[1:]  # type: ignore[union-attr]
                values = [knob.get() for knob in knobs]
                if close == "RETURN":
                    pl.nav_queue.append(KEYBUF.RETURN)
                else:
                    pl.menu_event.set()
                pl.nav_queue.extend((KEYBUF.CRSR_DOWN, KEYBUF.CRSR_RIGHT))
                pl.menu.service()
                self.assertFalse(pl.menu_active.is_set())
                self.assertEqual([knob.get() for knob in knobs], values)

    def test_space_meant_for_the_menu_pauses_a_scene_that_cannot_show_it(self):
        scene, _, pl = self._mhires_menu()
        pl.menu.close()
        scene.display_mode.use_reu_staged = True
        pl.menu_event.set()
        pl.menu.service()
        self.assertTrue(pl.pause_event.is_set())
        self.assertFalse(pl.menu_active.is_set())


if __name__ == "__main__":
    unittest.main()
