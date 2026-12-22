"""Tests for the web console's `/api/*` routes and the host that serves them.

The supervisor's own state machine is covered by tests/test_serve.py; what
these add is the mapping from it onto HTTP — which transition is a 202, which
refusal is a 409, and that a config that can't run is refused *before* any
transition is claimed rather than twenty seconds into a build. The build and
teardown seams stay injected, so nothing here opens a socket to hardware or
sleeps waiting for one.

`EveryApiRouteIsProtectedTest` is the same payoff `test_control_auth.py` takes
on the control plane, extended to the routes that start and stop machines: it
walks the assembled app and asserts everything outside `PUBLIC_PATHS` refuses
an unauthenticated caller, so a route added to `web_api.py` later cannot ship
open by omission.

Not unit-testable here, and left to the `hw-visual-verify` skill: a browser's
own WebSocket handshake carrying the login cookie, preview windows opened and
closed across sessions on the main thread, and a start that actually reaches a
machine."""

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
# pyright: reportOptionalCall=false
from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
import threading
import unicodedata
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import quote

from _fakes import (
    FakeMidiSystem,
    MachineSettingsIsolation,
    fake_system_stack,
    quiet_logging,
    wait_for,
)

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from fastapi.testclient import TestClient

    from starlette.websockets import WebSocketDisconnect

    HAVE_TESTCLIENT = True
except (ImportError, RuntimeError):
    HAVE_TESTCLIENT = False
    TestClient = None  # type: ignore[misc,assignment]
    WebSocketDisconnect = Exception  # type: ignore[misc,assignment]

from c64cast.app import config as cfgmod
from c64cast.app import config_store, console_library, media_store, paths, serve, session
from c64cast.app.serve import SessionState
from c64cast.app.update_state import STALE_AFTER_DAYS, UpdateCheck, write_update_state
from c64cast.app.upgrade import running_python
from c64cast.control import midi_control, midi_learn, midi_profiles, perf_console, web_api
from c64cast.control import screen as screen_mod
from c64cast.control.transport import LiveTuneTracker

TOKEN = "full-token-value"
VIEWER = "viewer-token-value"
AUTH = {"X-C64Cast-Token": TOKEN}
VIEWER_AUTH = {"X-C64Cast-Token": VIEWER}

# A config the loader accepts, so the browser routes exercise the real
# validate-before-write path rather than a patched one.
GIG_TOML = (
    '[audio]\nenabled = false\n\n[color]\ndither = "atkinson"\n\n'
    '[[scenes]]\ntype = "blank"\nduration_s = 5.0\n'
)
# Two scenes of a type that accepts `palette_mode` — a knob whose config home
# is the scene's own block, so a save-back has to reach one and not the other.
# (A `blank` scene has no display mode, and the store refuses a field its type
# does not declare.)
PAIR_TOML = (
    "[audio]\nenabled = false\n\n"
    '[[scenes]]\ntype = "generative"\nsource = "plasma"\ndisplay = "mhires"\nduration_s = 5.0\n\n'
    '[[scenes]]\ntype = "generative"\nsource = "plasma"\ndisplay = "mhires"\nduration_s = 5.0\n'
)
# Same pair, but scene 1 carries its own [scenes.color] override for a
# `_MODE_FIELD_TO_COLOR` field — the fixture for the scene-aware save-back
# tests, where a [color]-homed knob has to land in ONE scene's own block.
PAIR_TOML_ONE_OVERRIDES_COLOR = (
    "[audio]\nenabled = false\n\n"
    '[[scenes]]\ntype = "generative"\nsource = "plasma"\ndisplay = "mhires"\nduration_s = 5.0\n\n'
    '[[scenes]]\ntype = "generative"\nsource = "plasma"\ndisplay = "mhires"\nduration_s = 5.0\n'
    "  [scenes.color]\n  dither_strength = 0.1\n"
)
# Refused by `validate_configs`, not by the TOML parser — audio off so the
# audio check (which runs first) can't be what fails instead.
BAD_TOML = '[audio]\nenabled = false\n\n[color]\ndither = "nonsense"\n'

# `ConfigStore.resolve` skips `.` segments, so this still names the fixture's
# real `gig.toml` while running past `console_library._MAX_REF_BYTES`.
_OVERLONG_GIG_REF = "shows/" + "./" * 300 + "gig.toml"

# JSON may escape a lone surrogate, which decodes to a `str` that UTF-8
# cannot encode.
_LONE_SURROGATE_REF = '{"ref": "shows/\\ud800.toml"}'
_JSON_AUTH = {**AUTH, "content-type": "application/json"}

# A config carrying exactly what `config_serialize.SECRET_FIELDS` names, which
# `ConfigStore.read` hands back verbatim in `text` — the payload behind the
# viewer-token escalation `api_config_read`'s `require_full` closes. CLAUDE.md
# names `./c64cast.toml` as the home of `dma_password` and `config_roots`
# defaults to the launch directory, so this is not a contrived file.
SECRET_TOML = (
    "[audio]\nenabled = false\n\n"
    f'[ultimate64]\ndma_password = "hunter2"\n\n[web]\ntoken = "{TOKEN}"\n\n'
    '[[scenes]]\ntype = "blank"\nduration_s = 5.0\n'
)

# Long enough for a loaded CI box, short enough that a stuck transition fails
# the run rather than hanging it.
WAIT = 5.0

# The store composes a saved config against the machine-settings layer, so a
# developer's own ~/.config/c64cast/settings.toml would otherwise decide what
# these writes put in the file.
_iso = MachineSettingsIsolation()


def setUpModule() -> None:
    _iso.start()


def tearDownModule() -> None:
    _iso.stop()


class _FakeTempo:
    bpm = 120.0
    running = True
    source = "internal"
    beats_per_bar = 4

    def beat_phase_at(self, now: float | None = None) -> float:
        return 0.0

    def bar_phase_at(self, now: float | None = None) -> float:
        return 0.0


class _FakePerf:
    active_slot: int | None = None
    armed_slot: int | None = None
    armed_detail: tuple[int, str, float, float] | None = None

    def clips_info(self) -> list[dict[str, Any]]:
        return []

    def saved_look_slots(self) -> list[int]:
        return []


class _FakeScene:
    def __init__(self, name: str) -> None:
        self.name = name
        self.effects: list[Any] = []
        self.duration_s = 10.0


class _FakeScreenProfile:
    """Just enough profile for the screen routes' capability check."""

    name = "Ultimate 64"

    def __init__(self, streams: bool = True) -> None:
        self.supports_video_stream = streams


class _FakeReceiver:
    """A machine that streams one unchanging frame, so a route test can assert
    a picture came back without a socket or a real C64."""

    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def latest(self) -> Any:
        import numpy as np

        from c64cast.hw.vic_stream import VicFrame

        return VicFrame(np.full((8, 16), 6, dtype=np.uint8), 1, 0.0)


class _FakeApi:
    stats = {"writes": 1}

    def __init__(self, streams: bool = True) -> None:
        self.profile = _FakeScreenProfile(streams)
        self.receiver = _FakeReceiver()

    def format_write_latency(self) -> str:
        return "lat 5ms"

    def open_video_stream(self) -> _FakeReceiver:
        return self.receiver


class _FakePlaylist:
    """JSON-serializable stand-in: the state feed carries the `/perf` payload,
    so a MagicMock playlist would only fail once it reached the encoder."""

    def __init__(self, config_path: str = "") -> None:
        self.tempo = _FakeTempo()
        self.performance = _FakePerf()
        self.current = _FakeScene("demo")
        self.scenes = [self.current]
        self.index = 0
        self.transitioning = False
        self.on_card = False
        self.api = _FakeApi()
        self.pause_event = threading.Event()
        self.resume_event = threading.Event()
        self.skip_event = threading.Event()
        # The real tracker — the save-back route reads and clears it, so a fake
        # would be testing the fake.
        self.live_tracker = LiveTuneTracker()
        self.config_path = config_path
        # The real Playlist always has one; a save-back brings it up to what it
        # just wrote, so None here is "this run was built without a Config".
        self.config: Any = None


def _home_as_tilde(path: Path) -> str:
    """``path`` as a viewer reads it outside every media root. Windows keeps its
    temp directory under home, so a temp path is shown from ``~`` there."""
    home = Path.home()
    return str(Path("~", path.relative_to(home))) if path.is_relative_to(home) else str(path)


def _request(*names: str, config_path: str = "show.toml") -> serve.StartRequest:
    cfgs = [cfgmod.Config() for _ in names]
    for cfg in cfgs:
        cfg.audio.enabled = False
    loaded = cfgmod.LoadResult(
        cfgs=cfgs,
        names=list(names),
        paths=[None] * len(names),
        is_ensemble=len(names) > 1,
        master_control=cfgs[0].control,
        master_midi_control=cfgs[0].midi_control,
    )
    return serve.request_from_configs(
        argparse.Namespace(overwrite=False), loaded, cfgs, config_path=config_path
    )


def _session(req: serve.StartRequest) -> session.Session:
    stacks = []
    for name in req.loaded.names:
        st = fake_system_stack(name)
        st.playlist = _FakePlaylist(config_path=req.config_path)
        stacks.append(st)
    return session.Session(
        args=req.args,
        loaded=req.loaded,
        cfgs=req.cfgs,
        stacks=stacks,
        ensemble=None,
        stop_event=threading.Event(),
        profiler=mock.MagicMock(name="profiler"),
    )


class _Build:
    """Publishes a fake session, optionally waiting on a gate first so a test
    can hold the supervisor in `starting` and drive the routes against it.

    `entered` fires as the build begins. A gated test needs it: the route
    answers as soon as the supervisor flips to `starting`, which is before the
    worker thread has reached the build at all, so `calls` is racing that
    thread until this is set."""

    def __init__(self) -> None:
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        self.calls = 0
        self.error: BaseException | None = None

    def __call__(self, req, generation, publish):
        self.calls += 1
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(WAIT)
        if self.error is not None:
            raise self.error
        sess = _session(req)
        publish(sess)
        return sess


