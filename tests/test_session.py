"""Tests for the session lifecycle: validate -> build -> serve -> run -> tear down.

Everything here runs against mocked stacks. What the unittest suite cannot
reach — real DMA socket reuse after `close()`, a camera reopened straight
after `release()`, cv2 windows opened and closed across sessions in one
process on macOS — is hardware territory and goes through the
`hw-visual-verify` skill instead.

SystemStack and Session carry typed fields (Ultimate64API, Playlist, ...) —
we stuff MagicMocks into them, so silence pyright's attribute-access
complaints file-wide rather than spraying ignores on every assertion."""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import requests
from _fakes import fake_system_stack, tmp_cwd

from c64cast.app import config as cfgmod
from c64cast.app import profiler as profiler_mod
from c64cast.app import scene_factory, session
from c64cast.app.playlist import Playlist
from c64cast.audio.audio import AudioStreamer
from c64cast.hw import hw_provision
from c64cast.hw.backend import TEENSYROM_PROFILE, ULTIMATE_PROFILE
from c64cast.scenes.scenes import WebcamScene
from c64cast.video.modes import MultiHiresDisplayMode
from c64cast.video.modes_irq import REU_VIDEO_BITMAP_BASE, REU_VIDEO_TOP, reu_stages_bitmap


def _loaded(names: list[str], *, is_ensemble: bool = False) -> cfgmod.LoadResult:
    # Audio off by default: validate_configs rejects an audio-enabled config when
    # sounddevice is missing, which would tie every assertion to the 'mic' extra.
    cfgs = [cfgmod.Config() for _ in names]
    for cfg in cfgs:
        cfg.audio.enabled = False
    return cfgmod.LoadResult(
        cfgs=cfgs,
        names=list(names),
        paths=[None] * len(names),
        is_ensemble=is_ensemble,
        master_control=cfgs[0].control,
        master_midi_control=cfgs[0].midi_control,
    )


def _args(**overrides) -> argparse.Namespace:
    ns = argparse.Namespace(overwrite=False)
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


def _session(*names: str, **overrides) -> session.Session:
    loaded = _loaded(list(names))
    return session.Session(
        args=_args(),
        loaded=loaded,
        cfgs=loaded.cfgs,
        stacks=[fake_system_stack(n) for n in names],
        ensemble=None,
        stop_event=threading.Event(),
        profiler=mock.MagicMock(name="profiler"),
        **overrides,
    )


class ReExportTest(unittest.TestCase):
    """The extraction is only inert if the names callers have always imported
    from `c64cast.app.cli` still resolve there — diag scripts under scripts/
    and the existing test suite both reach for them by that path."""

    def test_cli_still_exports_the_moved_names(self):
        from c64cast.app import cli

        for name in (
            "StackBuildError",
            "build_stack",
            "teardown_stack",
            "_pump_previews_until_done",
            "_coerce_reu_for_backend",
            "_maybe_save_live_tune",
            "_open_backend",
        ):
            self.assertIs(
                getattr(cli, name),
                getattr(session, name),
                f"cli.{name} is not session.{name}",
            )


class SessionConfigErrorTest(unittest.TestCase):
    def test_str_falls_back_to_the_exit_code_when_no_detail_is_given(self):
        e = session.SessionConfigError(5)
        self.assertEqual(e.detail, "")
        self.assertIn("exit code 5", str(e))

    def test_str_is_the_detail_when_one_is_given(self):
        e = session.SessionConfigError(3, "scene outro: no such file")
        self.assertEqual(str(e), "scene outro: no such file")


class ValidateConfigsTest(unittest.TestCase):
    """validate_configs must reach a verdict without touching hardware — that
    is what lets a caller reject a config while a session is running."""

    def test_audio_without_sounddevice_is_exit_3(self):
        loaded = _loaded(["a"])
        loaded.cfgs[0].audio.enabled = True
        with mock.patch.object(session, "AUDIO_AVAILABLE", False):
            with self.assertLogs("c64cast", level="ERROR") as logged:
                with self.assertRaises(session.SessionConfigError) as cm:
                    session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 3)
        self.assertIn("sounddevice is not installed", logged.output[0])
        self.assertIn("sounddevice is not installed", cm.exception.detail)

    def test_a_config_error_from_any_validator_is_exit_5(self):
        loaded = _loaded(["a"])

        def bad_dither(cfg: cfgmod.Config) -> None:
            raise cfgmod.ConfigError("bad dither")

        with mock.patch.object(session.scene_factory, "PER_SYSTEM_VALIDATORS", (bad_dither,)):
            with self.assertLogs("c64cast", level="ERROR") as logged:
                with self.assertRaises(session.SessionConfigError) as cm:
                    session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 5)
        self.assertIn("bad dither", logged.output[0])
        self.assertEqual(cm.exception.detail, "bad dither")

    def test_an_open_control_plane_on_a_network_host_is_exit_5(self):
        # The gate has to be here, not at bind time: start_services runs after the
        # hardware is up, so a warning there arrives with a show already on screen.
        loaded = _loaded(["a"])
        loaded.master_control.enabled = True
        loaded.master_control.host = "0.0.0.0"
        with self.assertLogs("c64cast", level="ERROR") as logged:
            with self.assertRaises(session.SessionConfigError) as cm:
                session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 5)
        self.assertIn("allow_unauthenticated", logged.output[0])

    def _pumped_blank_big_text(self, *, is_ensemble: bool) -> cfgmod.LoadResult:
        loaded = _loaded(["a"], is_ensemble=is_ensemble)
        cfg = loaded.cfgs[0]
        cfg.audio.enabled = True
        cfg.audio.use_reu_pump = True
        cfg.scenes = [
            cfgmod.SceneCfg(
                type="blank", overlays=[{"type": "big_text", "messages": [{"text": "HI"}]}]
            )
        ]
        return loaded

    def test_an_ensemble_blank_big_text_scene_passes_with_the_pump_on(self):
        # Ensemble live scenes run silent, so they never start the pump (#559).
        loaded = self._pumped_blank_big_text(is_ensemble=True)
        with mock.patch.object(session, "AUDIO_AVAILABLE", True):
            session.validate_configs(loaded, loaded.cfgs)  # no raise

    def test_a_single_system_blank_big_text_scene_is_exit_3_with_the_pump_on(self):
        loaded = self._pumped_blank_big_text(is_ensemble=False)
        with mock.patch.object(session, "AUDIO_AVAILABLE", True):
            with self.assertLogs("c64cast", level="ERROR") as logged:
                with self.assertRaises(session.SessionConfigError) as cm:
                    session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 3)
        self.assertIn("use_reu_pump", logged.output[0])

    def test_clean_configs_pass(self):
        loaded = _loaded(["a", "b"])
        session.validate_configs(loaded, loaded.cfgs)  # no raise

    def test_a_bad_scene_is_exit_3_before_any_hardware_is_opened(self):
        # Exit 3 is what build_stack returns for the same error once
        # scenes_from_config reaches it, so checking earlier keeps the CLI's answer
        # the same.
        loaded = _loaded(["a"])
        loaded.cfgs[0].scenes = [cfgmod.SceneCfg(type="video", duration_s=5.0)]
        # From an empty cwd: a video scene with no `file` resolves against
        # assets/videos/, so "unresolvable" is only true where that is empty.
        with tmp_cwd(), self.assertLogs("c64cast", level="ERROR"):
            with self.assertRaises(session.SessionConfigError) as cm:
                session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 3)

    def test_the_diagnostic_names_the_scene_that_failed(self):
        loaded = _loaded(["a"])
        loaded.cfgs[0].scenes = [
            cfgmod.SceneCfg(type="blank"),
            cfgmod.SceneCfg(type="video", name="outro", duration_s=5.0),
        ]
        with tmp_cwd(), self.assertLogs("c64cast", level="ERROR") as logged:
            with self.assertRaises(session.SessionConfigError) as cm:
                session.validate_configs(loaded, loaded.cfgs)
        self.assertIn("outro", logged.output[0])
        self.assertIn("outro", cm.exception.detail)

    def test_a_follower_only_scene_is_validated_too(self):
        # It is built lazily at broadcast time, so a bad one would otherwise
        # surface mid-show rather than before the run.
        loaded = _loaded(["a"])
        loaded.cfgs[0].scenes = [cfgmod.SceneCfg(type="video", follower_only=True, duration_s=5.0)]
        with tmp_cwd(), self.assertLogs("c64cast", level="ERROR"):
            with self.assertRaises(session.SessionConfigError):
                session.validate_configs(loaded, loaded.cfgs)

    def test_a_bad_scene_force_palette_override_is_exit_5_not_an_unhandled_error(self):
        # force_palette_colors is range-checked by scene_color(), which raises a
        # plain ValueError; it must surface as SessionConfigError (cli.py's handler
        # around validate_configs catches only ConfigError), not escape unhandled.
        loaded = _loaded(["a"])
        loaded.cfgs[0].scenes = [cfgmod.SceneCfg(type="video", color={"force_palette_colors": 999})]
        with self.assertLogs("c64cast", level="ERROR") as logged:
            with self.assertRaises(session.SessionConfigError) as cm:
                session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 5)
        self.assertIn("force_palette_colors", logged.output[0])

    def test_transport_coercion_runs_before_any_stack_is_built(self):
        # [audio].use_reu_pump has no seek/splice support, so a transport.* MIDI
        # mapping must force it off here — build_stack bakes the flag into the
        # AudioStreamer constructor.
        loaded = _loaded(["a"])
        loaded.cfgs[0].audio.use_reu_pump = True
        loaded.master_midi_control.enabled = True
        loaded.master_midi_control.cc_map = [{"cc": 1, "action": "transport.seek"}]
        session.validate_configs(loaded, loaded.cfgs)
        self.assertFalse(loaded.cfgs[0].audio.use_reu_pump)


