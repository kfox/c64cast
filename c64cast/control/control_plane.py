"""HTTP control plane for runtime per-system pause / skip / reload actions.

One FastAPI app, one uvicorn server, regardless of how many systems are in the
ensemble. Endpoints take an optional `?system=NAME` query param:

  absent (1 system)   → unwrapped response shape
  absent (N systems)  → wrapped { systems: { name: ... } } shape
  `?system=all`       → wrapped { systems: { name: ... } } shape
  `?system=NAME`      → unwrapped response for that one system
  `?system=UNKNOWN`   → 404 with the list of known names

POST endpoints (pause / resume / skip / reload) with no `?system=` and multiple
systems apply to every system: unscoped means cluster-wide, scoped means
single-system.

Behind the `control` optional dep group (fastapi + uvicorn); the server runs on
a background thread so it doesn't block any render loop.

See docs/architecture/control.md#control_planepy--http-control-plane-optional.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from c64cast._pollthread import PollThread
from c64cast.app.config import LOOPBACK_HOSTS
from c64cast.app.playlist import Playlist
from c64cast.scenes.scenes import Scene

if TYPE_CHECKING:
    from .auth import ViewerCredential

log = logging.getLogger(__name__)


SceneFactory = Callable[[], list[Scene]]
InterstitialFactory = Callable[[], Callable[[str], Scene]]

# Providers, not maps: the app outlives any one session, so the playlists a
# request acts on are whatever the *current* session owns — and there may be
# none.
PlaylistRegistry = Callable[[], Mapping[str, Playlist]]
LoaderRegistry = Callable[[], Mapping[str, SceneFactory]]
InterstitialRegistry = Callable[[], Mapping[str, InterstitialFactory]]


#: The state-changing routes, which only a same-origin caller may reach —
#: enforced by :class:`auth.SameOriginMiddleware`, which this module installs
#: over exactly this set.
#:
#: Spelled out rather than derived from the HTTP method, because a `--serve`
#: host mounts two more families of writes onto this same app and neither
#: wants this middleware. `/perf/command` runs its own `same_origin` check, at
#: a layer that can also refuse the `/perf/ws` handshake before `accept`. The
#: web console's `/api/*` writes carry no origin check of their own; what
#: covers them is that `/api` exists only on a `--serve` host, where the token
#: is never empty and the browser credential is an `HttpOnly; SameSite=Strict`
#: cookie a cross-site request does not send. That is a different defense, not
#: this one — `tests/test_control_plane.py` pins the membership so a new
#: transport verb cannot be added to this app and quietly miss the gate.
TRANSPORT_PATHS = frozenset({"/pause", "/resume", "/skip", "/reload"})


#: How long :meth:`ControlServer.start` waits for uvicorn to report a bound
#: socket, and how often it looks. A successful bind is milliseconds away, so
#: the ceiling only matters on a loaded box; a bind *failure* is reported the
#: moment the serve thread dies rather than at the deadline.
_BIND_TIMEOUT_S = 5.0
_BIND_POLL_S = 0.02

#: How long a peer may take to deliver a request head, how long it may go
#: silent partway through a body, and how long it may go on sending a body
#: once the app has already answered. uvicorn's `timeout_keep_alive` is armed only
#: once a response has completed, so it never covers a connection that has not
#: sent a whole request yet.
REQUEST_TIMEOUT_S = 10.0

#: Open connections, WebSockets included, past which a new one is closed at
#: accept. uvicorn's `limit_concurrency` cannot stand in: it is consulted only
#: once a complete request has arrived, and then answers `503`, so connections
#: that send nothing are never counted against it.
MAX_CONNECTIONS = 64

_REFUSAL_WARNING_INTERVAL_S = 60.0
_last_refusal_warning = -_REFUSAL_WARNING_INTERVAL_S


def _warn_connection_refused() -> None:
    global _last_refusal_warning
    now = time.monotonic()
    if now - _last_refusal_warning < _REFUSAL_WARNING_INTERVAL_S:
        return
    _last_refusal_warning = now
    log.warning(
        "control server: %d connections already open; refusing new ones until some close",
        MAX_CONNECTIONS,
    )


@functools.cache
def _reaping_protocol() -> type[asyncio.Protocol]:
    """uvicorn's h11 protocol, with `REQUEST_TIMEOUT_S` and `MAX_CONNECTIONS`.

    Pinned to h11 rather than uvicorn's `auto`, which prefers httptools when it
    is installed, because the request state this reads is h11's."""
    import h11
    from uvicorn.protocols.http.flow_control import FlowControl
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class ResumeNotifyingFlowControl(FlowControl):
        def __init__(self, transport: asyncio.Transport, on_resume: Callable[[], None]) -> None:
            super().__init__(transport)
            self._on_resume = on_resume

        def resume_reading(self) -> None:
            was_paused = self.read_paused
            super().resume_reading()
            if was_paused:
                self._on_resume()

    class ReapingH11Protocol(H11Protocol):
        _request_timer: asyncio.TimerHandle | None = None
        _upgraded = False

        def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
            super().connection_made(transport)
            self.flow = ResumeNotifyingFlowControl(transport, self._reading_resumed)
            if len(self.connections) > MAX_CONNECTIONS:
                _warn_connection_refused()
                transport.close()
                return
            self._arm_request_timer()

        def connection_lost(self, exc: Exception | None) -> None:
            self._cancel_request_timer()
            super().connection_lost(exc)

        def handle_events(self) -> None:
            super().handle_events()
            if self._upgraded:
                return
            state = self.conn.their_state
            if state is h11.SEND_BODY:
                # Body that arrives after the response is discarded by uvicorn,
                # so it earns no more time.
                if self.conn.our_state is not h11.DONE:
                    self._restart_request_timer()
            elif state is h11.IDLE and (
                # A body finished after the response cancels uvicorn's
                # keep-alive timer and never re-arms it.
                self.conn.trailing_data[0] or self.timeout_keep_alive_task is None
            ):
                if self._request_timer is None:
                    self._arm_request_timer()
            else:
                self._cancel_request_timer()

        def handle_websocket_upgrade(self, event: h11.Request) -> None:
            self._upgraded = True
            self._cancel_request_timer()
            super().handle_websocket_upgrade(event)

        def _arm_request_timer(self) -> None:
            self._request_timer = self.loop.call_later(REQUEST_TIMEOUT_S, self._request_timed_out)

        def _cancel_request_timer(self) -> None:
            if self._request_timer is not None:
                self._request_timer.cancel()
                self._request_timer = None

        def _restart_request_timer(self) -> None:
            self._cancel_request_timer()
            self._arm_request_timer()

        def _reading_resumed(self) -> None:
            # The timer ran through the pause, and what was left of it could
            # run out before the peer's next bytes were read.
            if self._request_timer is not None and self.conn.our_state is not h11.DONE:
                self._restart_request_timer()

        def _request_timed_out(self) -> None:
            self._request_timer = None
            # Reading is paused while the app works through body it already
            # has; the wait is then on us, not on the peer.
            if self.flow.read_paused:
                self._arm_request_timer()
                return
            if not self.transport.is_closing():
                self.transport.close()

    return ReapingH11Protocol