class _Factory:
    """The request factory the routes hold: hands back a request, or raises
    the way a config that doesn't validate would. Records the path it was asked
    for, which is how the start-by-ref tests see what the store resolved."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.calls = 0
        self.paths: list[str | None] = []

    def __call__(self, path: str | None = None) -> serve.StartRequest:
        self.calls += 1
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return _request("a", config_path=path or "show.toml")


@unittest.skipUnless(HAVE_TESTCLIENT, "fastapi.testclient (httpx) not installed")
class WebApiTestCase(unittest.TestCase):
    """Every case below drives the assembled app, so the skip lives here rather
    than on each subclass: `unittest` propagates it, and a class inserted
    between a decorator and the one it was meant for is exactly how this file
    once shipped an unguarded test."""

    def setUp(self) -> None:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.marker = Path(tmp.name) / "run.json"
        self.root = Path(tmp.name).resolve() / "shows"
        self.root.mkdir()
        (self.root / "gig.toml").write_text(GIG_TOML, encoding="utf-8")
        # `include_examples=False`: this fixture is about the routes over one
        # configured root. `ExamplesRouteTest` builds its own store with the
        # packaged examples root left in.
        self.store = config_store.ConfigStore([str(self.root)], include_examples=False)
        self.library = console_library.ConsoleLibrary(Path(tmp.name) / "console.json")
        # An explicit write table rather than the default four asset dirs:
        # several tests here `chdir` to a directory with no `assets/` in it (see
        # SceneStructureRouteTest), and an unset kind would fall back to a
        # default resolved against the process cwd. `video` writes and browses
        # `self.root`, as `MediaBrowserTest` expects; the rest are off so another
        # extension exercises the "not configured" refusal.
        self.media = media_store.MediaStore(
            read_write={"video": str(self.root), "sid": "", "picture": "", "program": ""}
        )
        self.controllers = Path(tmp.name) / "controllers"
        self.midi = FakeMidiSystem()
        for patcher in (
            mock.patch.object(paths, "controllers_dir", return_value=self.controllers),
            mock.patch.object(midi_profiles, "mido", self.midi),
            mock.patch.object(midi_learn, "mido", self.midi),
            mock.patch.object(midi_profiles, "MIDI_AVAILABLE", True),
            mock.patch.object(midi_learn, "MIDI_AVAILABLE", True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.build = _Build()
        self.factory = _Factory()
        self.log_buffer = serve.SessionLogBuffer(capacity=50)
        self.manager = serve.SessionManager(
            build=self.build,
            teardown=lambda sess: None,
            settle_s=0.0,
            reap_period_s=0.01,
            marker_path=self.marker,
            log_buffer=self.log_buffer,
        )
        self.addCleanup(self.manager.close, timeout=WAIT)

    def app(self, **kwargs) -> Any:
        kwargs.setdefault("token", TOKEN)
        kwargs.setdefault("viewer_token", VIEWER)
        kwargs.setdefault("store", self.store)
        kwargs.setdefault("library", self.library)
        kwargs.setdefault("media", self.media)
        return serve.build_daemon_app(
            self.manager, self.factory, log_buffer=self.log_buffer, **kwargs
        )

    def client(self, **kwargs) -> Any:
        return TestClient(self.app(**kwargs))

    def assertReaches(self, state: SessionState, *, generation: int | None = None) -> None:
        self.assertTrue(
            self.manager.wait_for(state, timeout=WAIT, generation=generation),
            f"still {self.manager.state} (generation {self.manager.generation}), wanted {state}",
        )


class SessionLifecycleTest(WebApiTestCase):
    def test_start_is_accepted_and_returns_the_generation(self):
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH)
            self.assertEqual(r.status_code, 202)
            self.assertEqual(r.json()["generation"], 1)
            self.assertReaches(SessionState.RUNNING)

    def test_start_while_starting_is_a_conflict_not_an_implicit_stop(self):
        self.build.gate = threading.Event()
        self.addCleanup(self.build.gate.set)
        with self.client() as c:
            self.assertEqual(c.post("/api/session/start", headers=AUTH).status_code, 202)
            self.assertTrue(self.build.entered.wait(WAIT), "the build never started")
            r = c.post("/api/session/start", headers=AUTH)
            self.assertEqual(r.status_code, 409)
            self.assertIn("starting", r.json()["detail"])
        self.assertEqual(self.build.calls, 1)

    def test_a_config_that_does_not_validate_is_refused_before_any_transition(self):
        self.factory.error = session.SessionConfigError(5)
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH)
            self.assertEqual(r.status_code, 422)
            self.assertIn("exit code 5", r.json()["detail"])
        self.assertEqual(self.manager.state, SessionState.IDLE)
        self.assertEqual(self.build.calls, 0)

    def test_a_config_that_does_not_validate_names_the_reason_in_the_422(self):
        # SessionConfigError's detail is the diagnostic validate_configs already
        # logged, carried here rather than left in the log.
        self.factory.error = session.SessionConfigError(3, "scene outro: no such file")
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"], "scene outro: no such file")

    def test_a_broken_toml_is_refused_with_its_own_message(self):
        self.factory.error = cfgmod.ConfigError("Config file not found: nope.toml")
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH)
        self.assertEqual(r.status_code, 422)
        self.assertIn("nope.toml", r.json()["detail"])

    def test_stop_from_idle_is_not_an_error(self):
        with self.client() as c:
            r = c.post("/api/session/stop", headers=AUTH)
        self.assertEqual(r.status_code, 202)
        self.assertFalse(r.json()["stopping"])

    def test_stop_brings_a_running_session_down(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            r = c.post("/api/session/stop", headers=AUTH)
        self.assertEqual(r.status_code, 202)
        self.assertTrue(r.json()["stopping"])
        self.assertReaches(SessionState.IDLE)

    def test_switch_replaces_the_running_show_with_the_next_generation(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING, generation=1)
            r = c.post("/api/session/switch", headers=AUTH)
            self.assertEqual(r.status_code, 202)
            self.assertEqual(r.json()["generation"], 2)
            self.assertReaches(SessionState.RUNNING, generation=2)
        self.assertEqual(self.build.calls, 2)

    def test_switch_on_a_config_that_does_not_validate_leaves_the_show_alone(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            self.factory.error = session.SessionConfigError(3)
            r = c.post("/api/session/switch", headers=AUTH)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.manager.state, SessionState.RUNNING)

    def test_reload_needs_a_running_session(self):
        with self.client() as c:
            self.assertEqual(c.post("/api/session/reload", headers=AUTH).status_code, 409)
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            self.assertEqual(c.post("/api/session/reload", headers=AUTH).status_code, 200)


class SessionStatusTest(WebApiTestCase):
    def test_idle_status_shape(self):
        with self.client() as c:
            body = c.get("/api/session", headers=AUTH).json()
        self.assertEqual(body["state"], "idle")
        self.assertEqual(body["generation"], 0)
        self.assertEqual(body["systems"], [])
        self.assertIsNone(body["last_error"])
        self.assertEqual(body["role"], "full")
        self.assertIn("log", body)

    def test_running_status_names_its_systems(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            body = c.get("/api/session", headers=AUTH).json()
        self.assertEqual(body["state"], "running")
        self.assertEqual(body["systems"], ["a"])
        self.assertEqual(body["config_path"], "show.toml")

    def test_config_ref_is_none_when_idle(self):
        with self.client() as c:
            body = c.get("/api/session", headers=AUTH).json()
        self.assertIsNone(body["config_ref"])

    def test_config_ref_names_the_config_the_browser_should_preselect(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING)
            body = c.get("/api/session", headers=AUTH).json()
        self.assertEqual(body["config_ref"], "shows/gig.toml")

    def test_config_ref_is_none_for_a_path_outside_any_root(self):
        # `_request`'s default `config_path="show.toml"` is a bare name under no
        # configured root — a quick-playback run looks the same way.
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            body = c.get("/api/session", headers=AUTH).json()
        self.assertIsNone(body["config_ref"])

    def test_the_log_tail_carries_what_a_failed_start_wrote(self):
        self.log_buffer.install()
        self.addCleanup(self.log_buffer.uninstall)
        logger = logging.getLogger("c64cast")
        old_level, old_prop = logger.level, logger.propagate
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        self.addCleanup(
            lambda: (logger.setLevel(old_level), setattr(logger, "propagate", old_prop))
        )
        logger.error("could not reach the machine")
        with self.client() as c:
            body = c.get("/api/session", headers=AUTH).json()
        messages = [row["message"] for row in body["log"]]
        self.assertIn("could not reach the machine", messages)
        self.assertEqual(body["log_seq"], self.log_buffer.seq)


class IntrospectRouteTest(WebApiTestCase):
    def test_introspect_carries_the_metadata_the_schema_drops(self):
        with self.client() as c:
            body = c.get("/api/introspect", headers=AUTH).json()
        sections = {s["name"] for s in body["sections"]}
        self.assertIn("web", sections)
        self.assertIn("ultimate64", sections)
        # `apply` and `applies_to` are exactly why the console reads this
        # instead of the committed JSON Schema, which omits both.
        scene_fields = body["scene_types"][0]["fields"]
        self.assertTrue(all("apply" in f and "applies_to" in f for f in scene_fields))

    def test_a_required_overlay_param_survives_json(self):
        # `REQUIRED` is a sentinel object, not a value json can encode — an
        # overlay with a mandatory parameter is where that shows up.
        with self.client() as c:
            body = c.get("/api/introspect", headers=AUTH).json()
        required = [p for ov in body["overlays"] for p in ov["params"] if p["required"]]
        self.assertTrue(required, "no required overlay param found")
        self.assertTrue(all(p["default"] is None for p in required))


class UpdateRouteTest(WebApiTestCase):
    """`GET /api/update` only ever reads `update_state.py`'s file — never
    queries PyPI itself, which is why there's no test here for an unreachable
    network. `update_check_path` is patched to a tmp path in every case
    below rather than left at its real default, so this never reads a stale
    file this machine's own `--check-for-updates --write-state` left behind."""

    def _get_update(self, check: UpdateCheck) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as d:
            state_path = Path(d) / "update_check.json"
            write_update_state(check, path=state_path)
            with mock.patch.object(paths, "update_check_path", return_value=state_path):
                with self.client() as c:
                    return c.get("/api/update", headers=AUTH).json()

    def test_no_check_recorded_yet(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(paths, "update_check_path", return_value=Path(d) / "nope.json"):
                with self.client() as c:
                    body = c.get("/api/update", headers=AUTH).json()
        self.assertEqual(body["checked"], False)
        self.assertIn("running_version", body)
        # Sent either way: the console carries no copy of the threshold, so a
        # response without it is one whose banner can never fire.
        self.assertEqual(body["stale_after_days"], STALE_AFTER_DAYS)

    def test_reports_the_last_recorded_check(self):
        from c64cast import __version__

        body = self._get_update(
            UpdateCheck(
                checked_at=1700000000.0,
                running_version=__version__,
                latest_version="9999.0.0",
                newer=True,
            )
        )
        self.assertEqual(
            body,
            {
                "checked": True,
                "checked_at": 1700000000.0,
                "running_version": __version__,
                "latest_version": "9999.0.0",
                "newer": True,
                "unanswered_since": None,
                "needs_python": None,
                "running_python": running_python(),
                "stale_after_days": STALE_AFTER_DAYS,
            },
        )

    def test_names_the_python_a_pending_release_needs_when_this_host_lacks_it(self):
        from c64cast import __version__

        body = self._get_update(
            UpdateCheck(
                checked_at=1700000000.0,
                running_version=__version__,
                latest_version="9999.0.0",
                newer=True,
                requires_python=">=99.1",
            )
        )
        self.assertEqual(body["needs_python"], ">=99.1")

    def test_a_silent_host_reports_when_pypi_last_answered(self):
        # The console's staleness reminder is dated from this, not from
        # checked_at: an offline appliance's timer keeps bumping checked_at
        # daily while the answer it holds goes on aging.
        from c64cast import __version__

        body = self._get_update(
            UpdateCheck(
                checked_at=1700000000.0,
                running_version=__version__,
                latest_version="9999.0.0",
                newer=True,
                unanswered_since=1600000000.0,
            )
        )
        self.assertEqual(body["unanswered_since"], 1600000000.0)
        self.assertEqual(body["checked_at"], 1700000000.0)

    def test_a_release_this_install_already_took_is_not_advertised(self):
        # The recorded verdict was true of the version running when the check
        # ran; an upgrade since then must not leave the banner offering a
        # release this install already has.
        from c64cast import __version__

        body = self._get_update(
            UpdateCheck(
                checked_at=1700000000.0,
                running_version="0.0.1",
                latest_version=__version__,
                newer=True,
            )
        )
        self.assertIs(body["newer"], False)
        self.assertEqual(body["running_version"], __version__)

    def test_a_viewer_may_read_it(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(paths, "update_check_path", return_value=Path(d) / "nope.json"):
                with self.client() as c:
                    r = c.get("/api/update", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 200)


class ControlPlaneUnderTheHostTest(WebApiTestCase):
    def test_control_routes_answer_503_until_a_session_exists(self):
        with self.client() as c:
            self.assertEqual(c.get("/status", headers=AUTH).status_code, 503)
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            r = c.get("/status", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["current_scene"], "demo")

    def test_skip_reaches_the_running_playlist(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            self.assertEqual(c.post("/skip", headers=AUTH).status_code, 200)
        sess = self.manager.session
        self.assertTrue(sess.stacks[0].playlist.skip_event.is_set())


class StateFeedTest(WebApiTestCase):
    def test_the_feed_carries_the_perf_payload_plus_the_session(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            with c.websocket_connect("/api/ws", headers=AUTH) as ws:
                frame = ws.receive_json()
        self.assertEqual(frame["session"]["state"], "running")
        self.assertEqual(frame["session"]["systems"], ["a"])
        self.assertEqual(frame["role"], "full")
        self.assertEqual([s["name"] for s in frame["systems"]], ["a"])

    def _capture_the_log(self) -> logging.Logger:
        self.log_buffer.install()
        self.addCleanup(self.log_buffer.uninstall)
        logger = logging.getLogger("c64cast")
        old_level, old_prop = logger.level, logger.propagate
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        self.addCleanup(
            lambda: (logger.setLevel(old_level), setattr(logger, "propagate", old_prop))
        )
        return logger

    def test_log_lines_arrive_once_rather_than_as_a_resent_tail(self):
        logger = self._capture_the_log()
        with self.client() as c:
            with c.websocket_connect("/api/ws", headers=AUTH) as ws:
                ws.receive_json()  # backlog, if any
                logger.info("a line the console should see once")
                seen: list[str] = []
                for _ in range(3):
                    frame = ws.receive_json()
                    seen += [row["message"] for row in frame.get("log", [])]
        self.assertEqual(seen.count("a line the console should see once"), 1)

    def test_every_console_sees_every_log_line(self):
        # The cursor used to be one per route, not one per socket, so a line
        # went to whichever console's push ran first and to no other.
        logger = self._capture_the_log()
        with self.client() as c:
            with c.websocket_connect("/api/ws", headers=AUTH) as a:
                a.receive_json()
                with c.websocket_connect("/api/ws", headers=AUTH) as b:
                    b.receive_json()
                    logger.info("a line for everyone")
                    seen_a: list[str] = []
                    seen_b: list[str] = []
                    for _ in range(3):
                        seen_a += [row["message"] for row in a.receive_json().get("log", [])]
                        seen_b += [row["message"] for row in b.receive_json().get("log", [])]
        self.assertEqual(seen_a.count("a line for everyone"), 1, seen_a)
        self.assertEqual(seen_b.count("a line for everyone"), 1, seen_b)

    def test_a_reloaded_console_is_handed_the_backlog_again(self):
        logger = self._capture_the_log()
        with self.client() as c:
            logger.info("logged before anyone connected")
            with c.websocket_connect("/api/ws", headers=AUTH) as first:
                before = [row["message"] for row in first.receive_json().get("log", [])]
            with c.websocket_connect("/api/ws", headers=AUTH) as second:
                after = [row["message"] for row in second.receive_json().get("log", [])]
        self.assertIn("logged before anyone connected", before)
        self.assertIn("logged before anyone connected", after)

    def test_a_command_frame_drives_the_supervisor(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            with c.websocket_connect("/api/ws", headers=AUTH) as ws:
                ws.receive_json()
                ws.send_json({"session": "stop"})
                self.assertReaches(SessionState.IDLE)

    def test_a_viewer_may_watch_but_not_command(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            with c.websocket_connect("/api/ws", headers=VIEWER_AUTH) as ws:
                self.assertEqual(ws.receive_json()["role"], "viewer")
                ws.send_json({"session": "stop"})
                # Two more frames means the loop consumed the command frame:
                # the push only comes back round after the receive returns.
                ws.receive_json()
                ws.receive_json()
        self.assertEqual(self.manager.state, SessionState.RUNNING)

    def test_viewers_cannot_take_the_operators_console(self):
        # A handshake is a GET, which the viewer token passes, and the cap
        # counted every socket alike.
        one_guest = perf_console.FULL_TOKEN_CONSOLE_RESERVE + 1
        with (
            mock.patch.object(perf_console, "MAX_CONSOLE_SOCKETS", one_guest),
            self.client() as c,
        ):
            with c.websocket_connect("/api/ws", headers=VIEWER_AUTH) as guest:
                guest.receive_json()
                with self.assertRaises(WebSocketDisconnect):
                    with c.websocket_connect("/api/ws", headers=VIEWER_AUTH) as second:
                        second.receive_json()
                with c.websocket_connect("/api/ws", headers=AUTH) as operator:
                    self.assertEqual(operator.receive_json()["role"], "full")

    def test_a_frame_that_is_not_json_does_not_take_the_feed_down(self):
        # The decode happens before the read-only check, so one stray frame — a
        # console build sending a ping, a stale bundle, a `wscat` probe — used to
        # close the console's only channel for session state and log lines.
        with self.client() as c:
            with c.websocket_connect("/api/ws", headers=AUTH) as ws:
                ws.receive_json()
                ws.send_text("not json at all")
                self.assertIn("session", ws.receive_json())
                ws.send_bytes(b"\x00\x01\x02")
                self.assertIn("session", ws.receive_json())
                # Still driving commands afterward, so the loop is intact.
                # `stop` from idle rather than `reload`: a refusal would log,
                # and a test run prints only pass/fail indicators.
                ws.send_json({"session": "stop"})
                self.assertIn("session", ws.receive_json())

    def test_a_command_frame_is_not_lost_to_the_push_cadence(self):
        # `wait_for(receive_json(), timeout=…)` cancelled the receive every cycle,
        # and a frame delivered in the same event-loop turn as the timeout was
        # popped off the queue and then thrown CancelledError — consumed and never
        # acted on. Sent repeatedly to land inside that window.
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            with c.websocket_connect("/api/ws", headers=AUTH) as ws:
                ws.receive_json()
                for _ in range(12):
                    ws.send_json({"session": "stop"})
                self.assertReaches(SessionState.IDLE)


class ConfigBrowserTest(WebApiTestCase):
    """The jail itself is tested in tests/test_config_store.py; what these add
    is that each of its refusals reaches the caller as a distinguishable status
    rather than a 500."""

    def test_the_listing_names_the_roots_and_their_configs(self):
        with self.client() as c:
            body = c.get("/api/configs", headers=AUTH).json()
        self.assertEqual([r["label"] for r in body["roots"]], ["shows"])
        self.assertEqual([f["path"] for f in body["files"]], ["shows/gig.toml"])

    def test_a_viewer_is_shown_no_absolute_config_path(self):
        # The read-only link is handed to a guest, and the paths name the
        # operator's home directory and layout.
        root = str(self.root)
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING)
            for headers, sees_paths in ((VIEWER_AUTH, False), (AUTH, True)):
                with self.subTest(sees_paths=sees_paths):
                    session = c.get("/api/session", headers=headers).json()
                    index = c.get("/api/configs", headers=headers).json()
                    with c.websocket_connect("/api/ws", headers=headers) as ws:
                        frame = ws.receive_json()["session"]
                    shown = [
                        session["config_path"],
                        frame["config_path"],
                        index["roots"][0]["path"],
                    ]
                    self.assertEqual([root in path for path in shown], [sees_paths] * 3, shown)
                    self.assertEqual(session["config_ref"], "shows/gig.toml")

    def _capture_log(self) -> logging.Logger:
        self.log_buffer.install()
        self.addCleanup(self.log_buffer.uninstall)
        logger = logging.getLogger("c64cast")
        old_level, old_prop = logger.level, logger.propagate
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self.addCleanup(
            lambda: (logger.setLevel(old_level), setattr(logger, "propagate", old_prop))
        )
        return logger

    def test_a_viewer_reads_the_log_with_config_roots_as_labels(self):
        self._capture_log()
        cfgmod.load(str(self.root / "gig.toml"))
        root = str(self.root)
        with self.client() as c:
            for headers, sees_paths in ((VIEWER_AUTH, False), (AUTH, True)):
                with self.subTest(sees_paths=sees_paths):
                    tail = c.get("/api/session", headers=headers).json()["log"]
                    with c.websocket_connect("/api/ws", headers=headers) as ws:
                        fed = ws.receive_json()["log"]
                    for lines in (tail, fed):
                        loading = [r["message"] for r in lines if "loading config" in r["message"]]
                        self.assertEqual(len(loading), 1, lines)
                        self.assertEqual(root in loading[0], sees_paths, loading)
                        if not sees_paths:
                            self.assertEqual(
                                loading[0], f"loading config {Path('shows', 'gig.toml')}"
                            )

    def test_a_viewer_reads_the_home_directory_as_a_tilde(self):
        clip = Path.home() / "Movies" / "clip.mp4"
        self._capture_log().error("could not open %s", clip)
        with self.client() as c:
            viewer = c.get("/api/session", headers=VIEWER_AUTH).json()["log"]
            full = c.get("/api/session", headers=AUTH).json()["log"]
        shown = Path("~") / "Movies" / "clip.mp4"
        self.assertIn(f"could not open {shown}", [r["message"] for r in viewer])
        self.assertIn(f"could not open {clip}", [r["message"] for r in full])

    def test_a_viewer_reads_media_paths_relative_to_their_root(self):
        base = Path(tempfile.mkdtemp()).resolve()
        for d in ("media/set", "media2"):
            (base / d).mkdir(parents=True)
        media = media_store.MediaStore(
            read_write={"video": str(base / "media"), "sid": "", "picture": "", "program": ""},
            read_only=[str(base / "media" / "set")],
        )
        opened = [base / "media" / "clip.mp4", base / "media" / "set" / "b.mp4"]
        neighbor = base / "media2" / "c.mp4"
        logger = self._capture_log()
        for path in (*opened, neighbor):
            logger.error("could not open %s", path)
        with self.client(media=media) as c:
            for headers, expected in (
                (VIEWER_AUTH, ["clip.mp4", "b.mp4", _home_as_tilde(neighbor)]),
                (AUTH, [str(p) for p in (*opened, neighbor)]),
            ):
                with self.subTest(viewer=headers is VIEWER_AUTH):
                    tail = c.get("/api/session", headers=headers).json()["log"]
                    with c.websocket_connect("/api/ws", headers=headers) as ws:
                        fed = ws.receive_json()["log"]
                    for lines in (tail, fed):
                        shown = [
                            r["message"].removeprefix("could not open ")
                            for r in lines
                            if r["message"].startswith("could not open ")
                        ]
                        self.assertEqual(shown, expected)

    def test_a_filesystem_root_as_a_root_leaves_a_viewers_log_slashes_alone(self):
        message = "could not open /srv/clip.mp4 from http://example.com/clip.mp4"
        self._capture_log().error(message)
        media = media_store.MediaStore(
            read_write={"video": "", "sid": "", "picture": "", "program": ""},
            read_only=["/"],
        )
        store = config_store.ConfigStore(["/"], include_examples=False)
        with self.client(media=media, store=store) as c:
            tail = c.get("/api/session", headers=VIEWER_AUTH).json()["log"]
            with c.websocket_connect("/api/ws", headers=VIEWER_AUTH) as ws:
                fed = ws.receive_json()["log"]
        for lines in (tail, fed):
            self.assertIn(message, [r["message"] for r in lines])

    def test_a_viewer_reads_a_failed_build_with_the_home_directory_as_a_tilde(self):
        clip = Path.home() / "Movies" / "clip.mp4"
        self.build.error = FileNotFoundError(f"No such file or directory: '{clip}'")
        shown = Path("~") / "Movies" / "clip.mp4"
        with quiet_logging(), self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.ERROR)
            for headers, expected in ((VIEWER_AUTH, shown), (AUTH, clip)):
                with self.subTest(viewer=headers is VIEWER_AUTH):
                    polled = c.get("/api/session", headers=headers).json()
                    with c.websocket_connect("/api/ws", headers=headers) as ws:
                        fed = ws.receive_json()["session"]
                    for status in (polled, fed):
                        self.assertEqual(
                            status["last_error"],
                            f"FileNotFoundError: No such file or directory: '{expected}'",
                        )

    def test_a_viewer_reads_a_failed_build_with_a_media_path_relative_to_its_root(self):
        directory = Path(tempfile.mkdtemp()).resolve()
        media = media_store.MediaStore(
            read_write={"video": str(directory), "sid": "", "picture": "", "program": ""}
        )
        clip = directory / "clip.mp4"
        self.build.error = FileNotFoundError(f"No such file or directory: '{clip}'")
        with quiet_logging(), self.client(media=media) as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.ERROR)
            for headers, expected in ((VIEWER_AUTH, "clip.mp4"), (AUTH, str(clip))):
                with self.subTest(viewer=headers is VIEWER_AUTH):
                    polled = c.get("/api/session", headers=headers).json()
                    with c.websocket_connect("/api/ws", headers=headers) as ws:
                        fed = ws.receive_json()["session"]
                    for status in (polled, fed):
                        self.assertEqual(
                            status["last_error"],
                            f"FileNotFoundError: No such file or directory: '{expected}'",
                        )

    def test_a_read_carries_the_text_and_the_form(self):
        with self.client() as c:
            r = c.get("/api/configs/shows/gig.toml", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["text"], GIG_TOML)
        self.assertTrue(r.json()["form"]["sections"])

    def test_a_ref_that_leaves_its_root_is_forbidden(self):
        # The traversal is percent-encoded because an HTTP client collapses a
        # literal `..` in the URL before it is ever sent — the encoded form is
        # the one that actually reaches the route.
        refs = ("shows/%2e%2e/%2e%2e/etc/passwd.toml", "elsewhere/x.toml", "shows/notes.txt")
        with self.client() as c:
            for ref in refs:
                r = c.get(f"/api/configs/{ref}", headers=AUTH)
                self.assertEqual(r.status_code, 403, f"{ref} was not refused")

    def test_a_missing_config_is_a_404(self):
        with self.client() as c:
            self.assertEqual(c.get("/api/configs/shows/nope.toml", headers=AUTH).status_code, 404)

    def test_a_write_validates_first_and_replaces_the_file(self):
        text = GIG_TOML.replace("atkinson", "ordered")
        with self.client() as c:
            r = c.put("/api/configs/shows/gig.toml", headers=AUTH, json={"text": text})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), text)

    def test_a_write_that_does_not_validate_is_a_422_carrying_the_reason(self):
        with self.client() as c:
            r = c.put(
                "/api/configs/shows/gig.toml",
                headers=AUTH,
                json={"text": BAD_TOML},
            )
        self.assertEqual(r.status_code, 422)
        self.assertIn("dither", r.json()["detail"]["error"])
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_validate_reports_without_touching_the_file(self):
        with self.client() as c:
            r = c.post(
                "/api/configs/shows/gig.toml/validate",
                headers=AUTH,
                json={"text": BAD_TOML},
            )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["ok"])
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_validate_with_no_text_checks_the_file_on_disk(self):
        # An absent "text" key used to validate an empty string and answer
        # about a config nobody submitted — this is the console's pre-flight
        # before a start, so it has to be the file that would actually run.
        with self.client() as c:
            r = c.post("/api/configs/shows/gig.toml/validate", headers=AUTH, json={})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["diagnostics"])
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_a_viewer_may_read_but_not_write(self):
        with self.client() as c:
            self.assertEqual(c.get("/api/configs", headers=VIEWER_AUTH).status_code, 200)
            r = c.put("/api/configs/shows/gig.toml", headers=VIEWER_AUTH, json={"text": GIG_TOML})
        self.assertEqual(r.status_code, 403)

    def test_a_viewer_cannot_read_a_configs_raw_text(self):
        # The escalation this route's `require_full` closes: `store.read` returns
        # the file verbatim, so a read-only link handed to a guest could read
        # `[web] token` out of any config under a root and come back as the host.
        (self.root / "secrets.toml").write_text(SECRET_TOML, encoding="utf-8")
        with self.client() as c:
            r = c.get("/api/configs/shows/secrets.toml", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 403)
        self.assertNotIn(TOKEN, r.text)
        self.assertNotIn("hunter2", r.text)

    def test_the_full_token_still_reads_the_raw_text(self):
        # The other half: gating this must not cost the config editor its own
        # reason to exist.
        (self.root / "secrets.toml").write_text(SECRET_TOML, encoding="utf-8")
        with self.client() as c:
            r = c.get("/api/configs/shows/secrets.toml", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["text"], SECRET_TOML)

    def test_a_viewer_may_still_browse_the_index_and_see_no_secret_in_it(self):
        # Browsing names is what a read-only link is *for*, and the index
        # carries no file contents — so the gate belongs on the single-config
        # read and nowhere wider.
        (self.root / "secrets.toml").write_text(SECRET_TOML, encoding="utf-8")
        with self.client() as c:
            r = c.get("/api/configs", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertIn("shows/secrets.toml", [f["path"] for f in r.json()["files"]])
        self.assertNotIn("hunter2", r.text)

    def test_an_oversized_body_is_refused_by_the_transport_not_the_store(self):
        # `ConfigStore.MAX_BYTES` protects the *file*; it only ever saw a body the
        # host had already buffered whole, so the 413 in `_STORE_STATUS` was the
        # only line of defense and it sat behind the exposure.
        from c64cast.control import auth

        with mock.patch.object(auth, "MAX_BODY_BYTES", 64):
            with self.client() as c:
                r = c.put(
                    "/api/configs/shows/gig.toml", headers=AUTH, content=b'{"text": "' + b"x" * 512
                )
        self.assertEqual(r.status_code, 413)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_a_viewer_cannot_validate(self):
        with self.client() as c:
            r = c.post("/api/configs/shows/gig.toml/validate", headers=VIEWER_AUTH, json={})
        self.assertEqual(r.status_code, 403)


class MediaBrowserTest(WebApiTestCase):
    """`/api/media` — the jail and the listing semantics are covered by
    tests/test_media_store.py; what these add is the route's own mapping onto
    HTTP, same split as `ConfigBrowserTest`."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / "clip.mp4").write_bytes(b"")

    def test_a_listing_names_the_kind_and_its_entries(self):
        with self.client() as c:
            body = c.get("/api/media", headers=AUTH, params={"kind": "video"}).json()
        self.assertEqual(body["kind"], "video")
        # The root here is configured by its absolute path, so a listed spec is
        # that absolute path too — media_store.py builds specs from the root as
        # configured, joining the relative part with "/" on every platform (unlike
        # `str(self.root / "clip.mp4")`, which normalizes to native separators).
        self.assertIn(f"{self.root}/clip.mp4", [e["spec"] for e in body["entries"]])

    def test_an_unknown_kind_is_a_400_not_a_500(self):
        with self.client() as c:
            r = c.get("/api/media", headers=AUTH, params={"kind": "subtitle"})
        self.assertEqual(r.status_code, 400)

    def test_a_viewer_may_browse_it(self):
        with self.client() as c:
            r = c.get("/api/media", headers=VIEWER_AUTH, params={"kind": "video"})
        self.assertEqual(r.status_code, 200)

    def test_a_viewer_sees_each_entry_relative_to_its_root(self):
        (self.root / "set").mkdir()
        (self.root / "set" / "b.mp4").write_bytes(b"")
        with self.client() as c:
            viewer = c.get("/api/media", headers=VIEWER_AUTH, params={"kind": "video"}).json()
            full = c.get("/api/media", headers=AUTH, params={"kind": "video"}).json()
        self.assertEqual(
            sorted(e["spec"] for e in viewer["entries"]), [".", "clip.mp4", "set", "set/b.mp4"]
        )
        self.assertEqual(viewer["roots"], [""])
        self.assertNotIn(str(self.root), json.dumps(viewer))
        self.assertEqual(full["roots"], [str(self.root)])
        self.assertEqual(
            sorted(e["spec"] for e in full["entries"]),
            [str(self.root), f"{self.root}/clip.mp4", f"{self.root}/set", f"{self.root}/set/b.mp4"],
        )

    def test_a_viewers_search_cannot_probe_the_roots_host_path(self):
        def found(headers: dict[str, str], q: str) -> list[str]:
            params = {"kind": "video", "q": q}
            body = c.get("/api/media", headers=headers, params=params).json()
            return [e["spec"] for e in body["entries"]]

        with self.client() as c:
            self.assertEqual(found(VIEWER_AUTH, str(self.root.parent)), [])
            self.assertEqual(found(VIEWER_AUTH, "CLIP"), ["clip.mp4"])
            self.assertIn(f"{self.root}/clip.mp4", found(AUTH, str(self.root.parent)))

    def test_a_viewer_is_not_handed_the_roots_own_directory_name(self):
        # A root configured as `~` would name the operator's account here.
        with self.client() as c:
            viewer = c.get("/api/media", headers=VIEWER_AUTH, params={"kind": "video"}).json()
        self.assertNotIn(self.root.name, json.dumps(viewer))

    def test_a_viewer_reads_a_nested_roots_entry_relative_to_the_root_it_came_from(self):
        (self.root / "set").mkdir()
        (self.root / "set" / "b.mp4").write_bytes(b"")
        media = media_store.MediaStore(
            read_write={"video": str(self.root / "set"), "sid": "", "picture": "", "program": ""},
            read_only=[str(self.root)],
        )
        with self.client(media=media) as c:
            viewer = c.get("/api/media", headers=VIEWER_AUTH, params={"kind": "video"}).json()
            searched = c.get(
                "/api/media", headers=VIEWER_AUTH, params={"kind": "video", "q": "set/"}
            ).json()
        self.assertEqual(
            sorted(e["spec"] for e in viewer["entries"]),
            [".", ".", "b.mp4", "clip.mp4", "set", "set/b.mp4"],
        )
        self.assertEqual([e["spec"] for e in searched["entries"]], ["set/b.mp4"])


class MediaUploadTest(WebApiTestCase):
    """`PUT /api/media/{name}` — the route's own mapping onto HTTP (status
    codes, who may call it); `destination`'s policy and `receive`'s streamed
    commit are covered by tests/test_media_store.py. `setUp`'s write table
    (see `WebApiTestCase.setUp`) writes `video` to `self.root` and turns
    `sid`/`picture`/`program` off outright, which is what makes an
    unconfigured-kind upload here a plain "not this host" refusal rather than
    a real directory it happened to find."""

    def test_a_put_writes_and_answers_the_spec(self):
        with self.client() as c:
            r = c.put("/api/media/clip2.mp4", headers=AUTH, content=b"hello")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["kind"], "video")
        self.assertEqual(body["name"], "clip2.mp4")
        self.assertEqual(body["bytes"], 5)
        self.assertFalse(body["renamed"])
        self.assertEqual(body["spec"], f"{self.root}/clip2.mp4")
        self.assertEqual((self.root / "clip2.mp4").read_bytes(), b"hello")

    def test_a_name_already_taken_is_renamed_not_overwritten(self):
        (self.root / "clip2.mp4").write_bytes(b"original")
        with self.client() as c:
            r = c.put("/api/media/clip2.mp4", headers=AUTH, content=b"new")
        body = r.json()
        self.assertEqual(body["name"], "clip2-2.mp4")
        self.assertTrue(body["renamed"])
        self.assertEqual((self.root / "clip2.mp4").read_bytes(), b"original")
        self.assertEqual((self.root / "clip2-2.mp4").read_bytes(), b"new")

    def test_a_viewer_may_not_upload(self):
        with self.client() as c:
            r = c.put("/api/media/clip2.mp4", headers=VIEWER_AUTH, content=b"hello")
        self.assertEqual(r.status_code, 403)
        self.assertFalse((self.root / "clip2.mp4").exists())

    def test_a_bad_extension_is_a_400(self):
        with self.client() as c:
            r = c.put("/api/media/notes.txt", headers=AUTH, content=b"hello")
        self.assertEqual(r.status_code, 400)

    def test_an_unconfigured_kind_is_a_403(self):
        with self.client() as c:
            r = c.put("/api/media/photo.png", headers=AUTH, content=b"hello")
        self.assertEqual(r.status_code, 403)

    def test_an_oversized_upload_is_a_413(self):
        with mock.patch.object(media_store, "MAX_UPLOAD_BYTES", 4):
            with self.assertLogs("c64cast.app.media_store", level="WARNING"):
                with self.client() as c:
                    r = c.put("/api/media/big.mp4", headers=AUTH, content=b"way too big")
        self.assertEqual(r.status_code, 413)
        self.assertFalse((self.root / "big.mp4").exists())

    def test_a_body_that_ends_early_leaves_no_part_file_and_no_target(self):
        # The client side of a cancel: `request.stream()` raising drives
        # `MediaStore.receive`'s own `except BaseException` branch (covered in
        # tests/test_media_store.py). Nothing lands on disk either way.
        def cut_short():
            yield b"partial"
            raise RuntimeError("client vanished mid-upload")

        with self.assertLogs("c64cast.app.media_store", level="WARNING"):
            with self.client() as c:
                with self.assertRaises(RuntimeError):
                    c.put("/api/media/cut.mp4", headers=AUTH, content=cut_short())
        self.assertFalse((self.root / "cut.mp4").exists())
        self.assertEqual(list(self.root.glob("*.part")), [])


class LibraryRouteTest(WebApiTestCase):
    """`/api/library*` — favorites and recents."""

    def test_library_starts_empty(self):
        with self.client() as c:
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual(body, {"favorites": [], "recents": []})

    def test_favoriting_a_ref_is_reflected_back(self):
        with self.client() as c:
            r = c.post(
                "/api/library/favorites", headers=AUTH, json={"ref": "shows/gig.toml", "on": True}
            )
            self.assertEqual(r.json()["favorites"], ["shows/gig.toml"])
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual(body["favorites"], ["shows/gig.toml"])

    def test_unfavoriting_removes_it(self):
        with self.client() as c:
            c.post(
                "/api/library/favorites", headers=AUTH, json={"ref": "shows/gig.toml", "on": True}
            )
            r = c.post(
                "/api/library/favorites", headers=AUTH, json={"ref": "shows/gig.toml", "on": False}
            )
        self.assertEqual(r.json()["favorites"], [])

    def test_a_favorite_needs_a_ref(self):
        with self.client() as c:
            r = c.post("/api/library/favorites", headers=AUTH, json={"on": True})
        self.assertEqual(r.status_code, 400)

    def test_a_favorite_past_the_cap_is_a_conflict_not_a_server_error(self):
        with mock.patch.object(console_library, "MAX_FAVORITES", 1), self.client() as c:
            c.post("/api/library/favorites", headers=AUTH, json={"ref": "shows/a.toml"})
            r = c.post("/api/library/favorites", headers=AUTH, json={"ref": "shows/b.toml"})
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(body["favorites"], ["shows/a.toml"])

    def test_a_favorite_ref_over_the_byte_cap_is_refused(self):
        with self.client() as c:
            r = c.post("/api/library/favorites", headers=AUTH, json={"ref": _OVERLONG_GIG_REF})
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual(r.status_code, 400)
        self.assertEqual(body["favorites"], [])

    def test_a_favorite_ref_that_is_not_utf8_is_refused(self):
        with self.client() as c:
            r = c.post("/api/library/favorites", headers=_JSON_AUTH, content=_LONE_SURROGATE_REF)
        self.assertEqual(r.status_code, 400)

    def test_starting_a_ref_that_is_not_utf8_is_refused(self):
        body = _LONE_SURROGATE_REF.replace('"ref"', '"config"')
        with self.client() as c:
            r = c.post("/api/session/start", headers=_JSON_AUTH, content=body)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.manager.state, SessionState.IDLE)

    def test_starting_an_overlong_ref_is_refused_before_the_show_starts(self):
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH, json={"config": _OVERLONG_GIG_REF})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.manager.state, SessionState.IDLE)
        self.assertEqual(self.factory.calls, 0)

    def test_switching_to_an_overlong_ref_is_refused_before_the_switch(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING, generation=1)
            r = c.post("/api/session/switch", headers=AUTH, json={"config": _OVERLONG_GIG_REF})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.manager.generation, 1)

    def test_a_socket_start_of_an_overlong_ref_is_refused_before_the_show_starts(self):
        with (
            self.assertLogs("c64cast.control.web_api", logging.WARNING) as logs,
            self.client() as c,
            c.websocket_connect("/api/ws", headers=AUTH) as ws,
        ):
            ws.receive_json()
            ws.send_json({"session": "start", "config": _OVERLONG_GIG_REF})
            ws.receive_json()
            ws.receive_json()
        self.assertIn("start refused", "\n".join(logs.output))
        self.assertEqual(self.manager.state, SessionState.IDLE)
        self.assertEqual(self.factory.calls, 0)

    def test_starting_a_named_config_records_a_recent(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING)
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual([r["ref"] for r in body["recents"]], ["shows/gig.toml"])

    def test_starting_with_no_config_records_nothing(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING)
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual(body["recents"], [])

    def test_switching_to_a_named_config_records_a_recent_too(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING, generation=1)
            c.post("/api/session/switch", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING, generation=2)
            body = c.get("/api/library", headers=AUTH).json()
        self.assertEqual([r["ref"] for r in body["recents"]], ["shows/gig.toml"])

    def test_a_viewer_may_read_the_library_but_not_favorite(self):
        with self.client() as c:
            self.assertEqual(c.get("/api/library", headers=VIEWER_AUTH).status_code, 200)
            r = c.post(
                "/api/library/favorites", headers=VIEWER_AUTH, json={"ref": "shows/gig.toml"}
            )
        self.assertEqual(r.status_code, 403)


class ConfigCreateDeleteRouteTest(WebApiTestCase):
    """`POST /api/configs` (create) and `DELETE /api/configs/{ref}`."""

    def test_a_blank_config_is_created(self):
        with self.client() as c:
            r = c.post("/api/configs", headers=AUTH, json={"path": "shows/new.toml"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue((self.root / "new.toml").exists())

    def test_creating_needs_a_path(self):
        with self.client() as c:
            r = c.post("/api/configs", headers=AUTH, json={})
        self.assertEqual(r.status_code, 400)

    def test_duplicating_an_existing_config(self):
        with self.client() as c:
            r = c.post(
                "/api/configs",
                headers=AUTH,
                json={"path": "shows/copy.toml", "copy_of": "shows/gig.toml"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual((self.root / "copy.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_creating_over_an_existing_file_is_a_403(self):
        with self.client() as c:
            r = c.post("/api/configs", headers=AUTH, json={"path": "shows/gig.toml"})
        self.assertEqual(r.status_code, 403)

    def test_a_viewer_cannot_create(self):
        with self.client() as c:
            r = c.post("/api/configs", headers=VIEWER_AUTH, json={"path": "shows/new.toml"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse((self.root / "new.toml").exists())

    def test_delete_removes_the_file(self):
        with self.client() as c:
            r = c.delete("/api/configs/shows/gig.toml", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertFalse((self.root / "gig.toml").exists())

    def test_deleting_the_running_config_is_refused(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING)
            r = c.delete("/api/configs/shows/gig.toml", headers=AUTH)
        self.assertEqual(r.status_code, 409)
        self.assertTrue((self.root / "gig.toml").exists())

    def test_deleting_the_running_config_by_another_spelling_is_refused(self):
        for spelling in ("shows//gig.toml", "shows%5Cgig.toml"):
            with self.subTest(spelling=spelling), self.client() as c:
                (self.root / "gig.toml").write_text(GIG_TOML, encoding="utf-8")
                c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
                self.assertReaches(SessionState.RUNNING)
                r = c.delete(f"/api/configs/{spelling}", headers=AUTH)
                c.post("/api/session/stop", headers=AUTH)
                self.assertReaches(SessionState.IDLE)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertTrue((self.root / "gig.toml").exists())

    def test_deleting_the_running_config_through_a_filesystem_alias_is_refused(self):
        nfc = unicodedata.normalize("NFC", "café.toml")
        nfd = unicodedata.normalize("NFD", "café.toml")
        for running, alias in (("gig.toml", "GIG.toml"), (nfc, nfd), ("gig.toml", "link.toml")):
            with self.subTest(alias=alias):
                (self.root / running).write_text(GIG_TOML, encoding="utf-8")
                if alias == "link.toml" and not (self.root / alias).is_symlink():
                    try:
                        (self.root / alias).symlink_to(self.root / running)
                    except OSError as e:
                        self.skipTest(f"no symlinks here: {e}")
                if not (self.root / alias).exists():
                    self.skipTest(f"this filesystem keeps {alias!r} apart from {running!r}")
                with self.client() as c:
                    c.post("/api/session/start", headers=AUTH, json={"config": f"shows/{running}"})
                    self.assertReaches(SessionState.RUNNING)
                    r = c.delete(f"/api/configs/shows/{quote(alias)}", headers=AUTH)
                    c.post("/api/session/stop", headers=AUTH)
                    self.assertReaches(SessionState.IDLE)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertTrue((self.root / running).exists())

    def test_deleting_a_config_that_is_not_there_while_a_show_runs_is_a_404(self):
        for ref in ("shows/nope.toml", "shows/gig.toml/nope.toml"):
            with self.subTest(ref=ref), self.client() as c:
                c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
                self.assertReaches(SessionState.RUNNING)
                r = c.delete(f"/api/configs/{ref}", headers=AUTH)
                c.post("/api/session/stop", headers=AUTH)
                self.assertReaches(SessionState.IDLE)
                self.assertEqual(r.status_code, 404, r.text)

    def test_deleting_a_stopped_configs_former_config_is_allowed(self):
        # status().config_path keeps naming the last-started config after a stop,
        # so the browser has something to preselect at idle; the delete route must
        # not read that leftover pointer as an active session.
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
            self.assertReaches(SessionState.RUNNING)
            c.post("/api/session/stop", headers=AUTH)
            self.assertReaches(SessionState.IDLE)
            still_named = c.get("/api/session", headers=AUTH).json()["config_path"]
            self.assertTrue(still_named.endswith("gig.toml"), still_named)
            r = c.delete("/api/configs/shows/gig.toml", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertFalse((self.root / "gig.toml").exists())

    def test_deleting_a_missing_config_is_a_404(self):
        with self.client() as c:
            r = c.delete("/api/configs/shows/nope.toml", headers=AUTH)
        self.assertEqual(r.status_code, 404)

    def test_a_viewer_cannot_delete(self):
        with self.client() as c:
            r = c.delete("/api/configs/shows/gig.toml", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 403)
        self.assertTrue((self.root / "gig.toml").exists())


class ExamplesRouteTest(WebApiTestCase):
    """The packaged examples root, over HTTP: listed, readable, and refused on
    every write route the jail itself already refuses (tests/test_config_store.py
    covers the store's own logic; this is the route-level status mapping)."""

    def app(self, **kwargs) -> Any:
        kwargs.setdefault(
            "store", config_store.ConfigStore([str(self.root)], include_examples=True)
        )
        return super().app(**kwargs)

    def _example_ref(self, c) -> str:
        body = c.get("/api/configs", headers=AUTH).json()
        return next(f["path"] for f in body["files"] if f["root"] == "examples")

    def test_examples_are_listed_and_readable(self):
        with self.client() as c:
            ref = self._example_ref(c)
            r = c.get(f"/api/configs/{ref}", headers=AUTH)
        self.assertEqual(r.status_code, 200)

    def test_writing_to_an_example_is_forbidden(self):
        with self.client() as c:
            ref = self._example_ref(c)
            r = c.put(f"/api/configs/{ref}", headers=AUTH, json={"text": GIG_TOML})
        self.assertEqual(r.status_code, 403)

    def test_deleting_an_example_is_forbidden(self):
        with self.client() as c:
            ref = self._example_ref(c)
            r = c.delete(f"/api/configs/{ref}", headers=AUTH)
        self.assertEqual(r.status_code, 403)

    def test_creating_a_config_by_copying_an_example_works(self):
        # Some packaged examples need [audio].enabled for their own feature (mic
        # capture, a soundtrack) whether or not this host has the `mic` extra —
        # irrelevant to a verbatim copy, so stand in for it.
        with mock.patch("c64cast.app.session.AUDIO_AVAILABLE", True):
            with self.client() as c:
                ref = self._example_ref(c)
                r = c.post(
                    "/api/configs",
                    headers=AUTH,
                    json={"path": "shows/from_example.toml", "copy_of": ref},
                )
        self.assertEqual(r.status_code, 200)
        self.assertTrue((self.root / "from_example.toml").exists())


class ConfigFormSaveTest(WebApiTestCase):
    """`PATCH` — the generated form's save. The edit semantics live in
    tests/test_config_store.py; these are the route's own answers."""

    def _patch(self, c, edits, *, headers=AUTH):
        return c.patch("/api/configs/shows/gig.toml", headers=headers, json={"edits": edits})

    def test_a_field_edit_is_composed_into_the_file_by_the_server(self):
        with self.client() as c:
            r = self._patch(c, [{"section": "color", "field": "dither", "value": "ordered"}])
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn('dither = "ordered"', body["text"])
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), body["text"])

    def test_an_edit_that_breaks_the_config_is_a_422_and_the_file_stands(self):
        with self.client() as c:
            r = self._patch(c, [{"section": "color", "field": "dither", "value": "nonsense"}])
        self.assertEqual(r.status_code, 422)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_an_edit_naming_something_that_is_not_a_field_is_a_400(self):
        with self.client() as c:
            r = self._patch(c, [{"section": "color", "field": "nope", "value": 1}])
        self.assertEqual(r.status_code, 400)

    def test_a_patch_with_no_edits_list_is_a_400(self):
        with self.client() as c:
            r = c.patch("/api/configs/shows/gig.toml", headers=AUTH, json={"text": GIG_TOML})
        self.assertEqual(r.status_code, 400)

    def test_a_ref_that_leaves_its_root_is_forbidden_here_too(self):
        with self.client() as c:
            r = c.patch(
                "/api/configs/shows/%2e%2e/%2e%2e/etc/passwd.toml",
                headers=AUTH,
                json={"edits": []},
            )
        self.assertEqual(r.status_code, 403)

    def test_a_viewer_cannot_save_the_form(self):
        with self.client() as c:
            r = self._patch(
                c,
                [{"section": "color", "field": "dither", "value": "ordered"}],
                headers=VIEWER_AUTH,
            )
        self.assertEqual(r.status_code, 403)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)