class PerSystemValidatorsTest(unittest.TestCase):
    """`validate_configs` used to name its nine validators one by one, and had
    already fallen a validator behind: `validate_wled_cfg` reached `--doctor`
    and no actual run, so a bad [wled] section failed mid-show instead of
    before the hardware was opened."""

    def test_the_tuple_covers_every_whole_config_validator_in_scene_factory(self):
        import inspect

        from c64cast.app import scene_factory

        defined = set()
        for name, fn in vars(scene_factory).items():
            if not name.startswith("validate_") or not inspect.isfunction(fn):
                continue
            params = list(inspect.signature(fn).parameters.values())
            if len(params) == 1 and params[0].annotation == "Config":
                defined.add(fn)
        self.assertEqual(defined, set(scene_factory.PER_SYSTEM_VALIDATORS))

    def test_a_bad_wled_endpoint_is_rejected_before_any_hardware_is_opened(self):
        loaded = _loaded(["a"])
        loaded.cfgs[0].wled.listen = ":70000"
        with self.assertLogs("c64cast", level="ERROR"):
            with self.assertRaises(session.SessionConfigError) as cm:
                session.validate_configs(loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 5)


@contextlib.contextmanager
def _stub_build(effects):
    """build_session with each system's two build halves stubbed: opening
    returns a placeholder, and provisioning hands back ``effects`` in turn
    (a stack, or an exception to raise). Yields the provisioning mock."""
    with (
        mock.patch.object(session, "_open_stack", side_effect=lambda *_a: mock.MagicMock()),
        mock.patch.object(session, "_provision_stack", side_effect=effects) as provision,
    ):
        yield provision


class BuildSessionTest(unittest.TestCase):
    def setUp(self):
        # build_session installs the profiler process-wide via set_profiler and never
        # puts back what was there; the global outlives the test either way.
        self.addCleanup(profiler_mod.set_profiler, profiler_mod.get_profiler())

    def test_builds_one_stack_per_system(self):
        loaded = _loaded(["a", "b"])
        stacks = [fake_system_stack("a"), fake_system_stack("b")]
        with _stub_build(stacks) as bs:
            sess = session.build_session(_args(), loaded, loaded.cfgs)
        self.assertEqual(sess.stacks, stacks)
        self.assertEqual(bs.call_count, 2)
        # Every playlist shares one stop_event, so one stop reaches them all.
        for call in bs.call_args_list:
            self.assertIs(call.kwargs["stop_event"], sess.stop_event)

    def test_each_session_resolves_its_own_host_palette(self):
        from c64cast.video import palette as pal

        before = pal.C64_PALETTE_BGR.copy(), pal.active_host_palette_name()
        self.addCleanup(lambda: pal.set_host_palette(before[0], name=before[1]))
        self.addCleanup(hw_provision.forget_resolved_palette)

        def open_resolving_palette(_ladder, _interrupts, cfg, _name):
            hw_provision.resolve_palette(cfg, None)
            return mock.MagicMock()

        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            for host_palette in ("u64", "pepto"):
                loaded = _loaded(["a"])
                loaded.cfgs[0].hardware.host_palette = host_palette
                with (
                    mock.patch.object(session, "_open_stack", side_effect=open_resolving_palette),
                    mock.patch.object(
                        session, "_provision_stack", return_value=fake_system_stack("a")
                    ),
                ):
                    session.build_session(_args(), loaded, loaded.cfgs)
        self.assertEqual(pal.active_host_palette_name(), "pepto")
        self.assertEqual([r for r in logs.records if r.levelname == "WARNING"], [])

    def test_a_failed_build_tears_down_what_came_up_in_reverse(self):
        # A partial failure must not leave hardware held: the machine is
        # unreachable until whatever opened it closes it again.
        loaded = _loaded(["a", "b", "c"])
        built = [fake_system_stack("a"), fake_system_stack("b")]
        torn: list[str] = []
        with (
            _stub_build([*built, session.StackBuildError(4)]),
            mock.patch.object(
                session, "teardown_stack", side_effect=lambda st, _interrupts: torn.append(st.name)
            ),
        ):
            with self.assertRaises(session.StackBuildError) as cm:
                session.build_session(_args(), loaded, loaded.cfgs)
        self.assertEqual(cm.exception.exit_code, 4)
        self.assertEqual(torn, ["b", "a"])

    def test_any_exception_from_a_later_build_tears_down_what_came_up(self):
        # A provisioning step raising an OSError or RuntimeError, or a Ctrl+C
        # mid-build, leaves system a's socket and provisioning just as held.
        for exc in (OSError("socket"), RuntimeError("streamer"), KeyboardInterrupt()):
            loaded = _loaded(["a", "b", "c"], is_ensemble=True)
            built = [fake_system_stack("a"), fake_system_stack("b")]
            with (
                self.subTest(exc=type(exc).__name__),
                _stub_build([*built, exc]),
                mock.patch.object(session, "teardown_stack") as teardown,
            ):
                with self.assertRaises(type(exc)) as cm:
                    session.build_session(_args(), loaded, loaded.cfgs)
                self.assertIs(cm.exception, exc)
                torn = [c.args[0].name for c in teardown.call_args_list]
                self.assertEqual(torn, ["b", "a"])

    def test_a_teardown_that_raises_still_tears_down_the_stacks_under_it(self):
        # A second Ctrl+C while system b's teardown runs must not strand a.
        loaded = _loaded(["a", "b", "c"], is_ensemble=True)
        built = [fake_system_stack("a"), fake_system_stack("b")]
        torn: list[str] = []

        def teardown(st, _interrupts):
            torn.append(st.name)
            if st.name == "b":
                raise KeyboardInterrupt

        with (
            _stub_build([*built, session.StackBuildError(4)]),
            mock.patch.object(session, "teardown_stack", side_effect=teardown),
        ):
            with self.assertRaises(KeyboardInterrupt):
                session.build_session(_args(), loaded, loaded.cfgs)
        self.assertEqual(torn, ["b", "a"])

    def test_a_failure_wiring_the_ensemble_tears_down_every_stack(self):
        loaded = _loaded(["a", "b"], is_ensemble=True)
        built = [fake_system_stack("a"), fake_system_stack("b")]
        built[1].playlist.bind_ensemble.side_effect = KeyboardInterrupt
        with (
            _stub_build(built),
            mock.patch.object(session, "teardown_stack") as teardown,
        ):
            with self.assertRaises(KeyboardInterrupt):
                session.build_session(_args(), loaded, loaded.cfgs)
        torn = [c.args[0].name for c in teardown.call_args_list]
        self.assertEqual(torn, ["b", "a"])

    def test_a_successful_build_tears_nothing_down(self):
        loaded = _loaded(["a", "b"], is_ensemble=True)
        built = [fake_system_stack("a"), fake_system_stack("b")]
        with (
            _stub_build(built),
            mock.patch.object(session, "teardown_stack") as teardown,
        ):
            session.build_session(_args(), loaded, loaded.cfgs)
        teardown.assert_not_called()

    def _unwind_with_interrupts(self, b_steps: dict[str, BaseException]):
        """build_session with a and b built and c failing; each of b's named
        steps (``audio`` / ``reset``) raises its interrupt. Returns a, b and
        what propagated."""
        loaded = _loaded(["a", "b", "c"])
        a, b = fake_system_stack("a"), fake_system_stack("b")
        for st in (a, b):
            st.audio = mock.MagicMock(name=f"audio-{st.name}")
        if "audio" in b_steps:
            b.audio.close.side_effect = b_steps["audio"]
        if "reset" in b_steps:
            b.api.reset.side_effect = b_steps["reset"]
        with (
            _stub_build([a, b, session.StackBuildError(4)]),
            self.assertLogs("c64cast", "WARNING"),
            self.assertRaises(BaseException) as raised,
        ):
            session.build_session(_args(), loaded, loaded.cfgs)
        return a, b, raised.exception

    def test_a_ctrl_c_during_the_unwind_still_releases_every_stack(self):
        # "Hurry": b finishes its steps, a is still released, and the
        # interrupt propagates once they are done.
        hurry = KeyboardInterrupt("hurry")
        a, b, raised = self._unwind_with_interrupts({"audio": hurry})
        self.assertIs(raised, hurry)
        b.api.reset.assert_called_once()
        b.api.close.assert_called_once()
        a.audio.close.assert_called_once()
        a.api.reset.assert_called_once()
        a.api.close.assert_called_once()

    def test_a_second_ctrl_c_during_the_unwind_stops_every_stack_at_once(self):
        hard_stop = KeyboardInterrupt("hard stop")
        a, b, raised = self._unwind_with_interrupts(
            {"audio": KeyboardInterrupt("hurry"), "reset": hard_stop}
        )
        self.assertIs(raised, hard_stop)
        b.api.close.assert_not_called()
        a.audio.close.assert_not_called()
        a.api.reset.assert_not_called()
        a.api.close.assert_not_called()

    def test_ensemble_mode_binds_every_playlist(self):
        loaded = _loaded(["a", "b"], is_ensemble=True)
        stacks = [fake_system_stack("a"), fake_system_stack("b")]
        with _stub_build(stacks):
            sess = session.build_session(_args(), loaded, loaded.cfgs)
        self.assertIsNotNone(sess.ensemble)
        self.assertIs(sess.ensemble.stop_event, sess.stop_event)
        for st in stacks:
            st.playlist.bind_ensemble.assert_called_once()

    def test_follower_scene_factories_capture_their_own_stack(self):
        # The classic late-binding trap: build the factories in a loop and
        # every one of them ends up pointing at the last stack.
        loaded = _loaded(["a", "b"], is_ensemble=True)
        stacks = [fake_system_stack("a"), fake_system_stack("b")]
        with _stub_build(stacks):
            session.build_session(_args(), loaded, loaded.cfgs)
        factories = [
            st.playlist.bind_ensemble.call_args.kwargs["build_follower_scene"] for st in stacks
        ]
        with mock.patch.object(session.scene_factory, "build_scene") as bs:
            for f in factories:
                f(mock.MagicMock(name="scene_cfg"))
        self.assertEqual([c.args[2] for c in bs.call_args_list], [stacks[0].api, stacks[1].api])


