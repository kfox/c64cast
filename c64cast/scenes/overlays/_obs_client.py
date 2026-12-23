"""obsws-python's request client over a socket this package opened.

obsws-python connects inside its constructor, through websocket-client, so no
caller can reach the socket until the peer has finished the handshake, and
neither library limits how much one message may hold. Here the socket is opened
under `_fetch.deadline`, which can end any read on it, and stops at
`MAX_EXCHANGE_BYTES`.

Without the ``obs`` extra the module still imports, with `OBSWS_AVAILABLE`
false and nothing in it usable.
"""

from __future__ import annotations

import json
import logging
import socket
from typing import Any

from urllib3.util import make_headers

from . import _fetch

log = logging.getLogger(__name__)

try:
    import websocket as _websocket_module
    import websocket._url as _websocket_url_module
    from obsws_python import baseclient as _baseclient
    from obsws_python import reqs as _reqs

    websocket: Any = _websocket_module
    websocket_url: Any = _websocket_url_module
    ObsClient: Any = _baseclient.ObsClient
    ReqClient: Any = _reqs.ReqClient
    OBSWS_AVAILABLE = True
except ImportError:
    websocket = websocket_url = None
    ObsClient = ReqClient = object
    OBSWS_AVAILABLE = False

MAX_EXCHANGE_BYTES = 1024 * 1024
_DEFAULT_PROXY_PORT = 80


class BoundedReqClient(ReqClient):
    def __init__(self, *, host: str, port: int, password: str, timeout: float):
        # ReqClient's own constructor builds an ObsClient, which connects.
        self.logger = log
        self.base_client = _BoundedObsClient(host, port, password, timeout)
        try:
            self.base_client.open()
            self.base_client.authenticate()
        except Exception as e:
            self.base_client.ws.shutdown()
            # A server that is not OBS has its whole error page in the message.
            log.error(
                "cannot connect to OBS at %s:%s: %s: %.300r", host, port, type(e).__name__, str(e)
            )
            raise

    def disconnect(self) -> None:
        # websocket-client's close() leaves the socket open once the peer has
        # sent a close frame, as OBS does when it quits.
        super().disconnect()
        self.base_client.ws.shutdown()

    def watch(self, watchdog: _fetch.Watchdog) -> None:
        """Put the open connection under a new exchange's limits."""
        sock = self.base_client.ws.sock
        assert isinstance(sock, _CappedSocket)
        sock.received = 0
        watchdog.watch(sock)


class _BoundedObsClient(ObsClient):
    def __init__(self, host: str, port: int, password: str, timeout: float):
        # ObsClient's own constructor connects with no way to pass a socket, and
        # logs the password at INFO.
        self.logger = log
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self.subs = 0
        self.ws = websocket.WebSocket()

    def open(self) -> None:
        url = f"ws://{self.host}:{self.port}"
        # A redirect would be followed over a socket opened by websocket-client,
        # outside both limits.
        self.ws.connect(url, socket=_open_socket(url, self.timeout), redirect_limit=0)
        self.server_hello = json.loads(self.ws.recv())


def _open_socket(url: str, timeout: float) -> _CappedSocket:
    # websocket-client honors http_proxy only for a socket it opens itself.
    host, port, _, is_secure = websocket_url.parse_url(url)
    proxy_host, proxy_port, proxy_auth = websocket_url.get_proxy_info(host, is_secure)
    if proxy_host:
        conn = _fetch.WatchedConnection(
            proxy_host, proxy_port or _DEFAULT_PROXY_PORT, timeout=timeout
        )
        credentials = make_headers(proxy_basic_auth=":".join(proxy_auth)) if proxy_auth else None
        conn.set_tunnel(host, port, headers=credentials)
    else:
        conn = _fetch.WatchedConnection(host, port, timeout=timeout)
    conn.connect()
    sock = _CappedSocket(fileno=conn.sock.detach())
    sock.settimeout(timeout)
    return sock


class _CappedSocket(socket.socket):
    received = 0

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        data = super().recv(bufsize, flags)
        self.received += len(data)
        if self.received > MAX_EXCHANGE_BYTES:
            raise _fetch.BodyLimitExceeded(f"OBS sent over {MAX_EXCHANGE_BYTES} bytes")
        return data