class SceneStructureRouteTest(WebApiTestCase):
    """Adding and removing scenes. The semantics live in
    tests/test_config_store.py; these are the route's own answers, and the one
    thing only a route can get wrong — `/scenes` being swallowed by the
    catch-all `{ref:path}` that sits beside it.

    Runs from a directory with no `assets/` in it for the same reason its
    counterpart in tests/test_config_store.py does: a new video scene names no
    file, and the project's own populated `assets/videos` under the working
    directory is what makes this pass on a developer's machine and nowhere
    else."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root.parent)

    def test_a_scene_is_added_and_the_file_is_written(self):
        with self.client() as c:
            r = c.post("/api/configs/shows/gig.toml/scenes", headers=AUTH, json={"type": "video"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scene"]["added"], 1)
        self.assertIn('type = "video"', (self.root / "gig.toml").read_text(encoding="utf-8"))

    def test_a_scene_is_copied(self):
        with self.client() as c:
            r = c.post(
                "/api/configs/shows/gig.toml/scenes", headers=AUTH, json={"copy": 0, "after": 0}
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scene"]["copied_from"], 0)

    def test_a_scene_is_removed(self):
        with self.client() as c:
            c.post("/api/configs/shows/gig.toml/scenes", headers=AUTH, json={"type": "video"})
            r = c.delete("/api/configs/shows/gig.toml/scenes/0", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scene"]["removed"], 0)

    def test_removing_the_only_scene_is_a_400_not_a_broken_config(self):
        with self.client() as c:
            r = c.delete("/api/configs/shows/gig.toml/scenes/0", headers=AUTH)
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_a_scene_is_moved(self):
        with self.client() as c:
            c.post("/api/configs/shows/gig.toml/scenes", headers=AUTH, json={"type": "video"})
            r = c.patch("/api/configs/shows/gig.toml/scenes/1", headers=AUTH, json={"to": 0})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["scene"], {"moved": 1, "to": 0, "type": "video", "name": None})
        text = (self.root / "gig.toml").read_text(encoding="utf-8")
        self.assertLess(text.index('type = "video"'), text.index('type = "blank"'))

    def test_the_move_route_is_not_swallowed_by_the_field_patch_route(self):
        # `{ref:path}` is greedy: the move route has to be registered before
        # the bare field-patch PATCH, or this would be read as a request to
        # patch a file named "…/scenes/0" and 400 for a missing "edits" list.
        with self.client() as c:
            r = c.patch("/api/configs/shows/gig.toml/scenes/0", headers=AUTH, json={"to": 0})
        self.assertEqual(r.status_code, 200)
        self.assertIn("moved", r.json()["scene"])

    def test_a_move_with_no_to_index_is_a_400(self):
        with self.client() as c:
            r = c.patch("/api/configs/shows/gig.toml/scenes/0", headers=AUTH, json={})
        self.assertEqual(r.status_code, 400)

    def test_a_to_index_that_is_not_an_index_is_a_400(self):
        # `true` is an `int` in Python and would otherwise read as scene 1.
        with self.client() as c:
            r = c.patch("/api/configs/shows/gig.toml/scenes/0", headers=AUTH, json={"to": True})
        self.assertEqual(r.status_code, 400)

    def test_moving_an_out_of_range_index_is_a_400_not_a_broken_config(self):
        with self.client() as c:
            r = c.patch("/api/configs/shows/gig.toml/scenes/5", headers=AUTH, json={"to": 0})
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_a_copy_index_that_is_not_an_index_is_a_400(self):
        # `true` is an `int` in Python and would otherwise read as scene 1.
        with self.client() as c:
            r = c.post("/api/configs/shows/gig.toml/scenes", headers=AUTH, json={"copy": True})
        self.assertEqual(r.status_code, 400)

    def test_a_viewer_can_change_neither(self):
        with self.client() as c:
            add = c.post(
                "/api/configs/shows/gig.toml/scenes", headers=VIEWER_AUTH, json={"type": "video"}
            )
            drop = c.delete("/api/configs/shows/gig.toml/scenes/0", headers=VIEWER_AUTH)
            move = c.patch(
                "/api/configs/shows/gig.toml/scenes/0", headers=VIEWER_AUTH, json={"to": 0}
            )
        self.assertEqual(add.status_code, 403)
        self.assertEqual(drop.status_code, 403)
        self.assertEqual(move.status_code, 403)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)


class ScreenRouteTest(WebApiTestCase):
    """The C64's screen. All three routes are GETs so the read-only role can
    watch; the stream's own lifetime is tested in tests/test_screen.py."""

    def _api(self) -> Any:
        sess = self.manager.session
        assert sess is not None
        return sess.stacks[0].playlist.api

    def _running(self, c) -> None:
        c.post("/api/session/start", headers=AUTH)
        self.assertReaches(SessionState.RUNNING)

    def test_nothing_running_answers_a_501_rather_than_a_blank_picture(self):
        with self.client() as c:
            r = c.get("/api/screen.png", headers=AUTH)
        self.assertEqual(r.status_code, 501)
        self.assertIn("nothing is running", r.json()["detail"])

    def test_availability_starts_nothing(self):
        with self.client() as c:
            self._running(c)
            r = c.get("/api/screen", headers=AUTH)
            self.assertEqual(r.json()["systems"], {"a": True})
            self.assertEqual(self._api().receiver.started, 0)

    def test_a_still_comes_back_as_a_png(self):
        with self.client() as c:
            self._running(c)
            r = c.get("/api/screen.png", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertEqual(r.content[:8], b"\x89PNG\r\n\x1a\n")
        # A still is a *now*; a cached one would show the screen from before
        # the change that was made to look at it.
        self.assertEqual(r.headers["cache-control"], "no-store")

    def test_a_machine_without_a_vic_of_its_own_says_which(self):
        with self.client() as c:
            self._running(c)
            self._api().profile.supports_video_stream = False
            r = c.get("/api/screen.png", headers=AUTH)
        self.assertEqual(r.status_code, 501)
        self.assertIn("no video stream of its own", r.json()["detail"])
        self.assertEqual(c.get("/api/screen", headers=AUTH).json()["systems"], {"a": False})

    def test_a_viewer_may_watch(self):
        # The point of a read-only link is seeing the show. A GET with a side
        # effect is the accepted trade: it changes nothing about what the C64 does.
        with self.client() as c:
            self._running(c)
            r = c.get("/api/screen.png", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 200)

    def test_the_stream_stops_when_the_host_stops_serving(self):
        # A still leaves the receiver lingering for the reload that may follow,
        # and nothing sweeps a host that is going down — so the machine would
        # go on sending until its own watchdog expired.
        with self.client() as c:
            self._running(c)
            c.get("/api/screen.png", headers=AUTH)
            receiver = self._api().receiver
            self.assertEqual((receiver.started, receiver.stopped), (1, 0))
        self.assertEqual(receiver.stopped, 1)

    def test_the_off_switch_is_answered_rather_than_unrouted(self):
        # A console asking a host with the picture turned off should hear that,
        # not a 404 it would read as an older host.
        with self.client(screen_fps=0.0) as c:
            self._running(c)
            self.assertEqual(c.get("/api/screen", headers=AUTH).json(), {"systems": {}, "fps": 0.0})
            r = c.get("/api/screen.png", headers=AUTH)
        self.assertEqual(r.status_code, 501)
        self.assertIn("turned off", r.json()["detail"])

    def test_the_stream_route_refuses_before_it_opens_anything(self):
        # The 501 checks above go through the same helper the stream route uses;
        # this proves the *stream* route consults it rather than answering 200 and
        # failing inside the body, where a browser sees a broken image and no reason.
        with self.client() as c:
            r = c.get("/api/screen/stream", headers=AUTH)
        self.assertEqual(r.status_code, 501)

    def _stream_pool(self):
        """A pool of this test's own — `_until_gone` refuses the default
        executor by contract (see its docstring)."""
        from concurrent.futures import ThreadPoolExecutor

        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        return pool

    def test_the_streaming_adapter_stops_when_the_client_goes(self):
        """`_until_gone` is where a departed client is noticed, and it cannot be
        driven through TestClient — its transport never delivers the ASGI
        `http.disconnect` that a real server sends, so a route-level test of
        this would hang rather than fail. Driven directly instead."""
        import asyncio

        pool = self._stream_pool()

        parts: list[bytes] = []

        def source():
            for i in range(1000):
                yield f"part{i}".encode()

        class _Gone:
            def __init__(self) -> None:
                self.asked = 0

            async def is_disconnected(self) -> bool:
                self.asked += 1
                return self.asked > 3

        async def drive() -> None:
            request = _Gone()
            async for part in web_api._until_gone(source(), request, pool):
                parts.append(part)

        asyncio.run(drive())
        # Three checks passed and yielded three parts; the fourth detected the
        # disconnect. The response's ScreenFeed.release task owns the stream.
        self.assertEqual(parts, [b"part0", b"part1", b"part2"])

    def test_the_streaming_adapter_stops_when_the_source_runs_out(self):
        import asyncio

        pool = self._stream_pool()

        def source():
            yield b"first"
            yield b"last"

        class _Here:
            async def is_disconnected(self) -> bool:
                return False

        async def drive() -> list[bytes]:
            return [part async for part in web_api._until_gone(source(), _Here(), pool)]

        self.assertEqual(asyncio.run(drive()), [b"first", b"last"])

    def test_the_streaming_adapter_leaves_the_generator_open(self):
        """`_until_gone` closing the generator is the bug it was corrected for:
        a real disconnect cancels it while the worker thread is inside `next()`,
        and closing a running generator raises `ValueError: generator already
        executing`. The test holds its own reference so the collector cannot
        answer the question instead."""
        import asyncio
        import inspect

        pool = self._stream_pool()

        def source():
            while True:
                yield b"part"

        frames = source()

        class _Gone:
            def __init__(self) -> None:
                self.asked = 0

            async def is_disconnected(self) -> bool:
                self.asked += 1
                return self.asked > 1

        async def drive() -> None:
            async for _ in web_api._until_gone(frames, _Gone(), pool):
                pass

        asyncio.run(drive())
        self.assertEqual(inspect.getgeneratorstate(frames), "GEN_SUSPENDED")

    def test_the_response_gives_the_stream_and_the_slot_back_when_it_ends(self):
        """The other half of that: something *else* has to do the releasing,
        and it is the response's `BackgroundTask`, which Starlette runs once
        the body is done however it ended. Drop it and the watcher count never
        falls — the machine goes on sending 2.6 MB/s to nobody — and the
        watcher slot it claimed is gone for the life of the host.

        TestClient buffers a whole response, so the endless real body can only
        hang it; a stand-in that ends after one part is what a body reaching
        its end looks like from the response's side. The linger and the sweep
        period are shortened because the receiver being retired is the
        observable that says the watch came back.
        """
        import time

        def one_part(read, *, fps):
            yield screen_mod.png_part(read())

        real_slots = web_api.StreamSlots

        def capture_slots(limit):
            # The host never shuts this pool down — it lives as long as the
            # process does — so a test that puts a worker in it has to.
            slots = real_slots(limit)
            self.addCleanup(slots.pool.shutdown)
            return slots

        with (
            mock.patch.object(web_api, "MAX_SCREEN_WATCHERS", 1),
            mock.patch.object(web_api, "StreamSlots", capture_slots),
        ):
            app = self.app()
        with (
            mock.patch.object(screen_mod, "LINGER_S", 0.05),
            mock.patch.object(screen_mod, "_SWEEP_EVERY_S", 0.02),
            mock.patch.object(web_api, "multipart_frames", one_part),
            TestClient(app) as c,
        ):
            self._running(c)
            first = c.get("/api/screen/stream", headers=AUTH)
            self.assertEqual(first.status_code, 200)
            self.assertIn(b"\x89PNG", first.content)

            receiver = self._api().receiver
            deadline = time.monotonic() + WAIT
            while receiver.stopped == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(
                (receiver.started, receiver.stopped),
                (1, 1),
                "the machine kept streaming after the response ended",
            )

            # And the slot came back, so the next watcher is served rather
            # than refused with the 503 a host at its limit answers.
            self.assertEqual(c.get("/api/screen/stream", headers=AUTH).status_code, 200)

    def _one_viewer_stream_app(self) -> tuple[Any, web_api.StreamSlots]:
        real_slots = web_api.StreamSlots
        made: list[web_api.StreamSlots] = []

        def capture_slots(limit):
            slots = real_slots(limit)
            self.addCleanup(slots.pool.shutdown)
            made.append(slots)
            return slots

        with (
            mock.patch.object(
                web_api, "MAX_SCREEN_WATCHERS", web_api.FULL_TOKEN_SCREEN_RESERVE + 1
            ),
            mock.patch.object(web_api, "StreamSlots", capture_slots),
        ):
            app = self.app()
        return app, made[0]

    @staticmethod
    def _one_part(read, *, fps):
        yield screen_mod.png_part(read())

    def test_viewers_cannot_take_the_operators_last_stream(self):
        app, slots = self._one_viewer_stream_app()
        with mock.patch.object(web_api, "multipart_frames", self._one_part), TestClient(app) as c:
            self._running(c)
            # A viewer's stream still open, which TestClient cannot hold.
            self.assertTrue(slots.claim(viewer=True))
            viewer = c.get("/api/screen/stream", headers=VIEWER_AUTH)
            operator = c.get("/api/screen/stream", headers=AUTH)
        self.assertEqual(viewer.status_code, 503)
        self.assertEqual(operator.status_code, 200)

    def test_a_finished_viewer_stream_gives_back_a_viewer_slot(self):
        # Given back as a full slot, the viewer count never falls, and after
        # `MAX_SCREEN_WATCHERS - FULL_TOKEN_SCREEN_RESERVE` streams no viewer
        # can ever watch again.
        app, _slots = self._one_viewer_stream_app()
        with mock.patch.object(web_api, "multipart_frames", self._one_part), TestClient(app) as c:
            self._running(c)
            first = c.get("/api/screen/stream", headers=VIEWER_AUTH)
            second = c.get("/api/screen/stream", headers=VIEWER_AUTH)
        self.assertEqual((first.status_code, second.status_code), (200, 200))

    def test_a_viewer_stream_that_fails_to_open_gives_back_a_viewer_slot(self):
        app, slots = self._one_viewer_stream_app()
        with TestClient(app) as c:
            self._running(c)
            for failure in (screen_mod.ScreenUnavailable("no VIC"), RuntimeError("boom")):
                with (
                    self.subTest(failure=type(failure).__name__),
                    mock.patch.object(screen_mod.ScreenFeed, "acquire", side_effect=failure),
                ):
                    if not isinstance(failure, screen_mod.ScreenUnavailable):
                        with self.assertRaises(RuntimeError):
                            c.get("/api/screen/stream", headers=VIEWER_AUTH)
                    else:
                        r = c.get("/api/screen/stream", headers=VIEWER_AUTH)
                        self.assertEqual(r.status_code, 501)
                    self.assertTrue(slots.claim(viewer=True))
                    slots.release(viewer=True)


class StreamSlotsTest(unittest.TestCase):
    """The screen stream's concurrency bound, driven directly.

    Same reason `_until_gone` is: TestClient's transport cannot hold a live
    `multipart/x-mixed-replace` response open, so the route-level version of
    this test can only hang. What matters is the accounting — a GET reaches
    this route with a read-only token, and each open stream holds a worker
    thread across the fps sleep, so unbounded concurrency starved the default
    executor that uploads and every sync route share."""

    def _slots(self, limit: int) -> Any:
        slots = web_api.StreamSlots(limit)
        self.addCleanup(slots.pool.shutdown)
        return slots

    def test_the_pool_is_no_wider_than_the_cap(self):
        # One thread per watcher, because one watcher holds one thread.
        slots = self._slots(3)
        self.assertEqual(slots.limit, 3)
        self.assertEqual(slots.pool._max_workers, 3)

    def test_claims_are_refused_past_the_limit_rather_than_queued(self):
        slots = self._slots(2)
        self.assertTrue(slots.claim())
        self.assertTrue(slots.claim())
        self.assertFalse(slots.claim())

    def test_a_released_slot_comes_back(self):
        slots = self._slots(1)
        self.assertTrue(slots.claim())
        self.assertFalse(slots.claim())
        slots.release()
        self.assertTrue(slots.claim())

    def test_releasing_more_than_was_claimed_is_a_bug_that_shows(self):
        # A double release from the response's background task raises here
        # rather than silently widening the cap.
        slots = self._slots(1)
        with self.assertRaises(ValueError):
            slots.release()
        self.assertTrue(slots.claim())
        with self.assertRaises(ValueError):
            slots.release(viewer=True)

    def test_viewers_take_every_stream_but_the_full_tokens_reserve(self):
        reserve = web_api.FULL_TOKEN_SCREEN_RESERVE
        slots = self._slots(reserve + 3)
        self.assertEqual([slots.claim(viewer=True) for _ in range(4)], [True, True, True, False])
        self.assertEqual([slots.claim() for _ in range(reserve)], [True] * reserve)
        self.assertFalse(slots.claim())
        slots.release(viewer=True)
        self.assertTrue(slots.claim(viewer=True))

    def test_a_pool_no_bigger_than_the_reserve_admits_no_viewer(self):
        slots = self._slots(web_api.FULL_TOKEN_SCREEN_RESERVE)
        self.assertFalse(slots.claim(viewer=True))
        self.assertTrue(slots.claim())


class ViewerLinkRouteTest(WebApiTestCase):
    """`POST /api/viewer-link` — the read-only link to hand somebody.

    A `POST` for a reason worth a test: the gate lets a viewer token through
    every `GET`, so a read-only guest could otherwise fetch the link that made
    them one."""

    def _cred(self):
        from c64cast.control.auth import ViewerCredential

        return ViewerCredential(VIEWER)

    def test_it_answers_an_origin_relative_login_path(self):
        with self.client(viewer_token=self._cred()) as c:
            r = c.post("/api/viewer-link", headers=AUTH)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["token"], VIEWER)
        self.assertFalse(body["minted"])
        # A path, not a URL: the host may be bound to 0.0.0.0 and cannot know
        # which of its addresses the browser asking actually reached it on.
        self.assertTrue(body["path"].startswith("/api/login?token="))
        self.assertNotIn("http", body["path"])

    def test_the_first_ask_mints_one(self):
        cred = self._cred_empty()
        with self.client(viewer_token=cred) as c:
            first = c.post("/api/viewer-link", headers=AUTH).json()
            second = c.post("/api/viewer-link", headers=AUTH).json()
        self.assertTrue(first["minted"])
        self.assertFalse(second["minted"])
        self.assertEqual(first["token"], second["token"])
        self.assertEqual(cred.token, first["token"])

    def _cred_empty(self):
        from c64cast.control.auth import ViewerCredential

        return ViewerCredential()

    def test_a_viewer_cannot_ask_for_it(self):
        with self.client(viewer_token=self._cred()) as c:
            r = c.post("/api/viewer-link", headers=VIEWER_AUTH)
        self.assertEqual(r.status_code, 403)

    def test_a_host_built_without_one_says_so_rather_than_pretending(self):
        with self.client(viewer_token=VIEWER) as c:
            r = c.post("/api/viewer-link", headers=AUTH)
        self.assertEqual(r.status_code, 501)