class OpenBackendPasswordTest(unittest.TestCase):
    """A network-password problem stops the stack with exit 4, the code a
    rejected DMA password already gets, and logs the reason."""

    def test_a_rest_password_refusal_is_exit_4(self):
        from c64cast.hw.api import RestAuthError

        backend = mock.MagicMock(name="backend")
        backend.probe.side_effect = RestAuthError("REST API refused c64cast")
        with (
            mock.patch.object(session, "make_backend", return_value=backend),
            self.assertLogs("c64cast", "ERROR") as logs,
            self.assertRaises(session.StackBuildError) as caught,
        ):
            session._open_backend(cfgmod.Config(), "system")
        self.assertEqual(caught.exception.exit_code, 4)
        self.assertIn("(system): REST API refused c64cast", "\n".join(logs.output))
        backend.close.assert_called_once()

    def test_an_unsendable_password_or_unbuildable_backend_is_exit_4(self):
        from c64cast.hw.api import InvalidPasswordError
        from c64cast.hw.backend import BackendSetupError

        for exc in (InvalidPasswordError("bad header"), BackendSetupError("no serial port")):
            with (
                self.subTest(exc=type(exc).__name__),
                mock.patch.object(session, "make_backend", side_effect=exc),
                self.assertLogs("c64cast", "ERROR") as logs,
                self.assertRaises(session.StackBuildError) as caught,
            ):
                session._open_backend(cfgmod.Config(), "system")
            self.assertEqual(caught.exception.exit_code, 4)
            self.assertIn(str(exc), "\n".join(logs.output))

    def test_an_unanswered_dma_handshake_lists_another_client_first(self):
        from c64cast.hw.socket_dma import SocketDMAError

        with (
            mock.patch.object(
                session, "make_backend", side_effect=SocketDMAError("no reply to IDENTIFY")
            ),
            self.assertLogs("c64cast", "ERROR") as logs,
            self.assertRaises(session.StackBuildError) as caught,
        ):
            session._open_backend(cfgmod.Config(), "system")
        self.assertEqual(caught.exception.exit_code, 4)
        steps = [line for line in logs.output if line.split(":", 2)[-1].startswith("  1. ")]
        self.assertEqual(len(steps), 1)
        self.assertIn("No other program is connected", steps[0])

    def test_an_unrelated_value_error_is_not_reported_as_a_connect_failure(self):
        with (
            mock.patch.object(session, "make_backend", side_effect=ValueError("a defect")),
            self.assertNoLogs("c64cast", "ERROR"),
            self.assertRaisesRegex(ValueError, "a defect"),
        ):
            session._open_backend(cfgmod.Config(), "system")


