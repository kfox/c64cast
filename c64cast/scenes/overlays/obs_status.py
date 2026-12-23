"""OBS Studio status overlay — current scene + dropped-frames count.

Polls an OBS instance via obs-websocket v5 in a background thread,
displays a short string in a screen corner. Designed for the
streaming-director use case: at a glance you can see which OBS scene
is live and whether the encoder is losing frames.

Requires the ``obs`` extra (``uv tool install --force 'c64cast[all]'``). If
obsws-python is not installed the overlay raises with a clear message
at construction time rather than at the first frame.

OBS exposes the websocket on ws://<host>:4455 by default; set a password
in OBS → Tools → WebSocket Server Settings if you want auth.
"""

from __future__ import annotations

import logging
import threading

from c64cast._pollthread import PollThread

from . import _fetch, register
from .corner_text import CornerTextOverlay

log = logging.getLogger(__name__)

try:
    from . import _obs_client

    OBSWS_AVAILABLE = True
except ImportError:
    _obs_client = None
    OBSWS_AVAILABLE = False

READ_TIMEOUT_S = 2.0
EXCHANGE_DEADLINE_S = 10.0
CLOSE_DEADLINE_S = 3.0
INITIAL_BACKOFF_S = 1.0
MAX_BACKOFF_S = 30.0


def _disconnect(client) -> None:
    try:
        # The close handshake waits for the peer's reply, so it needs a deadline
        # of its own.
        with _fetch.deadline(CLOSE_DEADLINE_S, "OBS") as watchdog:
            client.watch(watchdog)
            client.disconnect()
    except Exception:
        log.debug("OBS disconnect failed", exc_info=True)


@register("obs_status")
class OBSStatusOverlay(CornerTextOverlay):
    """Show current OBS scene + dropped-frames count in a screen corner.

    Polls the OBS websocket every `refresh_s` seconds from a background
    thread; the foreground render reads the cached string so a slow OBS
    response can't block the playlist. If the connection drops the
    overlay shows ``OBS OFFLINE`` until it reconnects."""

    HELP = "OBS Studio current scene + dropped-frame count (OBS WebSocket)."
    PARAM_HELP = {
        "host": "OBS WebSocket host.",
        "port": "OBS WebSocket port.",
        "password": "OBS WebSocket password (if auth is enabled).",
        "show_dropped": "Append the dropped-frame count to the status line.",
    }

    def __init__(
        self,
        host: str = "localhost",
        port: int = 4455,
        password: str = "",
        show_dropped: bool = True,
        corner: str = "bottom-right",
        fg_color: str = "light green",
        bg_color: str = "black",
        refresh_s: float = 2.0,
    ):
        if not OBSWS_AVAILABLE:
            raise RuntimeError(
                "obs_status overlay requires obsws-python (uv tool install --force 'c64cast[all]')"
            )
        # A short refresh_s makes the corner-text base pick up a change to the
        # cached string promptly; the OBS poll runs at its own cadence on the
        # background thread.
        super().__init__(corner=corner, fg_color=fg_color, bg_color=bg_color, refresh_s=0.5)
        self.host = host
        self.port = int(port)
        self.password = password
        self.show_dropped = bool(show_dropped)
        self.poll_interval = float(refresh_s)
        self._lines: list[str] = ["OBS ..."]
        self._lines_lock = threading.Lock()
        self._poll = PollThread(self._worker, name="obs-status", manual=True, join_timeout=1.0)

    def _connect(self):
        assert _obs_client is not None
        return _obs_client.BoundedReqClient(
            host=self.host, port=self.port, password=self.password, timeout=READ_TIMEOUT_S
        )

    def _poll_once(self, client) -> list[str]:
        scene_resp = client.get_current_program_scene()
        scene = getattr(scene_resp, "current_program_scene_name", None) or getattr(
            scene_resp, "scene_name", "?"
        )
        lines = [str(scene).upper()[:14]]
        if self.show_dropped:
            stats = client.get_stats()
            dropped = (getattr(stats, "output_skipped_frames", 0) or 0) + (
                getattr(stats, "render_skipped_frames", 0) or 0
            )
            lines.append(f"DROP {int(dropped):>4}")
        return lines

    def _worker(self, stop: threading.Event) -> None:
        # The client belongs to this thread alone: a connect still in flight
        # when teardown's bounded join gives up lands after teardown has
        # returned, and only this thread is left to close it.
        client = None
        backoff = INITIAL_BACKOFF_S
        try:
            while not stop.is_set():
                try:
                    with _fetch.deadline(EXCHANGE_DEADLINE_S, "OBS") as watchdog:
                        if client is None:
                            client = self._connect()
                        else:
                            client.watch(watchdog)
                        lines = self._poll_once(client)
                    backoff = INITIAL_BACKOFF_S
                    with self._lines_lock:
                        self._lines = lines
                except Exception as e:
                    log.debug("OBS poll failed: %s", e)
                    with self._lines_lock:
                        self._lines = ["OBS OFFLINE"]
                    if client is not None:
                        _disconnect(client)
                        client = None
                    backoff = min(backoff * 2.0, MAX_BACKOFF_S)
                stop.wait(timeout=max(self.poll_interval, backoff))
        finally:
            if client is not None:
                _disconnect(client)

    def setup(self, api, scene):
        self._poll.start()

    def compute_strings(self, t: float) -> list[str] | None:
        with self._lines_lock:
            return list(self._lines)

    def teardown(self, api, scene):
        self._poll.stop()
        super().teardown(api, scene)