class LiveTuneSaveBackTest(WebApiTestCase):
    """`POST /api/session/live-tune` — the offer a daemon has no exit to make.

    A one-shot run prompts on the terminal at teardown; the host tears sessions
    down with `save_live_tune=False` and must, so this route is where a knob
    turned from a phone reaches the file it was tuned against."""

    def _running(self, c) -> Any:
        """Start the gig config and hand back its (fake) playlist, whose
        `config_path` is the absolute path the store resolved the ref to."""
        c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
        self.assertReaches(SessionState.RUNNING)
        return self.manager.session.stacks[0].playlist

    def test_a_tuned_color_knob_lands_in_the_running_config(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["saved"], ["mode.dither_strength"])
        self.assertIn("dither_strength = 0.8", (self.root / "gig.toml").read_text(encoding="utf-8"))
        self.assertFalse(pl.live_tracker.has_changes())

    def test_a_knob_turned_during_the_save_stays_on_offer(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            write_the_file = self.store.patch

            def knob_turns_mid_write(ref, edits):
                out = write_the_file(ref, edits)
                pl.live_tracker.record("mode.dither_strength", 0.5, 0.3)
                return out

            with mock.patch.object(self.store, "patch", knob_turns_mid_write):
                r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("dither_strength = 0.8", (self.root / "gig.toml").read_text(encoding="utf-8"))
        self.assertEqual([row["new"] for row in pl.live_tracker.pending()], [0.3])

    def test_a_knob_turned_back_to_its_start_during_the_save_stays_on_offer(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            write_the_file = self.store.patch

            def knob_returns_mid_write(ref, edits):
                out = write_the_file(ref, edits)
                pl.live_tracker.record("mode.dither_strength", 0.8, 0.5)
                return out

            with mock.patch.object(self.store, "patch", knob_returns_mid_write):
                r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("dither_strength = 0.8", (self.root / "gig.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            [(row["old"], row["new"]) for row in pl.live_tracker.pending()], [(0.8, 0.5)]
        )

    def test_the_rest_of_the_file_survives_the_save(self):
        # The write is a PATCH of the file on disk, not a dump of the config the
        # run was built from — so a field edited in the console since the show
        # started is still there afterwards.
        with self.client() as c:
            pl = self._running(c)
            c.patch(
                "/api/configs/shows/gig.toml",
                headers=AUTH,
                json={"edits": [{"section": "color", "field": "dither", "value": "ordered"}]},
            )
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        text = (self.root / "gig.toml").read_text(encoding="utf-8")
        self.assertIn('dither = "ordered"', text)
        self.assertIn("dither_strength = 0.8", text)

    def test_the_running_config_is_brought_up_to_what_the_file_says(self):
        # The C64's own menu save dumps the run's Config wholesale, so a stale
        # one would let somebody at the machine revert this save by accident.
        with self.client() as c:
            pl = self._running(c)
            pl.config = cfgmod.Config()
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertAlmostEqual(pl.config.color.dither_strength, 0.8)

    def _running_two_scene(self, c) -> Any:
        """Start a config with two scenes whose type accepts `palette_mode`, so a
        per-scene save has a block to land in and a neighbor to leave alone."""
        (self.root / "pair.toml").write_text(PAIR_TOML, encoding="utf-8")
        c.post("/api/session/start", headers=AUTH, json={"config": "shows/pair.toml"})
        self.assertReaches(SessionState.RUNNING)
        return self.manager.session.stacks[0].playlist

    def test_a_tuned_palette_lands_in_the_scene_it_was_tuned_on(self):
        # palette_mode has no [color] home: the save has to reach one [[scenes]]
        # block and leave the other alone.
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.live_tracker.record("mode.palette_mode", "percell", "vivid", scene=1)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["saved"], ["mode.palette_mode"])
        loaded = cfgmod.load(str(self.root / "pair.toml"))
        self.assertEqual(loaded.scenes[1].palette_mode, "vivid")
        self.assertEqual(loaded.scenes[0].palette_mode, cfgmod.SceneCfg().palette_mode)
        self.assertFalse(pl.live_tracker.has_changes())

    def test_a_shared_knob_and_a_per_scene_one_save_together(self):
        # One patch, one backup, one refusal — the two homes are not two writes.
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            pl.live_tracker.record("mode.palette_mode", "percell", "grayscale", scene=0)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        loaded = cfgmod.load(str(self.root / "pair.toml"))
        self.assertAlmostEqual(loaded.color.dither_strength, 0.8)
        self.assertEqual(loaded.scenes[0].palette_mode, "grayscale")

    def test_the_running_config_learns_the_scene_it_just_saved(self):
        # Same reason the [color] fields are re-stamped: the C64 menu's own save
        # dumps this object wholesale.
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.config = cfgmod.load(str(self.root / "pair.toml"))
            pl.live_tracker.record("mode.palette_mode", "percell", "vivid", scene=1)
            c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(pl.config.scenes[1].palette_mode, "vivid")

    def test_a_palette_tuned_on_a_scene_the_config_never_named_is_not_a_save(self):
        # A launched clip or an auto-inserted video is in the show and not in the
        # file, so the row has no block to be written to.
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.live_tracker.record("mode.palette_mode", "percell", "vivid", scene=None)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.root / "pair.toml").read_text(encoding="utf-8"), PAIR_TOML)
        self.assertTrue(pl.live_tracker.has_changes())

    def test_a_palette_tuned_on_a_scene_that_is_gone_keeps_the_record(self):
        # The store refuses an index the file has no block for, and a refused
        # patch leaves the file and the offer exactly as they were.
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.live_tracker.record("mode.palette_mode", "percell", "vivid", scene=7)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.root / "pair.toml").read_text(encoding="utf-8"), PAIR_TOML)
        self.assertTrue(pl.live_tracker.has_changes())

    def test_the_same_palette_on_two_scenes_is_two_saves_in_one_write(self):
        with self.client() as c:
            pl = self._running_two_scene(c)
            pl.live_tracker.record("mode.palette_mode", "percell", "vivid", scene=0)
            pl.live_tracker.record("mode.palette_mode", "percell", "cheap", scene=1)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        loaded = cfgmod.load(str(self.root / "pair.toml"))
        self.assertEqual(
            [s.palette_mode for s in loaded.scenes[:2]],
            ["vivid", "cheap"],
        )

    def test_a_runtime_only_change_is_not_a_save(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("source.scale", 1.0, 2.0)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("config field behind it", r.json()["detail"])
        self.assertTrue(pl.live_tracker.has_changes())

    def test_a_change_no_config_field_carries_is_left_in_the_record(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            pl.live_tracker.record("source.scale", 1.0, 2.0)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.json()["kept_out"], ["source.scale"])
        self.assertEqual([row["target"] for row in pl.live_tracker.pending()], ["source.scale"])

    def test_a_save_that_would_break_the_config_keeps_the_record(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_method", "atkinson", "nonsense")
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)
        # Still offered: the file is untouched, so the Save button still means
        # what it said.
        self.assertTrue(pl.live_tracker.has_changes())

    def test_discard_drops_the_record_and_touches_nothing_else(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "discard"})
        self.assertEqual(r.json()["discarded"], 1)
        self.assertFalse(pl.live_tracker.has_changes())
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def test_nothing_running_is_a_409_not_a_crash(self):
        with self.client() as c:
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 409)

    def test_an_unknown_system_is_a_404(self):
        with self.client() as c:
            self._running(c)
            r = c.post(
                "/api/session/live-tune", headers=AUTH, json={"action": "save", "system": "nope"}
            )
        self.assertEqual(r.status_code, 404)

    def test_an_unknown_action_is_a_400(self):
        with self.client() as c:
            self._running(c)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "melt"})
        self.assertEqual(r.status_code, 400)

    def test_a_viewer_cannot_save_the_show_it_is_watching(self):
        with self.client() as c:
            pl = self._running(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8)
            r = c.post("/api/session/live-tune", headers=VIEWER_AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual((self.root / "gig.toml").read_text(encoding="utf-8"), GIG_TOML)

    def _running_color_override(self, c) -> Any:
        """A pair like `_running_two_scene`, but scene 1 already overrides
        `dither_strength` in its own [scenes.color] block.

        `_Factory` (this suite's request factory) builds its request from a
        blank stub `Config`, not from the file on disk — so the fake playlist
        it produces needs its `live_tracker` swapped for one built against the
        real, loaded Config, the same way the real `Playlist.__init__` does,
        for the scene-aware routing under test to have anything to key on."""
        (self.root / "pair_override.toml").write_text(
            PAIR_TOML_ONE_OVERRIDES_COLOR, encoding="utf-8"
        )
        c.post("/api/session/start", headers=AUTH, json={"config": "shows/pair_override.toml"})
        self.assertReaches(SessionState.RUNNING)
        pl = self.manager.session.stacks[0].playlist
        pl.live_tracker = LiveTuneTracker(cfgmod.load(str(self.root / "pair_override.toml")))
        return pl

    def test_a_color_knob_tuned_on_an_overriding_scene_saves_into_its_block(self):
        with self.client() as c:
            pl = self._running_color_override(c)
            pl.live_tracker.record("mode.dither_strength", 0.1, 0.9, scene=1)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["saved"], ["mode.dither_strength"])
        loaded = cfgmod.load(str(self.root / "pair_override.toml"))
        self.assertAlmostEqual(loaded.scenes[1].color["dither_strength"], 0.9)
        self.assertEqual(loaded.color.dither_strength, cfgmod.ColorCfg().dither_strength)

    def test_the_same_knob_on_the_non_overriding_scene_still_saves_globally(self):
        with self.client() as c:
            pl = self._running_color_override(c)
            pl.live_tracker.record("mode.dither_strength", 0.5, 0.8, scene=0)
            r = c.post("/api/session/live-tune", headers=AUTH, json={"action": "save"})
        self.assertEqual(r.status_code, 200)
        loaded = cfgmod.load(str(self.root / "pair_override.toml"))
        self.assertAlmostEqual(loaded.color.dither_strength, 0.8)
        self.assertEqual(loaded.scenes[0].color, {})