class BuildStackCameraTest(unittest.TestCase):
    """build_stack opens the camera only when something needs it — and a
    [[performance.clips]] table counts: `type` defaults to "webcam" there, so
    a clip grid can hold webcam clips with no webcam [[scenes]] entry at all.
    With `source` left None the clip build factory raises at launch and
    PerformanceSession's background build swallows it into `armed.error`, so
    the pad dies silently for the whole show."""

    def _camera_opens_for(self, cfg: cfgmod.Config) -> mock.MagicMock:
        # _open_backend is the first thing after the camera decision, so
        # failing it there keeps this hardware-free.
        with (
            mock.patch.object(session, "WebcamSource") as source_cls,
            mock.patch.object(session, "_open_backend", side_effect=session.StackBuildError(4)),
        ):
            with self.assertRaises(session.StackBuildError):
                session.build_stack(
                    cfg,
                    "a",
                    stop_event=threading.Event(),
                    profiler=mock.MagicMock(name="profiler"),
                )
        return source_cls

    def test_a_clip_that_names_no_type_is_a_webcam_clip(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        cfg.performance.clips = [{"pad": 1}]
        self._camera_opens_for(cfg).assert_called_once()

    def test_a_clip_of_another_type_leaves_the_camera_shut(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        cfg.performance.clips = [{"pad": 1, "type": "blank"}]
        self._camera_opens_for(cfg).assert_not_called()


class EmptyScenesOpenTheCameraTest(unittest.TestCase):
    """With no playable [[scenes]] the playlist falls back to a live-camera
    scene, so a run with no config file has to open the camera for it."""

    def _open(self, cfg: cfgmod.Config) -> session._OpenedStack:
        with (
            contextlib.ExitStack() as unwind,
            mock.patch.object(session, "_open_backend", return_value=mock.MagicMock(name="api")),
        ):
            return session._open_stack(unwind, session.ReleaseInterrupts(), cfg, "a")

    def _no_playable_scenes(self) -> cfgmod.Config:
        cfg = cfgmod.Config()
        cfg.audio.enabled = False
        cfg.scenes = []
        return cfg

    def test_the_fallback_scene_runs_on_the_camera_the_stack_opened(self):
        cfg = self._no_playable_scenes()
        with mock.patch.object(session, "WebcamSource") as source_cls:
            opened = self._open(cfg)
        source_cls.assert_called_once_with(cfg.video.device)
        [scene] = scene_factory.scenes_from_config(cfg, opened.api, None, opened.source)
        self.assertIsInstance(scene, WebcamScene)
        self.assertIs(scene.source, source_cls.return_value)

    def test_follower_only_scenes_still_leave_the_fallback_to_run(self):
        cfg = self._no_playable_scenes()
        cfg.scenes = [cfgmod.SceneCfg(type="blank", name="f", follower_only=True)]
        with mock.patch.object(session, "WebcamSource") as source_cls:
            self._open(cfg)
        source_cls.assert_called_once()

    def test_a_camera_that_will_not_open_fails_the_run_with_its_own_error(self):
        cfg = self._no_playable_scenes()
        with (
            mock.patch.object(session, "WebcamSource", side_effect=RuntimeError("no camera 'X'")),
            self.assertLogs("c64cast", "ERROR") as logs,
            self.assertRaises(session.StackBuildError) as raised,
        ):
            self._open(cfg)
        self.assertEqual(raised.exception.exit_code, 1)
        self.assertIn("no camera 'X'", logs.output[0])


class MissingCameraTest(unittest.TestCase):
    """A camera that cannot be opened ends the run only when a scene needs it.
    One that is there only for [vision] turns gesture control off, the way a
    missing mediapipe or model already does."""

    def _build_with_no_camera(self, cfg: cfgmod.Config) -> session.StackBuildError:
        with (
            mock.patch.object(session, "WebcamSource", side_effect=RuntimeError("no camera")),
            mock.patch.object(session, "_open_backend", side_effect=session.StackBuildError(4)),
            self.assertRaises(session.StackBuildError) as cm,
        ):
            session.build_stack(
                cfg, "a", stop_event=threading.Event(), profiler=mock.MagicMock(name="profiler")
            )
        return cm.exception

    def test_a_camera_only_vision_wanted_turns_vision_off_and_the_run_goes_on(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        cfg.vision.enabled = True
        with self.assertLogs("c64cast", "WARNING") as logs:
            raised = self._build_with_no_camera(cfg)
        self.assertEqual(raised.exit_code, 4, "the build went on to the backend")
        self.assertIn("vision control disabled", "\n".join(logs.output))

    def test_a_camera_a_scene_needs_still_ends_the_run(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="webcam")]
        cfg.vision.enabled = True
        with self.assertLogs("c64cast", "ERROR"):
            raised = self._build_with_no_camera(cfg)
        self.assertEqual(raised.exit_code, 1)

    def test_vision_without_a_camera_builds_no_controller(self):
        cfg = cfgmod.Config()
        cfg.vision.enabled = True
        api = mock.MagicMock(name="api")
        with mock.patch.object(session, "MediaPipeHandRecognizer") as recognizer:
            _, vision = session._build_input_controls(cfg, api, None, "a")
        self.assertIsNone(vision)
        recognizer.assert_not_called()


class WarnIfMenuOpenTest(unittest.TestCase):
    """The post-bring-up menu check: one WARNING when the menu is open, and
    no read at all on firmware without the route."""

    def _api(self, *, supported: bool, screen: object) -> mock.MagicMock:
        api = mock.MagicMock(name="api")
        api.profile.supports_menu_screen = supported
        api.read_menu_screen.return_value = screen
        return api

    def test_open_menu_warns(self):
        api = self._api(supported=True, screen=object())
        with self.assertLogs("c64cast", level="WARNING") as cm:
            session._warn_if_menu_open(api)
        self.assertIn("menu is open", cm.output[0])

    def test_closed_menu_is_quiet(self):
        api = self._api(supported=True, screen=None)
        with self.assertNoLogs("c64cast", level="WARNING"):
            session._warn_if_menu_open(api)
        api.read_menu_screen.assert_called_once()

    def test_firmware_without_the_route_is_not_asked(self):
        api = self._api(supported=False, screen=object())
        session._warn_if_menu_open(api)
        api.read_menu_screen.assert_not_called()


class OpenBackendIdentityTest(unittest.TestCase):
    """The connect line asks for the firmware build only at -v, where the
    root logger is at DEBUG."""

    def _detailed_at(self, level: str) -> bool:
        cfg = cfgmod.Config()
        api = mock.MagicMock()
        api.probe.return_value = "HTTP 200"
        api.describe_device.return_value = "Ultimate 64-II"
        with (
            mock.patch.object(session, "make_backend", return_value=api),
            mock.patch.object(session.hw_provision, "resolve_system"),
            mock.patch.object(session.hw_provision, "resolve_palette"),
            self.assertLogs("c64cast", level=level) as logs,
        ):
            session._open_backend(cfg, "system")
        self.assertIn("connected device: Ultimate 64-II", "\n".join(logs.output))
        return api.describe_device.call_args.kwargs["detailed"]

    def test_default_verbosity_leaves_the_build_out(self):
        self.assertFalse(self._detailed_at("INFO"))

    def test_debug_asks_for_the_build(self):
        self.assertTrue(self._detailed_at("DEBUG"))


class OpenBackendResolvedRateTest(unittest.TestCase):
    """A sample rate checked against NTSC while `system` was still "auto" is
    checked again once the machine says which standard it runs."""

    RATE_ABOVE_THE_PAL_CEILING = 12600

    def _open(self, resolved: str) -> None:
        cfg = cfgmod.Config()
        cfg.audio.enabled = True
        cfg.audio.sample_rate = self.RATE_ABOVE_THE_PAL_CEILING
        self.api = mock.MagicMock()
        self.api.probe.return_value = "HTTP 200"

        def resolve(cfg: cfgmod.Config, _api: object) -> None:
            cfg.ultimate64.system = resolved

        with (
            mock.patch.object(session, "make_backend", return_value=self.api),
            mock.patch.object(session.hw_provision, "resolve_system", side_effect=resolve),
            mock.patch.object(session.hw_provision, "resolve_palette"),
            self.assertLogs("c64cast", level="INFO") as logs,
        ):
            try:
                session._open_backend(cfg, "system")
            finally:
                self.logs = "\n".join(logs.output)

    def test_a_rate_too_fast_for_the_resolved_pal_machine_stops_the_build(self):
        with self.assertRaises(session.StackBuildError) as ctx:
            self._open("PAL")
        self.assertEqual(ctx.exception.exit_code, 5)
        self.assertIn("[audio].sample_rate", self.logs)
        self.api.close.assert_called_once()

    def test_the_same_rate_on_an_ntsc_machine_opens(self):
        self._open("NTSC")
        self.api.close.assert_not_called()


class BuildStackHardwarePaletteTest(unittest.TestCase):
    """build_stack provisions the run's palette pusher after the startup
    resets, and a build that fails later gives the machine its own palette
    back. Everything around the call is stubbed; the step after it fails the
    build, which runs the unwind ladder."""

    def _build(self, cfg: cfgmod.Config, control: object) -> mock.MagicMock:
        api = mock.MagicMock(name="api")
        api.profile.max_fps = None
        api.disable_case_switch.side_effect = session.StackBuildError(4)
        api.read_menu_screen.return_value = None
        self.cleared_before_provision: list[bool] = []

        def provision_after_noting(*_args, **_kwargs):
            self.cleared_before_provision.append(api.run_basic_clear_loop.called)
            return control

        provision = mock.MagicMock(side_effect=provision_after_noting)
        with (
            mock.patch.object(session, "_open_backend", return_value=api),
            mock.patch.object(session, "hw_provision"),
            mock.patch.object(session, "_build_audio", return_value=mock.MagicMock(name="audio")),
            mock.patch.object(session, "_resolve_reu_available", return_value=False),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]),
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette", provision),
        ):
            with self.assertRaises(session.StackBuildError):
                session.build_stack(
                    cfg,
                    "a",
                    stop_event=threading.Event(),
                    profiler=mock.MagicMock(name="profiler"),
                    is_ensemble=True,
                )
        return provision

    def test_it_provisions_after_the_startup_reset_for_this_run(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        provision = self._build(cfg, None)
        self.assertEqual(self.cleared_before_provision, [True])
        provision.assert_called_once()
        self.assertIs(provision.call_args.args[1], cfg)
        self.assertTrue(provision.call_args.kwargs["is_ensemble"])

    def test_a_build_that_fails_afterwards_restores_the_machines_palette(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        control = mock.MagicMock(name="control")
        self._build(cfg, control)
        control.restore.assert_called_once()


class FadeToBlackTest(unittest.TestCase):
    def _fade(self, *, supports_read: bool = True, memory: dict[int, bytes] | None = None):
        api = mock.MagicMock(name="api")
        api.profile.supports_read = supports_read
        api.read_memory.side_effect = lambda addr, _length: (memory or {}).get(addr)
        with mock.patch.object(session.time, "sleep"):
            session._fade_to_black(api)
        return api

    def test_border_background_and_text_dim_from_the_machines_own_colors(self):
        # $D020/$D021 and color RAM read back with junk in the unused high nibble.
        api = self._fade(memory={0xD020: b"\xfe\xf6", 0xD800: b"\xf1" * 1000})
        shades = [c.args[1:] for c in api.write_regs.call_args_list]
        text = [c.args[1] for c in api.write_memory_file.call_args_list]
        self.assertGreater(len(set(shades)), 2)
        self.assertNotEqual(shades[0], (0, 0))
        self.assertEqual(shades[-1], (0, 0))
        self.assertEqual(text[-1], bytes(1000))
        self.assertLess(max(max(t) for t in text), 16)

    def test_a_screen_that_cannot_be_read_goes_straight_to_black(self):
        for label, api in (
            ("no read support", self._fade(supports_read=False)),
            ("failed read", self._fade(memory={})),
        ):
            with self.subTest(label):
                api.write_regs.assert_called_once_with("D020", 0, 0)
                api.write_memory_file.assert_not_called()

    def test_firmware_without_reads_is_never_asked_to_read(self):
        self._fade(supports_read=False).read_memory.assert_not_called()


class BuildStackStartsBlackTest(unittest.TestCase):
    def test_the_fade_comes_before_provisioning_and_a_failed_build_resets(self):
        calls: list[str] = []
        api = mock.MagicMock(name="api")
        api.reset.side_effect = lambda: calls.append("reset")
        api.close.side_effect = lambda: calls.append("close")

        def fail(*_args: object) -> None:
            calls.append("provision")
            raise session.StackBuildError(4)

        cfg = cfgmod.Config()
        cfg.audio.enabled = False
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        with (
            mock.patch.object(session, "_open_backend", return_value=api),
            mock.patch.object(
                session, "_fade_to_black", side_effect=lambda _: calls.append("fade")
            ),
            mock.patch.object(session.hw_provision, "provision_reu", side_effect=fail),
            self.assertRaises(session.StackBuildError),
        ):
            session.build_stack(
                cfg,
                "a",
                stop_event=threading.Event(),
                profiler=mock.MagicMock(name="profiler"),
            )
        self.assertEqual(calls, ["fade", "provision", "reset", "close"])


class BuildStackResolvesReuAfterBringUpTest(unittest.TestCase):
    """The TeensyROM's REU runs only once the clear loop's launch starts it, so
    build_stack decides REU staging, and builds the scenes, after that."""

    def test_reu_staging_is_decided_after_the_clear_loop(self):
        api = mock.MagicMock(name="api")
        api.profile = TEENSYROM_PROFILE
        api.disable_case_switch.side_effect = session.StackBuildError(4)
        api.read_menu_screen.return_value = None
        seen: list[tuple[str, bool]] = []

        def note(label: str, result: object = None):
            def record(*_args, **_kwargs):
                seen.append((label, api.run_basic_clear_loop.called))
                return result

            return record

        cfg = cfgmod.Config()
        cfg.audio.enabled = False
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        with (
            mock.patch.object(session, "_open_backend", return_value=api),
            mock.patch.object(session, "hw_provision"),
            mock.patch.object(
                session, "_coerce_reu_staged_for_backend", side_effect=note("coerce")
            ),
            mock.patch.object(
                session, "_resolve_reu_available", side_effect=note("resolve", False)
            ),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(
                session.scene_factory, "scenes_from_config", side_effect=note("scenes", [])
            ),
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette"),
            self.assertRaises(session.StackBuildError),
        ):
            session.build_stack(cfg, "a", stop_event=threading.Event(), profiler=mock.MagicMock())
        self.assertEqual(seen, [("coerce", True), ("resolve", True), ("scenes", True)])


class ResolveReuFromTheLinkTest(unittest.TestCase):
    """`use_reu_staged = "auto"` on a REU whose size the link reported."""

    @staticmethod
    def _api(size: int) -> mock.MagicMock:
        return mock.MagicMock(
            profile=replace(TEENSYROM_PROFILE, supports_reu=True, reu_size_bytes=size)
        )

    def test_a_reu_that_holds_the_slots_stages_bitmap_video(self):
        with self.assertLogs("c64cast", level="INFO") as logs:
            self.assertTrue(session._resolve_reu_available(cfgmod.Config(), self._api(512 << 10)))
        self.assertIn("512 KiB", logs.output[0])

    def test_a_reu_too_small_for_the_slots_keeps_host_dma(self):
        api = self._api(128 << 10)
        with self.assertLogs("c64cast", level="INFO"):
            self.assertFalse(session._resolve_reu_available(cfgmod.Config(), api))
        self.assertFalse(reu_stages_bitmap(api.profile))

    def test_skip_probe_still_stages_on_a_reu_the_link_reported(self):
        # --skip-probe skips the Ultimate's REST query, not the bring-up's
        # WriteREU probe, and the found REU already turns off the page-flip
        # fallback (resolve_double_buffer), so declining here tears hires.
        cfg = cfgmod.Config()
        cfg.debug.skip_probe = True
        with self.assertLogs("c64cast", level="INFO"):
            self.assertTrue(session._resolve_reu_available(cfg, self._api(512 << 10)))

    def test_the_slots_span_is_what_fits(self):
        # The TeensyROM's host writes wrap at the REU's size as the C64's reads do.
        span = REU_VIDEO_TOP + 1 - REU_VIDEO_BITMAP_BASE
        profile = replace(TEENSYROM_PROFILE, supports_reu=True)
        self.assertTrue(reu_stages_bitmap(replace(profile, reu_size_bytes=span)))
        self.assertFalse(reu_stages_bitmap(replace(profile, reu_size_bytes=span - 1)))

    def test_an_ultimate_needs_the_slots_own_addresses(self):
        for size, stages in ((512 << 10, False), (8 << 20, False), (16 << 20, True)):
            with self.subTest(size=size):
                profile = replace(ULTIMATE_PROFILE, reu_size_bytes=size)
                self.assertEqual(reu_stages_bitmap(profile), stages)


class _RestReu:
    """An Ultimate's REU settings, served over REST and changed by a PUT."""

    def __init__(self, enabled: str, size: str, *, resizes: bool) -> None:
        self.settings = {"RAM Expansion Unit": enabled, "REU Size": size}
        self.resizes = resizes
        self.api = mock.MagicMock(name="api", profile=ULTIMATE_PROFILE, base_url="http://fake")
        self.api.session.get.return_value.json.side_effect = lambda: {
            "C64 and Cartridge Settings": dict(self.settings),
            "errors": [],
        }
        self.api.put_config_item.side_effect = self._put
        self.api.read_menu_screen.return_value = None

    def _put(self, _category: str, item: str, value: str, **_kwargs: object) -> None:
        if not self.resizes:
            raise requests.ConnectionError("refused")
        self.settings[item] = value


class UltimateReuDecisionTest(unittest.TestCase):
    """What build_stack settles on for the REU an Ultimate reports."""

    def _built(
        self,
        cfg: cfgmod.Config,
        *,
        enabled: str = "Enabled",
        size: str = "512 KB",
        resizes: bool = True,
    ) -> bool:
        """`reu_available` as the scene build receives it."""
        rest = _RestReu(enabled, size, resizes=resizes)
        with (
            mock.patch.object(session, "_open_backend", return_value=rest.api),
            mock.patch.object(session.hw_provision, "provision_sampler", return_value=None),
            mock.patch.object(session.hw_provision, "provision_master_volume", return_value=None),
            mock.patch.object(session.hw_provision, "provision_video_output", return_value=None),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(session, "_build_audio", return_value=None),
            mock.patch.object(
                session.scene_factory, "scenes_from_config", side_effect=session.StackBuildError(4)
            ) as scenes,
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette"),
            self.assertLogs("c64cast", level="INFO") as logs,
            self.assertRaises(session.StackBuildError),
        ):
            session.build_stack(cfg, "a", stop_event=threading.Event(), profiler=mock.MagicMock())
        self.logs = "\n".join(logs.output)
        self.settings = rest.settings
        return scenes.call_args.kwargs["reu_available"]

    @staticmethod
    def _cfg(*, staged: bool | str = "auto", auto_reu: bool = True) -> cfgmod.Config:
        cfg = cfgmod.Config()
        cfg.audio.enabled = False
        cfg.video.use_reu_staged = staged
        cfg.ultimate64.auto_reu = auto_reu
        cfg.scenes = [cfgmod.SceneCfg(type="video", display="mhires", file="x.mp4")]
        return cfg

    def test_auto_grows_a_small_reu_stages_and_restores_it(self):
        self.assertTrue(self._built(self._cfg()))
        self.assertIn("16384 KiB", self.logs)
        self.assertEqual(self.settings["REU Size"], "512 KB", "restored when the build failed")

    def test_auto_keeps_host_dma_on_a_reu_left_small(self):
        for case, cfg, resizes in (
            ("auto_reu off", self._cfg(auto_reu=False), True),
            ("resize refused", self._cfg(), False),
        ):
            with self.subTest(case):
                self.assertFalse(self._built(cfg, resizes=resizes))
                self.assertIn("512 KiB Ultimate REU is smaller", self.logs)

    def test_a_bitmap_scene_not_staged_is_page_flipped(self):
        for case, staged, reu_available, flips in (
            ("staged", "auto", True, False),
            ("REU unusable", "auto", False, True),
            ("staging turned off", False, True, True),
        ):
            with self.subTest(case):
                cfg = self._cfg(staged=staged)
                cfg.scenes = [
                    cfgmod.SceneCfg(
                        type="generative", source="plasma", display="mhires", audio_source="none"
                    )
                ]
                scene = scene_factory.build_scene(
                    cfg.scenes[0],
                    cfg,
                    mock.MagicMock(profile=ULTIMATE_PROFILE),
                    None,
                    None,
                    reu_available=reu_available,
                )
                mode = scene.display_mode
                assert isinstance(mode, MultiHiresDisplayMode), mode
                self.assertIs(mode.use_reu_staged, not flips)
                self.assertIs(mode.double_buffer, flips)

    def test_auto_leaves_a_disabled_reu_disabled(self):
        self.assertFalse(self._built(self._cfg(), enabled="Disabled"))
        self.assertEqual(self.settings["RAM Expansion Unit"], "Disabled")

    def test_explicit_staging_on_a_reu_left_small_falls_back_with_a_warning(self):
        for case, cfg, resizes in (
            ("auto_reu off", self._cfg(staged=True, auto_reu=False), True),
            ("resize refused", self._cfg(staged=True), False),
        ):
            with self.subTest(case):
                self._built(cfg, resizes=resizes)
                self.assertIs(cfg.video.use_reu_staged, False)
                self.assertIn("[video].use_reu_staged = true needs", self.logs)

    def test_explicit_staging_grows_the_reu_and_stays(self):
        cfg = self._cfg(staged=True)
        self._built(cfg)
        self.assertIs(cfg.video.use_reu_staged, True)

    def test_explicit_staging_is_honored_unprobed(self):
        cfg = self._cfg(staged=True)
        cfg.debug.skip_probe = True
        self._built(cfg)
        self.assertIs(cfg.video.use_reu_staged, True)

    def test_the_audio_pump_falls_back_on_a_reu_its_region_overruns(self):
        for size, kept in (("512 KB", False), ("16 MB", True)):
            with self.subTest(size=size):
                cfg = self._cfg(staged=False, auto_reu=False)
                cfg.audio.use_reu_pump = True
                self._built(cfg, size=size)
                self.assertIs(cfg.audio.use_reu_pump, kept)


class SaveKeepsTheConfiguredSettingsTest(unittest.TestCase):
    """A save from the C64 menu or live-tune writes the running Config over the
    show file, which must not carry the fallbacks of the machine it ran on."""

    def _saved(self, cfg: cfgmod.Config) -> cfgmod.Config:
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "show.toml")
        playlist = Playlist(
            [mock.MagicMock()],
            mock.MagicMock(profile=ULTIMATE_PROFILE),
            30.0,
            config=cfg,
            config_path=path,
        )
        with (
            mock.patch.object(cfgmod, "machine_baseline", cfgmod.Config),
            self.assertLogs("c64cast", level="INFO"),
        ):
            self.assertTrue(playlist.menu.save_config())
        return cfgmod.load(path)

    def test_a_backend_fallback_is_not_saved(self):
        small = replace(ULTIMATE_PROFILE, reu_size_bytes=512 << 10)
        teensyrom = replace(TEENSYROM_PROFILE, supports_reu=True, reu_size_bytes=512 << 10)
        for case, profile, runs_staged in (
            ("small REU", small, False),
            ("REU only the C64 programs", teensyrom, "auto"),
        ):
            with self.subTest(case):
                cfg = cfgmod.Config()
                cfg.video.use_reu_staged = True
                cfg.audio.use_reu_pump = True
                with self.assertLogs("c64cast", level="INFO"):
                    session._coerce_reu_for_backend(cfg, mock.MagicMock(profile=profile))
                cfg.video.setup_progress_bar = False
                saved = self._saved(cfg)
                self.assertIs(saved.video.use_reu_staged, True)
                self.assertIs(saved.audio.use_reu_pump, True)
                self.assertIs(saved.video.setup_progress_bar, False)
                self.assertEqual(cfg.video.use_reu_staged, runs_staged)
                self.assertIs(cfg.audio.use_reu_pump, False)

    def test_a_transport_fallback_is_not_saved(self):
        cfg = cfgmod.Config()
        cfg.audio.use_reu_pump = True
        midi = cfgmod.MidiControlCfg(enabled=True, cc_map=[{"action": "transport.pause"}])
        with self.assertLogs("c64cast", level="INFO"):
            session._coerce_reu_for_transport(cfg, midi)
        self.assertIs(self._saved(cfg).audio.use_reu_pump, True)

    def test_the_timing_auto_resolves_to_is_not_saved(self):
        cfg = cfgmod.Config()
        cfg.debug.skip_probe = True
        with self.assertLogs("c64cast", level="INFO"):
            hw_provision.resolve_system(cfg, mock.MagicMock(profile=ULTIMATE_PROFILE))
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertEqual(self._saved(cfg).ultimate64.system, "auto")


class BuildStackDacCurveTest(unittest.TestCase):
    """build_stack resolves [audio].dac_curve only for a run with audio, and
    turns a 'calibrated' curve with no calibration into a StackBuildError, so
    build_session tears down the stacks that did come up."""

    def _build(
        self, cfg: cfgmod.Config, resolve: mock.MagicMock, *, supports_sid_config: bool = True
    ) -> None:
        api = self.api = mock.MagicMock(name="api")
        api.profile.max_fps = None
        api.profile.supports_sid_config = supports_sid_config
        api.disable_case_switch.side_effect = session.StackBuildError(4)
        api.read_menu_screen.return_value = None
        self.hw_provision = mock.MagicMock(name="hw_provision")
        with (
            mock.patch.object(session, "_open_backend", return_value=api),
            mock.patch.object(session, "hw_provision", self.hw_provision),
            mock.patch.object(session, "_build_audio", return_value=mock.MagicMock(name="audio")),
            mock.patch.object(session.dac_curve_resolve, "resolve_dac_curve_for_backend", resolve),
            mock.patch.object(session, "_resolve_reu_available", return_value=False),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]),
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette"),
        ):
            session.build_stack(
                cfg, "a", stop_event=threading.Event(), profiler=mock.MagicMock(name="profiler")
            )

    def test_a_missing_calibration_is_a_stack_build_error(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        resolve = mock.MagicMock(side_effect=ValueError("no usable calibration"))
        with (
            self.assertLogs("c64cast", "ERROR") as cm,
            self.assertRaises(session.StackBuildError) as raised,
        ):
            self._build(cfg, resolve)
        self.assertEqual(raised.exception.exit_code, 3)
        self.assertIn("no usable calibration", "\n".join(cm.output))

    def test_a_missing_calibration_fails_before_the_machine_is_touched(self):
        # Master volume, the HDMI mode switch (a capture device re-locks on it)
        # and the reset would all happen only to be reverted by the unwind.
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        resolve = mock.MagicMock(side_effect=ValueError("no usable calibration"))
        with (
            self.assertLogs("c64cast", "ERROR"),
            self.assertRaises(session.StackBuildError),
        ):
            self._build(cfg, resolve)
        resolve.assert_called_once()
        self.assertEqual(
            [c[0] for c in self.hw_provision.mock_calls if c[0].startswith("provision_")], []
        )
        self.api.reset.assert_not_called()
        self.api.close.assert_called_once()

    def test_a_link_without_sid_config_still_provisions_the_chip_model(self):
        # A calibration recorded at $D400 is switched through the chip's own
        # registers, which a TeensyROM+ reaches as well as an Ultimate (#605).
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        curve = session.dac_curve_resolve.DacCurve(
            "calibrated:k", bytes(256), (None, "ARMSID 6581")
        )
        provision = mock.MagicMock(return_value=None)
        with (
            mock.patch.object(
                session.dac_curve_resolve, "provision_calibrated_chip_model", provision
            ),
            self.assertRaises(session.StackBuildError),
        ):
            self._build(cfg, mock.MagicMock(return_value=curve), supports_sid_config=False)
        provision.assert_called_once_with(self.api, curve)

    def test_a_run_without_audio_resolves_no_curve(self):
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        cfg.audio.enabled = False
        resolve = mock.MagicMock()
        with self.assertRaises(session.StackBuildError):
            self._build(cfg, resolve)
        resolve.assert_not_called()


class BuildSessionOpensEverySystemFirstTest(unittest.TestCase):
    """build_session opens every system and resolves every DAC curve before it
    provisions any, so a later system's failure costs an earlier one no HDMI
    mode switch or reset."""

    def setUp(self):
        self.addCleanup(profiler_mod.set_profiler, profiler_mod.get_profiler())

    def _build(
        self,
        resolve_effects: list,
        *,
        fail_provisioning_of: tuple[str, ...] = ("a", "b"),
        close_raises: dict[str, BaseException] | None = None,
        expect: type[BaseException] = session.StackBuildError,
    ) -> None:
        loaded = _loaded(["a", "b"], is_ensemble=True)
        for cfg in loaded.cfgs:
            cfg.audio.enabled = True
            cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        self.events: list[str] = []
        self.apis: dict[str, mock.MagicMock] = {}

        def open_backend(cfg, name):
            api = mock.MagicMock(name=f"api-{name}")
            api.profile.max_fps = None
            api.read_menu_screen.return_value = None
            if name in fail_provisioning_of:
                api.disable_case_switch.side_effect = session.StackBuildError(4)
            if close_raises and name in close_raises:
                api.close.side_effect = close_raises[name]
            self.apis[name] = api
            self.events.append(f"open {name}")
            return api

        hw = mock.MagicMock(name="hw_provision")
        hw.provision_reu.side_effect = lambda api, cfg: self.events.append(
            f"provision {'a' if api is self.apis['a'] else 'b'}"
        )
        self.hw = hw
        with (
            mock.patch.object(session, "_open_backend", side_effect=open_backend),
            mock.patch.object(session, "hw_provision", hw),
            mock.patch.object(session, "_build_audio", return_value=mock.MagicMock()),
            mock.patch.object(
                session.dac_curve_resolve,
                "resolve_dac_curve_for_backend",
                side_effect=resolve_effects,
            ),
            mock.patch.object(session, "_resolve_reu_available", return_value=False),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]),
            mock.patch.object(session, "Playlist"),
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette"),
            mock.patch.object(session.dac_curve_resolve, "provision_calibrated_chip_model"),
            self.assertRaises(expect) as raised,
        ):
            session.build_session(_args(), loaded, loaded.cfgs)
        self.raised = raised.exception

    def test_a_later_systems_missing_calibration_provisions_no_system(self):
        curve = session.dac_curve_resolve.DacCurve("calibrated:k", bytes(256))
        with self.assertLogs("c64cast", "ERROR"):
            self._build([curve, ValueError("no usable calibration")])
        self.assertEqual(self.raised.exit_code, 3)
        self.assertEqual(self.events, ["open a", "open b"])
        self.hw.provision_reu.assert_not_called()
        for api in self.apis.values():
            api.reset.assert_not_called()
            api.close.assert_called_once()

    def test_a_ctrl_c_releasing_an_opened_system_still_releases_the_rest(self):
        curve = session.dac_curve_resolve.DacCurve("calibrated:k", bytes(256))
        with self.assertLogs("c64cast", "WARNING"):
            self._build(
                [curve, ValueError("no usable calibration")],
                close_raises={"a": KeyboardInterrupt()},
                expect=KeyboardInterrupt,
            )
        for api in self.apis.values():
            api.close.assert_called_once()

    def test_a_system_provisioned_before_a_failure_is_released_once(self):
        curve = session.dac_curve_resolve.DacCurve("calibrated:k", bytes(256))
        self._build([curve, curve], fail_provisioning_of=("b",))
        self.assertEqual(self.events, ["open a", "open b", "provision a", "provision b"])
        for api in self.apis.values():
            api.close.assert_called_once()
        self.assertEqual(self.hw.restore_reu.call_count, 2)

    def test_every_system_is_opened_before_the_first_is_provisioned(self):
        curve = session.dac_curve_resolve.DacCurve("calibrated:k", bytes(256))
        self._build([curve, curve])
        self.assertEqual(self.raised.exit_code, 4)
        self.assertEqual(self.events, ["open a", "open b", "provision a"])
        for api in self.apis.values():
            api.close.assert_called_once()