class ControlServer:
    """Starts a uvicorn server bound to (host, port) on a background thread.

    `log_config=None` is load-bearing and is the only logging argument passed:
    uvicorn's default config runs `dictConfig` from `Config.__init__`, which
    re-pins its own loggers over whatever `configure_logging` had set — so a
    server built after the command line was parsed came up with no verbose
    mode at all. With no config of its own, uvicorn installs neither handlers
    nor levels, its records propagate to the root logger, and
    `cli_commands.HELD_BACK_LOGGERS` is the one thing that decides which
    verbosity shows them. Leaving `log_level` and `access_log` at their
    defaults is the other half: either one set here writes a level or strips
    the access handler behind `configure_logging`'s back."""

    def __init__(self, host: str, port: int, app, *, label: str = "control plane"):
        try:
            import uvicorn
        except ImportError as e:
            raise RuntimeError(
                "control plane requires uvicorn: uv tool install --force 'c64cast[all]'"
            ) from e
        self.host = host
        self.port = port
        self.label = label
        self._cfg = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_config=None,
            http=_reaping_protocol(),
        )
        self._server = uvicorn.Server(self._cfg)
        # uvicorn has its own stop signal (should_exit, set in stop()), so the
        # target ignores the PollThread event.
        self._poll = PollThread(
            lambda stop: self._server.run(), name="control-plane", manual=True, join_timeout=2.0
        )

    def start(self, *, timeout: float = _BIND_TIMEOUT_S) -> bool:
        """Bring the server up, and report whether it is really listening.

        uvicorn binds on the background thread rather than here, and on a bind
        failure `Server.startup` calls `sys.exit(1)` *there* — a `SystemExit`
        that `PollThread` does not catch and `threading.excepthook` discards
        without a record on any `c64cast` logger. Waiting on uvicorn's own
        `started` flag is what makes the "listening" log line true; watching
        the serve thread die is what makes a failure prompt rather than a
        five-second stall."""
        self._poll.start()
        if not self._wait_until_serving(timeout):
            log.error(
                "%s: nothing is listening on %s:%d — the port is most likely already in use",
                self.label,
                self.host,
                self.port,
            )
            self.stop()
            return False
        log.info("%s: listening on http://%s:%d", self.label, self.host, self.port)
        return True

    def _wait_until_serving(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if self._server.started:
                return True
            if not self._poll.is_running():
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(_BIND_POLL_S)

    def stop(self) -> None:
        self._server.should_exit = True
        self._poll.stop()


def _status_for(pl: Playlist) -> dict[str, Any]:
    cur = pl.current
    return {
        "current_scene": cur.name if cur else None,
        "current_index": pl.index,
        "n_scenes": len(pl.scenes),
        "paused": pl.pause_event.is_set(),
        "transitioning": pl.on_card,
        "stats": pl.api.stats,
        "write_latency": pl.api.format_write_latency(),
    }


def _scenes_for(pl: Playlist) -> dict[str, Any]:
    # Shared with the web console's state feed, which offers a jump against the
    # same list — two answers about what is playing would be one too many.
    from .perf_console import scene_rows

    return {"scenes": scene_rows(pl)}


def build_app_for_registry(
    playlists: PlaylistRegistry,
    config_loaders: LoaderRegistry,
    interstitial_factories: InterstitialRegistry,
    *,
    token: str = "",
    viewer_token: str | ViewerCredential = "",
    public_paths: Iterable[str] = (),
):
    """Build the FastAPI app over registry providers, consulted per request.

    An empty playlist registry means no session is running: every route
    answers `503` rather than the app being torn down and rebuilt around each
    session, which would drop the listening socket (and every connected
    console) on each show change.

    `token` gates the whole app (see `auth.install_auth`); empty leaves it
    open, which is the historical behavior. The gate is installed here rather
    than by the caller so an app built somewhere new can't ship unauthenticated
    by omission. `public_paths` names any *additional* routes that need to
    stay reachable with no token at all, on top of the login exchange
    `auth.PUBLIC_PATHS` always covers — the appliance setup form is the one
    caller today (`serve.build_daemon_app`)."""
    try:
        from fastapi import FastAPI, HTTPException, Query
    except ImportError as e:
        raise RuntimeError(
            "control plane requires fastapi: uv tool install --force 'c64cast[all]'"
        ) from e

    def _resolve(system: str | None) -> tuple[Mapping[str, Playlist], list[str]]:
        """Map the optional `?system=` query param to one or more system
        names. None / "all" → every system; a known name → just that one;
        unknown → 404 listing the valid names; no session at all → 503.

        Returns the registry snapshot alongside the names: a handler that
        called the provider a second time could pause one generation's
        playlists and report another's."""
        current = playlists()
        if not current:
            raise HTTPException(503, "no session running")
        names = list(current.keys())
        if system is None or system == "all":
            return current, names
        if system in current:
            return current, [system]
        raise HTTPException(404, f"unknown system {system!r}; known: {names}")

    app = FastAPI(title="c64cast", version="0.1.0")

    @app.get("/status")
    def status(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        if system is not None and system != "all":
            return _status_for(current[targets[0]])
        if len(targets) == 1 and system is None:
            return _status_for(current[targets[0]])
        return {"systems": {n: _status_for(current[n]) for n in targets}}

    @app.get("/scenes")
    def scenes(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        if system is not None and system != "all":
            return _scenes_for(current[targets[0]])
        if len(targets) == 1 and system is None:
            return _scenes_for(current[targets[0]])
        return {"systems": {n: _scenes_for(current[n]) for n in targets}}

    @app.post("/pause")
    def pause(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        for n in targets:
            current[n].pause_event.set()
        return {"ok": True, "paused": targets}

    @app.post("/resume")
    def resume(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        resumed: list[str] = []
        skipped: list[str] = []
        for n in targets:
            if current[n].pause_event.is_set():
                current[n].resume_event.set()
                resumed.append(n)
            else:
                skipped.append(n)
        if not resumed and len(targets) == 1:
            # Single-system clients expect a 409 here.
            raise HTTPException(409, "not currently paused")
        return {"ok": True, "resumed": resumed, "skipped_not_paused": skipped}

    @app.post("/skip")
    def skip(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        for n in targets:
            # skip_event matches the CTRL-key path so the run loop applies
            # it at a clean frame boundary, not racing process_frame.
            current[n].skip_event.set()
        return {"ok": True, "skipped": targets}

    @app.post("/reload")
    def reload(system: str | None = Query(default=None)):
        current, targets = _resolve(system)
        loaders = config_loaders()
        factories = interstitial_factories()
        reloaded: dict[str, int] = {}
        errors: dict[str, str] = {}
        for n in targets:
            # A system with no config file on disk (defaults-only single-
            # system mode) has no reload loader.
            if n not in loaders:
                errors[n] = "no config file to reload from"
                continue
            try:
                new_scenes = loaders[n]()
                new_factory = factories[n]()
            except Exception as e:
                errors[n] = str(e)
                continue
            current[n].request_reload(new_scenes, new_factory)
            reloaded[n] = len(new_scenes)
        if errors and not reloaded:
            # Every requested reload failed — a 500 so a single-system
            # caller's existing error handling still works.
            raise HTTPException(500, f"reload failed: {errors}")
        return {"ok": True, "reloaded": reloaded, "errors": errors}

    # The phone/web performance console rides the same server, driving the same
    # performance engine the MIDI surface does. Kept in its own module (which,
    # unlike this one, omits `from __future__ import annotations`) so the
    # WebSocket param injects.
    from .perf_console import PerfBridge, register_perf_routes

    register_perf_routes(app, PerfBridge(lambda: list(playlists().items())))

    # Last, so the middleware wraps every route above — including /perf/ws,
    # which a per-route dependency could only reject after accept().
    from .auth import PUBLIC_PATHS, SameOriginMiddleware, install_auth

    # Added before install_auth so authentication runs outside it: a caller
    # with no credential should get 401, not a 403 about its Origin. Always
    # added, token or not — the open mode is the one this matters in.
    app.add_middleware(SameOriginMiddleware, paths=TRANSPORT_PATHS)
    install_auth(
        app,
        token=token,
        viewer_token=viewer_token,
        public_paths=PUBLIC_PATHS | frozenset(public_paths),
    )

    return app


def build_app(
    playlists: Mapping[str, Playlist],
    config_loaders: Mapping[str, SceneFactory],
    interstitial_factories: Mapping[str, InterstitialFactory],
    *,
    token: str = "",
    viewer_token: str | ViewerCredential = "",
):
    """Build the FastAPI app around one session's fixed maps — the one-shot
    CLI's shape, where the app and the session live and die together. Split
    from start_control_server so tests can drive it with a TestClient without
    binding a real socket."""
    if not playlists:
        raise ValueError("control plane needs at least one playlist")
    return build_app_for_registry(
        lambda: playlists,
        lambda: config_loaders,
        lambda: interstitial_factories,
        token=token,
        viewer_token=viewer_token,
    )


def start_control_server(
    host: str,
    port: int,
    playlists: Mapping[str, Playlist],
    config_loaders: Mapping[str, SceneFactory],
    interstitial_factories: Mapping[str, InterstitialFactory],
    token: str = "",
    viewer_token: str | ViewerCredential = "",
) -> ControlServer:
    """Build the FastAPI app + start a uvicorn server. Returns the server
    handle (caller calls `.stop()` at shutdown); raises RuntimeError when
    nothing ends up listening on (host, port)."""
    if token:
        log.info("control plane: token authentication ON%s", " (+ viewer)" if viewer_token else "")
    elif host not in LOOPBACK_HOSTS:
        # Reached only when [control].allow_unauthenticated is set — otherwise
        # scene_factory.validate_control_cfg has already refused this
        # combination. Kept so a caller reaching this entry point directly
        # still gets told.
        log.warning(
            "control plane: bound to %s with no [control] token — "
            "anything that can reach the port can drive the run",
            host,
        )
    app = build_app(
        playlists, config_loaders, interstitial_factories, token=token, viewer_token=viewer_token
    )
    server = ControlServer(host, port, app)
    if not server.start():
        raise RuntimeError(f"could not listen on {host}:{port}")
    return server