class StartByRefTest(WebApiTestCase):
    def test_a_start_with_no_body_runs_what_the_host_was_launched_with(self):
        with self.client() as c:
            self.assertEqual(c.post("/api/session/start", headers=AUTH).status_code, 202)
        self.assertEqual(self.factory.paths, [None])

    def test_a_named_config_reaches_the_factory_as_an_absolute_path(self):
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH, json={"config": "shows/gig.toml"})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(self.factory.paths, [str(self.root / "gig.toml")])
        self.assertReaches(SessionState.RUNNING)
        self.assertEqual(self.manager.status().config_path, str(self.root / "gig.toml"))

    def test_a_config_outside_the_roots_never_reaches_the_factory(self):
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH, json={"config": "/etc/passwd.toml"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.factory.paths, [])
        self.assertEqual(self.manager.state, SessionState.IDLE)

    def test_switch_takes_a_ref_too(self):
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertReaches(SessionState.RUNNING, generation=1)
            r = c.post("/api/session/switch", headers=AUTH, json={"config": "shows/gig.toml"})
        self.assertEqual(r.status_code, 202)
        self.assertReaches(SessionState.RUNNING, generation=2)
        self.assertEqual(self.factory.paths, [None, str(self.root / "gig.toml")])

    def test_a_body_that_is_not_json_is_a_400(self):
        with self.client() as c:
            r = c.post("/api/session/start", headers=AUTH, content=b"{nope")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.build.calls, 0)

    def test_a_body_nested_too_deeply_to_decode_is_a_400(self):
        # How deep a body has to be to overflow depends on the server thread's
        # stack, which can exceed the body cap; the decoder's RecursionError is
        # what such a body produces, so it is injected here.
        with (
            mock.patch("c64cast._json.json.loads", side_effect=RecursionError),
            self.client() as c,
        ):
            r = c.post("/api/session/start", headers=AUTH, content=b'{"config": null}')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.build.calls, 0)