class BuildPreviewAndRecordingTest(unittest.TestCase):
    def test_a_recorder_that_fails_to_start_detaches_the_framebuffer(self):
        # The write listener costs a shadow-memory update on every DMA write for the
        # rest of the run, and nothing else in the tree reads the framebuffer — so
        # preview off plus a bad fourcc must leave nothing registered.
        cfg = cfgmod.Config()
        cfg.preview.enabled = False
        cfg.recording.enabled = True
        api = mock.MagicMock(name="api")
        with (
            tmp_cwd(),
            mock.patch("c64cast.video.framebuffer.Framebuffer") as fb_cls,
            mock.patch("c64cast.video.preview.StreamRecorder", side_effect=RuntimeError("fourcc")),
        ):
            with self.assertLogs("c64cast", level="ERROR"):
                framebuffer, preview_window, recorder = session._build_preview_and_recording(
                    cfg, api, "a", is_ensemble=False
                )
            self.assertEqual(os.listdir("."), [], "the claimed file was left behind")
        self.assertIsNone(framebuffer)
        self.assertIsNone(preview_window)
        self.assertIsNone(recorder)
        on_write = fb_cls.return_value.on_write
        api.add_write_listener.assert_called_once_with(on_write)
        api.remove_write_listener.assert_called_once_with(on_write)
        on_reu_write = fb_cls.return_value.on_reu_write
        api.add_reu_write_listener.assert_called_once_with(on_reu_write)
        api.remove_reu_write_listener.assert_called_once_with(on_reu_write)

    def _record(self, path: str, recording_dir: Path | None = None, *, start_error=None):
        cfg = cfgmod.Config()
        cfg.recording.enabled = True
        cfg.recording.path = path
        api = mock.MagicMock(name="api")
        with (
            mock.patch("c64cast.video.framebuffer.Framebuffer"),
            mock.patch("c64cast.video.preview.StreamRecorder") as recorder_cls,
        ):
            recorder_cls.return_value.start.side_effect = start_error
            _, _, recorder = session._build_preview_and_recording(
                cfg, api, "a", is_ensemble=False, recording_dir=recording_dir
            )
        return recorder, recorder_cls

    def test_a_recording_never_overwrites_an_existing_file(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "show.mp4").write_bytes(b"last night")
        with self.assertLogs("c64cast", level="INFO") as logs:
            recorder, recorder_cls = self._record(str(tmp / "show.mp4"))
        self.assertIsNotNone(recorder)
        self.assertEqual(recorder_cls.call_args.args[1], str(tmp / "show-2.mp4"))
        self.assertEqual((tmp / "show.mp4").read_bytes(), b"last night")
        self.assertTrue(any("show-2.mp4" in m for m in logs.output), logs.output)

    def test_a_recording_dir_keeps_only_the_file_name(self):
        tmp = Path(tempfile.mkdtemp())
        jail = tmp / "recordings"
        elsewhere = tmp / "home" / ".ssh"
        recorder, recorder_cls = self._record(str(elsewhere / "authorized_keys.mp4"), jail)
        self.assertIsNotNone(recorder)
        self.assertEqual(recorder_cls.call_args.args[1], str(jail / "authorized_keys.mp4"))
        self.assertFalse(elsewhere.exists())

    def test_a_recorder_that_fails_to_open_is_not_kept(self):
        # A recorder whose writer never opened was returned anyway, and the
        # stack later stopped it as if it were recording.
        tmp = Path(tempfile.mkdtemp())
        with self.assertLogs("c64cast", level="ERROR"):
            recorder, _ = self._record(
                str(tmp / "show.mp4"), start_error=RuntimeError("VideoWriter failed")
            )
        self.assertIsNone(recorder)
        self.assertEqual(os.listdir(tmp), [])

    def test_a_recording_in_a_missing_directory_is_disabled_not_fatal(self):
        tmp = Path(tempfile.mkdtemp())
        with self.assertLogs("c64cast", level="ERROR") as logs:
            recorder, recorder_cls = self._record(str(tmp / "missing" / "show.mp4"))
        self.assertIsNone(recorder)
        recorder_cls.assert_not_called()
        self.assertTrue(any("recording disabled" in m for m in logs.output), logs.output)

    def test_a_recording_with_every_numbered_name_taken_is_disabled_not_fatal(self):
        tmp = Path(tempfile.mkdtemp())
        for name in ("show.mp4", "show-2.mp4"):
            (tmp / name).write_bytes(b"keep")
        with (
            mock.patch.object(session, "_MAX_RECORDING_NAME_ATTEMPTS", 2),
            self.assertLogs("c64cast", level="ERROR") as logs,
        ):
            recorder, recorder_cls = self._record(str(tmp / "show.mp4"))
        self.assertIsNone(recorder)
        recorder_cls.assert_not_called()
        self.assertTrue(any("recording disabled" in m for m in logs.output), logs.output)
        self.assertEqual(sorted(os.listdir(tmp)), ["show-2.mp4", "show.mp4"])


class StartServicesTest(unittest.TestCase):
    def test_a_control_plane_that_refuses_to_start_does_not_kill_the_session(self):
        sess = _session("a")
        sess.cfgs[0].control.enabled = True
        with mock.patch(
            "c64cast.control.control_plane.start_control_server",
            side_effect=RuntimeError("port in use"),
        ):
            with self.assertLogs("c64cast", level="ERROR") as logged:
                session.start_services(sess)  # no raise
        self.assertIn("control plane disabled: port in use", logged.output[0])
        self.assertIsNone(sess.control_server)

    def test_a_non_interactive_session_skips_the_in_session_control_plane(self):
        # A long-lived host serves its own API and is already holding the
        # port; starting a second server on it would collide.
        sess = _session("a", interactive=False)
        sess.cfgs[0].control.enabled = True
        with mock.patch("c64cast.control.control_plane.start_control_server") as start:
            session.start_services(sess)
        start.assert_not_called()


class BuildStackReleaseInterruptTest(unittest.TestCase):
    """build_stack called on its own owns the Ctrl+C count for its failure
    ladder: a "hurry" finishes the ladder and then replaces the build error, a
    second one stops it at once. (Under build_session the caller owns both.)"""

    def _build_that_fails(self, **restore_effects: BaseException) -> None:
        api = mock.MagicMock(name="api")
        api.profile.max_fps = None
        api.disable_case_switch.side_effect = session.StackBuildError(4)
        api.read_menu_screen.return_value = None
        hw = mock.MagicMock(name="hw_provision")
        for restore, exc in restore_effects.items():
            getattr(hw, restore).side_effect = exc
        cfg = cfgmod.Config()
        cfg.scenes = [cfgmod.SceneCfg(type="blank")]
        cfg.audio.enabled = False
        with (
            mock.patch.object(session, "_open_backend", return_value=api),
            mock.patch.object(session, "hw_provision", hw),
            mock.patch.object(session.dac_curve_resolve, "resolve_dac_curve_for_backend"),
            mock.patch.object(session, "_resolve_reu_available", return_value=False),
            mock.patch.object(session, "_resolve_sampler_available", return_value=False),
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]),
            mock.patch.object(session.char_rom, "ensure_installed"),
            mock.patch.object(session.time, "sleep"),
            mock.patch.object(session.hardware_palette, "provision_hardware_palette"),
            self.assertLogs("c64cast", "WARNING"),
            self.assertRaises(BaseException) as raised,
        ):
            session.build_stack(
                cfg, "a", stop_event=threading.Event(), profiler=mock.MagicMock(name="profiler")
            )
        self.raised = raised.exception
        self.hw = hw
        self.api = api

    def test_a_ctrl_c_in_the_failure_ladder_finishes_it_and_replaces_the_build_error(self):
        hurry = KeyboardInterrupt("hurry")
        self._build_that_fails(restore_sampler=hurry)
        self.assertIs(self.raised, hurry)
        self.hw.restore_reu.assert_called_once()
        self.api.close.assert_called_once()

    def test_a_second_ctrl_c_in_the_failure_ladder_stops_it_at_once(self):
        hard_stop = KeyboardInterrupt("hard stop")
        self._build_that_fails(
            restore_master_volume=KeyboardInterrupt("hurry"), restore_sampler=hard_stop
        )
        self.assertIs(self.raised, hard_stop)
        self.hw.restore_reu.assert_not_called()
        self.api.close.assert_not_called()