class EveryApiRouteIsProtectedTest(WebApiTestCase):
    def test_no_token_no_api(self):
        from c64cast.control.auth import PUBLIC_PATHS

        app = self.app()
        with TestClient(app) as c:
            for route in app.routes:
                path = getattr(route, "path", "")
                if not path.startswith("/api/") or path in PUBLIC_PATHS:
                    continue
                methods = getattr(route, "methods", None)
                if methods is None:  # the WebSocket route
                    with self.assertRaises(WebSocketDisconnect, msg=f"{path} accepted a socket"):
                        with c.websocket_connect(path):
                            pass
                    continue
                for method in sorted(methods - {"HEAD", "OPTIONS"}):
                    r = c.request(method, path)
                    self.assertEqual(r.status_code, 401, f"{method} {path} was not gated")

    def test_the_console_itself_is_gated(self):
        # The app shell and its assets sit behind the same token as the API they
        # talk to; a browser reaches them through /api/login, hence not PUBLIC_PATHS.
        with TestClient(self.app()) as c:
            for path in ("/", "/assets/app.js", "/some/client/route"):
                with self.subTest(path=path):
                    self.assertEqual(c.get(path).status_code, 401)

    def test_the_console_is_served_once_authenticated(self):
        with TestClient(self.app()) as c:
            r = c.get("/", headers=AUTH)
            self.assertEqual(r.status_code, 200)
            self.assertIn("/assets/app.js", r.text)

    def test_a_viewer_may_load_the_console(self):
        # Read-only is a role inside the console, not a different console.
        with TestClient(self.app()) as c:
            self.assertEqual(c.get("/", headers=VIEWER_AUTH).status_code, 200)

    def test_a_viewer_cannot_start_a_show(self):
        with self.client() as c:
            self.assertEqual(c.post("/api/session/start", headers=VIEWER_AUTH).status_code, 403)
            self.assertEqual(c.get("/api/session", headers=VIEWER_AUTH).status_code, 200)
        self.assertEqual(self.build.calls, 0)