class TeardownSessionTest(unittest.TestCase):
    def test_order_is_inputs_then_servers_then_stacks_reversed(self):
        sess = _session("a", "b")
        order: list[str] = []
        sess.midi_control_listener = mock.MagicMock()
        sess.midi_control_listener.stop.side_effect = lambda: order.append("midi")
        sess.wled_device_server = mock.MagicMock()
        sess.wled_device_server.stop.side_effect = lambda: order.append("wled")
        sess.control_server = mock.MagicMock()
        sess.control_server.stop.side_effect = lambda: order.append("control")
        with mock.patch.object(
            session,
            "teardown_stack",
            side_effect=lambda st, _interrupts: order.append(f"stack-{st.name}"),
        ):
            session.teardown_session(sess, save_live_tune=False)
        self.assertEqual(order, ["midi", "wled", "control", "stack-b", "stack-a"])

    def test_a_teardown_that_raises_still_tears_down_the_stacks_under_it(self):
        # A second Ctrl+C while system b's teardown runs must not cost a its
        # final reset.
        sess = _session("a", "b")
        torn: list[str] = []

        def teardown(st, _interrupts):
            torn.append(st.name)
            if st.name == "b":
                raise KeyboardInterrupt

        with mock.patch.object(session, "teardown_stack", side_effect=teardown):
            with self.assertRaises(KeyboardInterrupt):
                session.teardown_session(sess, save_live_tune=False)
        self.assertEqual(torn, ["b", "a"])

    def _teardown_with_interrupts(self, b_steps: dict[str, BaseException]):
        """teardown_session over real teardown_stack calls, a and b built; each
        of b's named steps (``audio`` / ``reset``) raises its interrupt. Returns
        a, b and what propagated."""
        sess = _session("a", "b")
        a, b = sess.stacks
        for st in (a, b):
            st.audio = mock.MagicMock(name=f"audio-{st.name}")
        if "audio" in b_steps:
            b.audio.close.side_effect = b_steps["audio"]
        if "reset" in b_steps:
            b.api.reset.side_effect = b_steps["reset"]
        with (
            self.assertLogs("c64cast", "WARNING"),
            self.assertRaises(BaseException) as raised,
        ):
            session.teardown_session(sess, save_live_tune=False)
        return a, b, raised.exception

    def test_a_ctrl_c_in_one_stack_still_releases_every_stack_then_propagates(self):
        # "Hurry", counted across stacks: b finishes its steps, a is released,
        # and the interrupt is raised once they are done.
        hurry = KeyboardInterrupt("hurry")
        a, b, raised = self._teardown_with_interrupts({"audio": hurry})
        self.assertIs(raised, hurry)
        b.api.reset.assert_called_once()
        b.api.close.assert_called_once()
        a.audio.close.assert_called_once()
        a.api.reset.assert_called_once()
        a.api.close.assert_called_once()

    def test_a_second_ctrl_c_stops_every_stack_at_once(self):
        hard_stop = KeyboardInterrupt("hard stop")
        a, b, raised = self._teardown_with_interrupts(
            {"audio": KeyboardInterrupt("hurry"), "reset": hard_stop}
        )
        self.assertIs(raised, hard_stop)
        b.api.close.assert_not_called()
        a.audio.close.assert_not_called()
        a.api.reset.assert_not_called()
        a.api.close.assert_not_called()

    def test_the_playlists_are_stopped_and_drained_before_the_stacks(self):
        # teardown_stack closes audio, resets and closes the API. Running that
        # underneath a worker still issuing DMA writes is the mid-DMA cut that wedges
        # the machine into needing a power cycle, and "safe from a finally:" has to
        # cover the escapes where the caller never got to drain them.
        sess = _session("a")
        order: list[str] = []

        def worker() -> None:
            sess.stop_event.wait()
            order.append("thread")

        t = threading.Thread(target=worker, name="playlist-a")
        t.start()
        sess.threads = [t]
        with mock.patch.object(
            session, "teardown_stack", side_effect=lambda st, _interrupts: order.append("stack")
        ):
            session.teardown_session(sess, save_live_tune=False)
        self.assertEqual(order, ["thread", "stack"])
        self.assertFalse(t.is_alive())

    def test_a_failing_server_shutdown_still_reaches_the_stacks(self):
        # The stacks are where the final reset lives. Nothing upstream of it
        # may be allowed to cost the run that reset.
        sess = _session("a")
        sess.control_server = mock.MagicMock()
        sess.control_server.stop.side_effect = RuntimeError("already dead")
        with mock.patch.object(session, "teardown_stack") as td:
            with self.assertLogs("c64cast", level="ERROR"):
                session.teardown_session(sess, save_live_tune=False)
        td.assert_called_once()

    def test_a_failing_live_tune_save_does_not_mask_the_shutdown(self):
        sess = _session("a")
        with (
            mock.patch.object(session, "teardown_stack"),
            mock.patch.object(session, "_maybe_save_live_tune", side_effect=RuntimeError("boom")),
        ):
            with self.assertLogs("c64cast", level="ERROR"):
                session.teardown_session(sess)  # no raise

    def test_a_non_interactive_session_never_reaches_the_save_prompt(self):
        # _maybe_save_live_tune calls input(); on a daemon with a tty that
        # would park the stop path forever.
        sess = _session("a", interactive=False)
        with (
            mock.patch.object(session, "teardown_stack"),
            mock.patch.object(session, "_maybe_save_live_tune") as save,
        ):
            session.teardown_session(sess)
        save.assert_not_called()


class ReloadAllTest(unittest.TestCase):
    def test_a_system_with_no_config_file_is_skipped(self):
        sess = _session("a")  # paths are all None
        with mock.patch.object(session.scene_factory, "scenes_from_config") as sfc:
            session.reload_all(sess)
        sfc.assert_not_called()

    def test_a_bad_reload_keeps_the_current_playlist(self):
        sess = _session("a")
        sess.loaded.paths[0] = "show.toml"
        with (
            mock.patch.object(session.cfgmod, "load", side_effect=cfgmod.ConfigError("bad toml")),
            self.assertLogs("c64cast", level="ERROR"),
        ):
            session.reload_all(sess)
        sess.stacks[0].playlist.request_reload.assert_not_called()


class ReloadPinsReuPumpTest(unittest.TestCase):
    """A reload resolves scenes against the REU pump the running streamer has,
    not against what the files now say: a pump the streamer runs would
    otherwise read as off whenever the files no longer turn it on, and let a
    petscii scene stage through the REU the pump drives."""

    def setUp(self):
        from c64cast.app.scene_factory import _warn_host_rec_staging_dropped

        _warn_host_rec_staging_dropped.cache_clear()
        self.addCleanup(_warn_host_rec_staging_dropped.cache_clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        master = os.path.join(tmp.name, "master.toml")
        with open(master, "w", encoding="utf-8") as f:
            f.write(
                '[ensemble]\nsystems = [{ name = "a", config = "a.toml" }]\n'
                "[audio]\nuse_reu_pump = true\n"
            )
        self.system_toml = os.path.join(tmp.name, "a.toml")
        with open(self.system_toml, "w", encoding="utf-8") as f:
            f.write(
                '[ultimate64]\nurl = "u64://192.0.2.1"\n'
                "[video]\nuse_reu_staged = true\n"
                '[[scenes]]\ntype = "blank"\n'
            )
        self.loaded = cfgmod.load_master(master)
        self.assertTrue(self.loaded.cfgs[0].audio.use_reu_pump)
        stack = fake_system_stack("a")
        stack.api.profile = ULTIMATE_PROFILE
        stack.audio = mock.MagicMock(spec=AudioStreamer)
        stack.audio.use_reu_pump = True
        stack.reu_available = True
        self.sess = session.Session(
            args=_args(),
            loaded=self.loaded,
            cfgs=self.loaded.cfgs,
            stacks=[stack],
            ensemble=None,
            stop_event=threading.Event(),
            profiler=mock.MagicMock(name="profiler"),
        )

    def _petscii_staged(self, cfg: cfgmod.Config) -> bool:
        wiring = scene_factory.display_wiring_for_scene(cfg.scenes[0], cfg, reu_available=True)
        with self.assertLogs("c64cast.app.scene_factory", level="WARNING"):
            mode = scene_factory.build_wired_display_mode("petscii", wiring)
        return bool(mode.use_reu_staged)

    def test_reload_all_rebuilds_petscii_without_reu_staging(self):
        with mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc:
            session.reload_all(self.sess)
        cfg = sfc.call_args.args[0]
        self.assertTrue(cfg.audio.use_reu_pump)
        self.assertFalse(self._petscii_staged(cfg))

    def test_control_plane_reload_rebuilds_petscii_without_reu_staging(self):
        loaders, _ = session.reload_registries(self.sess)
        with mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc:
            loaders["a"]()
        cfg = sfc.call_args.args[0]
        self.assertTrue(cfg.audio.use_reu_pump)
        self.assertFalse(self._petscii_staged(cfg))

    def _system_file_turns_the_pump_on(self):
        with open(self.system_toml, "a", encoding="utf-8") as f:
            f.write("[audio]\nuse_reu_pump = true\n")

    def test_no_streamer_pins_the_pump_off(self):
        self._system_file_turns_the_pump_on()
        self.sess.stacks[0].audio = None
        with mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc:
            session.reload_all(self.sess)
        self.assertFalse(sfc.call_args.args[0].audio.use_reu_pump)

    def test_streamer_without_the_pump_pins_it_off(self):
        self._system_file_turns_the_pump_on()
        self.sess.stacks[0].audio.use_reu_pump = False
        with mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc:
            session.reload_all(self.sess)
        self.assertFalse(sfc.call_args.args[0].audio.use_reu_pump)


class ReloadComposesLikeStartupTest(unittest.TestCase):
    """A reload composes each system's Config the way startup did (#557): the
    master's cascaded defaults and the backend coercion are re-applied, not
    just the system file plus the CLI."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _write(self, name: str, text: str) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _session_for(self, config_path: str) -> session.Session:
        loaded = cfgmod.load_master(config_path)
        return session.Session(
            args=_args(),
            loaded=loaded,
            cfgs=loaded.cfgs,
            stacks=[fake_system_stack(n) for n in loaded.names],
            ensemble=None,
            stop_event=threading.Event(),
            profiler=mock.MagicMock(name="profiler"),
        )

    def _ensemble(self, master_sections: str) -> session.Session:
        master = self._write(
            "master.toml",
            '[ensemble]\nsystems = [{ name = "a", config = "a.toml" }]\n' + master_sections,
        )
        self._write("a.toml", '[ultimate64]\nurl = "u64://192.0.2.1"\n[[scenes]]\ntype = "blank"\n')
        return self._session_for(master)

    def _reloaded_cfg(self, sess: session.Session) -> cfgmod.Config:
        with (
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc,
            mock.patch.object(session, "interstitial_factory"),
        ):
            session.reload_all(sess)
        return sfc.call_args.args[0]

    def test_a_master_playlist_loop_survives_a_reload(self):
        # `loop` defaults to true, so only a master that turns it off can tell
        # an inherited value from a reverted one.
        sess = self._ensemble("[playlist]\nloop = false\n")
        self.assertFalse(sess.cfgs[0].playlist.loop)
        self.assertFalse(self._reloaded_cfg(sess).playlist.loop)

    def test_a_master_color_setting_survives_a_reload(self):
        sess = self._ensemble("[color]\nauto_fit = false\n")
        self.assertFalse(sess.cfgs[0].color.auto_fit)
        self.assertFalse(self._reloaded_cfg(sess).color.auto_fit)

    def test_the_control_plane_reload_keeps_the_master_interstitial(self):
        sess = self._ensemble("[interstitial]\nduration_s = 2.5\n")
        _, factories = session.reload_registries(sess)
        with mock.patch.object(session, "interstitial_factory") as factory:
            factories["a"]()
        self.assertEqual(factory.call_args.args[1].duration_s, 2.5)

    def _teensyrom_staged(self) -> session.Session:
        path = self._write(
            "tr.toml",
            '[hardware]\nbackend = "teensyrom"\n'
            "[video]\nuse_reu_staged = true\n"
            '[[scenes]]\ntype = "blank"\n',
        )
        sess = self._session_for(path)
        sess.stacks[0].api.profile = TEENSYROM_PROFILE
        return sess

    def test_a_teensyrom_reload_keeps_reu_staging_off(self):
        sess = self._teensyrom_staged()
        with self.assertLogs("c64cast", level="WARNING") as logs:
            cfg = self._reloaded_cfg(sess)
        self.assertIs(cfg.video.use_reu_staged, False)
        self.assertIn("use_reu_staged", "\n".join(logs.output))

    def test_a_teensyrom_control_plane_reload_keeps_reu_staging_off(self):
        sess = self._teensyrom_staged()
        loaders, _ = session.reload_registries(sess)
        with (
            mock.patch.object(session.scene_factory, "scenes_from_config", return_value=[]) as sfc,
            self.assertLogs("c64cast", level="WARNING"),
        ):
            loaders["system"]()
        self.assertIs(sfc.call_args.args[0].video.use_reu_staged, False)


if __name__ == "__main__":
    unittest.main()