#: Every path a `viewer` token is *meant* to reach. A read-only guest watches
#: the screen, sees session state, browses config and media names, and reads
#: the model the console's forms render from — nothing here carries file
#: contents or a credential.
VIEWER_READABLE = frozenset(
    {
        "/api/introspect",
        "/api/update",
        "/api/screen",
        "/api/screen.png",
        "/api/screen/stream",
        "/api/session",
        "/api/library",
        "/api/configs",
        "/api/media",
        "/api/ws",
    }
)

#: Paths whose GET needs the **full** token, enforced by `require_full` in the
#: route itself. The middleware's own rule is method-shaped and cannot see
#: these: the verb says "read", the payload is administrative.
FULL_ONLY_READS = frozenset({"/api/configs/{ref:path}", "/api/midi"})


class MidiRouteTest(WebApiTestCase):
    PORT = "Launchpad X MIDI"
    SKIP = {"type": "note", "number": 36, "action": "skip"}

    def setUp(self) -> None:
        super().setUp()
        self.midi.inputs = [self.PORT]

    def learn(self, c: Any) -> str:
        r = c.post("/api/midi/learn", headers=AUTH, json={"port": self.PORT})
        self.assertEqual(r.status_code, 200, r.text)
        return str(r.json()["id"])

    def test_a_viewer_is_refused_every_route(self):
        with self.client() as c:
            session = self.learn(c)
            for method, path in (
                ("GET", "/api/midi"),
                ("PUT", "/api/midi/profile"),
                ("POST", "/api/midi/learn"),
                ("POST", f"/api/midi/learn/{session}"),
                ("DELETE", f"/api/midi/learn/{session}"),
            ):
                with self.subTest(method=method, path=path):
                    self.assertEqual(c.request(method, path, headers=VIEWER_AUTH).status_code, 403)
                    self.assertEqual(c.request(method, path).status_code, 401)
        self.assertFalse(self.controllers.exists())

    def test_what_was_heard_never_reaches_the_state_socket(self):
        with self.client() as c:
            session = self.learn(c)
            press = SimpleNamespace(type="note_on", note=99, velocity=1)
            self.midi.opened[0].feed(press)
            path = f"/api/midi/learn/{session}"
            self.assertTrue(wait_for(lambda: c.post(path, headers=AUTH).json()["heard"], WAIT))
            with c.websocket_connect("/api/ws", headers=VIEWER_AUTH) as ws:
                frame = ws.receive_text()
        self.assertNotIn(session, frame)
        self.assertNotIn("heard", frame)

    def test_a_learn_session_from_start_to_stop(self):
        with self.client() as c:
            session = self.learn(c)
            busy = c.post("/api/midi/learn", headers=AUTH, json={"port": self.PORT})
            self.assertEqual(busy.status_code, 409)
            path = f"/api/midi/learn/{session}"
            self.assertIsNone(c.post(path, headers=AUTH).json()["ended"])
            self.assertEqual(c.delete(path, headers=AUTH).status_code, 200)
            self.assertTrue(self.midi.opened[0].closed)
            self.assertEqual(c.post("/api/midi/learn/guess", headers=AUTH).status_code, 404)
            self.assertEqual(c.delete("/api/midi/learn/guess", headers=AUTH).status_code, 404)

    def test_the_host_going_away_closes_the_port(self):
        with self.client() as c:
            self.learn(c)
        self.assertTrue(self.midi.opened[0].closed)

    def test_starting_a_show_ends_the_session(self):
        with self.client() as c:
            session = self.learn(c)
            c.post("/api/session/start", headers=AUTH)
            self.assertTrue(wait_for(lambda: self.midi.opened[0].closed, WAIT))
            ended = c.post(f"/api/midi/learn/{session}", headers=AUTH).json()["ended"]
        self.assertIn("a show started", ended)

    def test_borrowing_a_running_shows_controller(self):
        listener = midi_control.MidiControlListener({"a": mock.MagicMock()}, [self.SKIP])
        listener._opened_port_name = self.PORT
        with self.client() as c:
            c.post("/api/session/start", headers=AUTH)
            self.assertTrue(self.manager.wait_for(SessionState.RUNNING, timeout=WAIT))
            self.manager.session.midi_control_listener = listener
            self.assertEqual(c.get("/api/midi", headers=AUTH).json()["held_port"], self.PORT)
            body = {"port": self.PORT}
            self.assertEqual(c.post("/api/midi/learn", headers=AUTH, json=body).status_code, 409)
            r = c.post("/api/midi/learn", headers=AUTH, json={**body, "borrow": True})
            self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.midi.opened, [])

    def test_a_poll_carries_the_users_answers(self):
        with self.client() as c:
            path = f"/api/midi/learn/{self.learn(c)}"
            self.midi.opened[0].feed(SimpleNamespace(type="control_change", control=20, value=127))

            def heard(**answer: bool) -> dict[str, Any]:
                return c.post(path, headers=AUTH, json=answer).json()["heard"] or {}

            self.assertTrue(wait_for(lambda: heard().get("ask") == "finger_off", WAIT))
            self.assertIs(heard(finger_off=True)["latching"], True)
            self.assertEqual(heard(forget=True), {})

    def test_a_port_that_cannot_be_used_is_an_answer(self):
        with self.client() as c:
            for port, status in ((None, 400), (7, 400), ("gone", 503)):
                with self.subTest(port=port):
                    r = c.post("/api/midi/learn", headers=AUTH, json={"port": port})
                    self.assertEqual(r.status_code, status)

    def test_a_saved_profile_is_read_back(self):
        body = {"port": self.PORT, "mappings": [self.SKIP], "feedback": {"active": 9}}
        with self.client() as c, self.assertLogs("c64cast.control.web_api", "INFO"):
            r = c.put("/api/midi/profile", headers=AUTH, json=body)
            self.assertEqual(r.json(), {"ok": True, "profile": "launchpad-x-midi"})
            controller = c.get("/api/midi", headers=AUTH).json()["controllers"][0]
        self.assertEqual(controller["mappings"], [self.SKIP])
        self.assertEqual(controller["feedback"], {"active": 9})

    def test_a_profile_that_would_not_load_is_refused(self):
        with self.client() as c:
            bad = {"port": self.PORT, "mappings": [{**self.SKIP, "action": "nope"}]}
            r = c.put("/api/midi/profile", headers=AUTH, json=bad)
            self.assertEqual(r.status_code, 422)
            self.assertIn("cc_map[0].action", r.json()["detail"])
            big = {"port": self.PORT, "mappings": [], "x": "y" * (256 * 1024)}
            r = c.put("/api/midi/profile", headers=AUTH, json=big)
            self.assertEqual(r.status_code, 413)
        self.assertFalse(self.controllers.exists())


class RouteRoleContractTest(WebApiTestCase):
    """Every route a `viewer` token can reach is classified, deliberately.

    The escalation this unit closed shipped because there was no such
    classification: `api_config_read` was a bare `@app.get` and the gate's only
    viewer rule was `method not in READ_METHODS`, so the route was authorized
    by the fact that reading a file is spelled GET. This walks the assembled
    app and fails on any viewer-reachable path that nobody has decided about,
    which is the part that stops the next one."""

    def _viewer_reachable(self, app) -> set[str]:
        from c64cast.control.auth import PUBLIC_PATHS, READ_METHODS

        paths = set()
        for route in app.routes:
            path = str(getattr(route, "path", ""))
            if not path.startswith("/api/") or path in PUBLIC_PATHS:
                continue
            methods = getattr(route, "methods", None)
            if methods is None or methods & READ_METHODS:  # None = the socket
                paths.add(path)
        return paths

    def test_no_api_route_is_viewer_reachable_without_a_decision(self):
        app = self.app()
        reachable = self._viewer_reachable(app)
        # A walk that found nothing would pass vacuously forever.
        self.assertEqual(reachable & FULL_ONLY_READS, FULL_ONLY_READS)
        self.assertLessEqual(VIEWER_READABLE, reachable)
        unclassified = reachable - VIEWER_READABLE - FULL_ONLY_READS
        self.assertEqual(
            unclassified,
            set(),
            "a new viewer-reachable route needs a line in VIEWER_READABLE or "
            "FULL_ONLY_READS (and, for the latter, a require_full call)",
        )

    def test_every_full_only_read_actually_refuses_a_viewer(self):
        # Each entry is exercised rather than asserted about: the classification
        # is only worth having if it is enforced.
        (self.root / "secrets.toml").write_text(SECRET_TOML, encoding="utf-8")
        with self.client() as c:
            for path in sorted(FULL_ONLY_READS):
                with self.subTest(path=path):
                    concrete = path.replace("{ref:path}", "shows/secrets.toml")
                    self.assertEqual(c.get(concrete, headers=VIEWER_AUTH).status_code, 403)
                    self.assertEqual(c.get(concrete, headers=AUTH).status_code, 200)

    def test_no_viewer_readable_route_echoes_the_configured_token(self):
        (self.root / "secrets.toml").write_text(SECRET_TOML, encoding="utf-8")
        with self.client() as c:
            for path in sorted(VIEWER_READABLE - {"/api/screen/stream", "/api/ws"}):
                with self.subTest(path=path):
                    r = c.get(path, headers=VIEWER_AUTH, params={"kind": "video"})
                    self.assertNotIn(TOKEN, r.text)
                    self.assertNotIn("hunter2", r.text)


class TokenResolutionTest(unittest.TestCase):
    """No HTTP: the credential precedence itself."""

    def setUp(self) -> None:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"C64CAST_DATA_DIR": str(self.tmp)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("C64CAST_WEB_TOKEN", "C64CAST_WEB_VIEWER_TOKEN"):
            os.environ.pop(var, None)

    def test_the_env_var_wins_over_the_config(self):
        cfg = cfgmod.WebCfg(token="from-config", viewer_token="viewer-config")
        with mock.patch.dict(
            os.environ,
            {"C64CAST_WEB_TOKEN": "from-env", "C64CAST_WEB_VIEWER_TOKEN": "viewer-env"},
        ):
            creds = serve.resolve_tokens(cfg)
        self.assertEqual(creds.token, "from-env")
        self.assertEqual(creds.viewer.token, "viewer-env")
        self.assertIs(creds.source, serve.TokenSource.ENV)

    def test_a_token_file_is_read_and_stripped(self):
        path = self.tmp / "secret"
        path.write_text("  file-token \n", encoding="utf-8")
        cfg = cfgmod.WebCfg(token_file=str(path))
        creds = serve.resolve_tokens(cfg)
        self.assertEqual(creds.token, "file-token")
        self.assertIs(creds.source, serve.TokenSource.FILE)

    def test_only_a_generated_token_may_be_replaced_by_the_setup_form(self):
        """`token_settable` is provenance, not a second reading of the same
        three sources: `resolve_tokens` consults the file the form writes
        *last*, so a configured token would silently outrank a replacement and
        lock the admin out on the next restart."""
        self.assertTrue(serve.resolve_tokens(cfgmod.WebCfg()).token_settable)
        self.assertFalse(
            serve.resolve_tokens(cfgmod.WebCfg(token="a-configured-token")).token_settable
        )
        with mock.patch.dict(os.environ, {"C64CAST_WEB_TOKEN": "from-env"}):
            self.assertFalse(serve.resolve_tokens(cfgmod.WebCfg()).token_settable)

    def test_a_viewer_token_equal_to_the_full_one_is_refused(self):
        """`auth.match_role` compares the full token first, so the same secret
        in both fields silently granted every holder of the "read-only" link
        start, stop, config writes and media upload."""
        cfg = cfgmod.WebCfg(token="the-same-secret", viewer_token="the-same-secret")
        with self.assertRaises(RuntimeError) as cm:
            serve.resolve_tokens(cfg)
        self.assertIn("read-only", str(cm.exception))

    def test_an_unreadable_token_file_is_fatal_rather_than_silently_open(self):
        cfg = cfgmod.WebCfg(token_file=str(self.tmp / "missing"))
        with self.assertRaises(RuntimeError):
            serve.resolve_tokens(cfg)
        cfg = cfgmod.WebCfg(token_file=str(self.tmp / "empty"))
        (self.tmp / "empty").write_text("\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            serve.resolve_tokens(cfg)

    def test_a_token_file_that_is_not_utf8_is_named_without_quoting_it(self):
        path = self.tmp / "latin1"
        path.write_bytes("s\xe9cret".encode("latin-1"))
        with self.assertRaises(RuntimeError) as cm:
            serve.resolve_tokens(cfgmod.WebCfg(token_file=str(path)))
        self.assertIn(str(path), str(cm.exception))
        self.assertNotIn("0xe9", str(cm.exception))

    def test_an_unconfigured_host_generates_and_persists_a_token(self):
        from c64cast.app import paths

        creds = serve.resolve_tokens(cfgmod.WebCfg())
        first = creds.token
        self.assertTrue(first)
        self.assertIs(creds.source, serve.TokenSource.GENERATED)
        # The read-only one is *not* generated alongside it: nobody asked for a
        # second credential, and one that exists unasked is one more to leak.
        self.assertEqual(creds.viewer.token, "")
        self.assertFalse(creds.viewer)
        self.assertFalse(paths.web_viewer_token_path().exists())
        stored = paths.web_token_path()
        self.assertEqual(stored.read_text(encoding="utf-8").strip(), first)
        if os.name != "nt":
            self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
        # Stable across restarts: a bookmarked console URL keeps working.
        self.assertEqual(serve.resolve_tokens(cfgmod.WebCfg()).token, first)


class RequestFactoryTest(unittest.TestCase):
    def test_the_factory_reloads_and_validates_on_every_call(self):
        loads = 0

        def load(path):
            nonlocal loads
            loads += 1
            req = _request("a")
            return argparse.Namespace(overwrite=False, config=path), req.loaded, req.cfgs

        factory = serve.make_request_factory(load, config_path="show.toml")
        with mock.patch.object(serve, "validate_configs") as validate:
            first = factory(None)
            factory(None)
        self.assertEqual(loads, 2)
        self.assertEqual(validate.call_count, 2)
        self.assertEqual(first.config_path, "show.toml")

    def test_a_named_path_reaches_the_loader_and_the_status(self):
        seen: list[str | None] = []

        def load(path):
            seen.append(path)
            req = _request("a")
            return argparse.Namespace(overwrite=False, config=path), req.loaded, req.cfgs

        factory = serve.make_request_factory(load, config_path="launch.toml")
        with mock.patch.object(serve, "validate_configs"):
            req = factory("/shows/other.toml")
        self.assertEqual(seen, ["/shows/other.toml"])
        self.assertEqual(req.config_path, "/shows/other.toml")
        self.assertEqual(req.args.config, "/shows/other.toml")

    def test_a_validation_failure_reaches_the_caller(self):
        def load(path):
            req = _request("a")
            return argparse.Namespace(overwrite=False), req.loaded, req.cfgs

        factory = serve.make_request_factory(load)
        with mock.patch.object(
            serve, "validate_configs", side_effect=session.SessionConfigError(5)
        ):
            with self.assertRaises(session.SessionConfigError):
                factory(None)


class SetupWindowCrossSiteTest(WebApiTestCase):
    """`/api/setup` through the assembled daemon app: the setup gate and the
    token gate both let it through by design, and `SameOriginMiddleware` covers
    only the transport paths, so the route's own check is the only one."""

    def test_a_cross_site_form_cannot_complete_setup(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        patcher = mock.patch.dict(os.environ, {"C64CAST_DATA_DIR": data.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        completed: list[bool] = []
        with self.client(setup_pending=True, on_setup_complete=lambda: completed.append(True)) as c:
            r = c.post(
                "/api/setup",
                content='{"connection":"u64://203.0.113.9","token":"attacker-chosen-token-xx","x":"="}',
                headers={"Origin": "http://evil.example", "Content-Type": "text/plain"},
            )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(completed, [])
        self.assertFalse(paths.setup_state_path().is_file())
        self.assertFalse(paths.web_token_path().is_file())


if __name__ == "__main__":
    unittest.main()
