"""TeensyROM+ (TR) control client: framing for the TR remote protocol over
either USB serial or raw TCP.

The TR firmware exposes a small token protocol (see SensoriumEmbedded/
TeensyROM `Source/Teensy/SerUSBIO.ino` + `FileTransfer.ino`). Unlike the
Ultimate's split socket-DMA/REST design, ONE byte stream carries every
command, and every command is acknowledged (`AckToken 0x64CC` / `FailToken
0x9B7F`). c64cast uses this subset:

  * **WriteC64Mem `0x64FB`** — sequential DMA write into C64 address space.
    The hot path, and the only one unless `[teensyrom].dma_slicing` turns
    slicing on.
  * **WriteC64Spans `0x64FC`** — up to 64 spans in one command, DMA'd in
    slices of at most `slice_bytes` with the 6510 running for `gap_us` between
    them, so no single halt outlasts what an NMI or raster IRQ can absorb.
    TR+ firmware v0.9+; `probe_spans` detects it at connect unless
    `[teensyrom].dma_slicing` is `off`, the default.
  * **WriteREU `0x64FA`** — copy host data straight into the TR+'s REU
    emulation memory, off the C64 bus (the Ultimate's REUWRITE, with a
    handshake). Answers only while REU emulation runs: Special IO set to an
    REU and a program launched with it. `probe_reu` asks for its size.
  * **ReadC64Mem `0x64FD`** — sequential DMA read back (addr + len -> ack ->
    `len` data bytes). Backs `read_memory`. Added in the same cycle-clean
    firmware that made WriteC64Mem safe over a running interpreter (TR+ fw
    v0.7.2.5); older builds NAK/timeout it, so the backend probes at connect.
  * **Reset `0x64EE`** — reset the C64 (boots to the TR menu). Responds with
    a text line, not a binary ack.
  * **PostFile `0x64BB`** — upload a file to SD/USB. Requires the TR menu to
    be the active handler.
  * **LaunchFile `0x6444`** — launch a file already on storage.
  * **FWCheck `0x64E0` / Ping `0x6455`** — liveness + firmware-type probe.

Wire byte order is asymmetric — see `TRClient._u16` / `_read_token`.

The TR also emits unsolicited status text/tokens around reset + menu
transitions; `TRClient._drain_stale` clears those before control commands so
they aren't misread as an ack. The menu's SID-load tokens (GoodSID after a
reset boots it) can arrive at any point, so `TRClient._read_token` skips them
wherever a reply is read.

Two transports share the framing via the `TRTransport` byte-I/O interface:
`SerialTransport` (pyserial, the `tr` extra) and `TcpTransport` (stdlib
socket, port 2112). pyserial is imported lazily so the module loads without
the extra installed.

See docs/architecture/hardware-io.md#teensyrom_dmapy--teensyrom-link-errors--the-launcher-upload-race.
"""

from __future__ import annotations

import contextlib
import enum
import logging
import socket
import struct
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from .backend import printable_device_text

log = logging.getLogger(__name__)

DEFAULT_TCP_PORT = 2112
DEFAULT_BAUD = 2_000_000  # 2 Mbaud 8N1, per the firmware author

# Protocol tokens (Common_Defs.h).
TOK_WRITE_C64_MEM = 0x64FB
TOK_WRITE_C64_SPANS = 0x64FC
TOK_WRITE_REU = 0x64FA
TOK_SAMPLE_WATCH = 0x64F9
TOK_READ_C64_MEM = 0x64FD
TOK_RESET_C64 = 0x64EE
TOK_LAUNCH_FILE = 0x6444
TOK_POST_FILE = 0x64BB
TOK_DELETE_FILE = 0x64CF
TOK_PING = 0x6455
TOK_FW_CHECK = 0x64E0
TOK_ACK = 0x64CC
TOK_FAIL = 0x9B7F
TOK_RETRY = 0x9B7E
TOK_BAD_SID = 0x9B80
TOK_GOOD_SID = 0x9B81
TOK_FW_MINIMAL = 0x64E1
TOK_FW_FULL = 0x64E2

# PostFile / LaunchFile storage selector (RegMenuTypes). PostFile supports
# USB + SD only; Teensy (RegMenuTypes 2) is launch-target-only.
DRIVE_USB = 0
DRIVE_SD = 1

# Hard ceiling on a single drain_text() call, independent of the quiet-window
# reset both transports do on every byte that arrives: a device trickling
# bytes faster than quiet_s forever would otherwise hold TRClient._lock, which
# every write/read command also needs.
_DRAIN_MAX_S = 5.0
_DRAIN_MAX_BYTES = 65536

# WriteC64Spans limits (C64Spans.h). The header carries slice bytes and gap as
# one byte each. $DE00-$DFFF is the cartridge's own IO1/IO2, which the firmware
# refuses as a span target.
SPANS_MAX = 64
SPANS_MAX_SLICES = 1024
SPANS_MAX_TOTAL = 0x10000
SPANS_FIELD_MAX = 0xFF
# A sliced 4 KiB command holds the link ~15 ms, and the audio worker's ring
# writes queue behind it (a fifth of slots late on bitmap video); 1 KiB keeps
# every slot on time for ~0.4 ms more per extra command.
SPANS_SEGMENT_BYTES = 1024
SPANS_IO_START = 0xDE00
SPANS_IO_END = 0xE000

# After a command fails part way, the firmware waits up to 500 ms for each byte
# it is still owed (SerialTimoutMillis) before it answers FailToken, and after
# WriteC64Spans it then discards input until a second passes with nothing
# arriving; anything sent before both run out is thrown away or misread. Quiet
# this long from the sender's last byte covers both.
_RESYNC_QUIET_S = 1.6
# The silence a resync still waits for when the sender's last byte is long past,
# so a reply already on its way is read here rather than by the next command.
_RESYNC_MIN_QUIET_S = 0.2
# What a resync waits from the sender's last byte on a link judged dead: the
# firmware's 500 ms wait for an owed byte, and a margin, so the next command is
# not taken as the rest of a frame the dead link delivered in part.
_RESYNC_DEAD_QUIET_S = 0.6
# What the firmware prints with the FailToken it sends when an owed byte did not
# arrive in time (SerialAvailabeTimeout). The rest of what the host sent may
# still be on its way, and reaches the dispatcher as commands.
_FIRMWARE_TIMEOUT_TEXT = "Timeout!"
# How long a WriteC64Spans job may run once its payload has arrived:
# DMA_SPANS_CEILING_mS (DMAControl.c), C64SlicesMax * 5 + 1000 ms, plus a margin
# for the payload's delivery and the firmware's millis() under-counting a long
# job. Its reply can come this long after the client's io_timeout gave up on it.
_SPANS_JOB_CEILING_S = (SPANS_MAX_SLICES * 5 + 1000) / 1000 + 0.5
# How long after WriteC64Spans' token the firmware may still take the next
# bytes as its header: it waits out a stalled header until SpansCeilingmS(sizeof
# List) (SerUSBIO.ino), 500 * 10 + 256 / 2 ms, then discards until a second
# passes with nothing arriving; plus a margin. The resync's wait from the last
# byte sent is far shorter, so a header that did not go out sets this instead.
_SPANS_HEADER_WAIT_S = (500 * 10 + SPANS_MAX * 4 // 2 + 1000) / 1000 + 0.3
# WriteREU's header: REU offset and data length, three bytes each.
_REU_FIELD_BYTES = 3
_REU_HEADER_BYTES = 2 * _REU_FIELD_BYTES
REU_FIELD_MAX = (1 << (8 * _REU_FIELD_BYTES)) - 1


def _reu_write_ceiling_s(data_bytes: int) -> float:
    """How long after WriteREU's token the firmware may still be receiving it,
    and so still owe a reply: SpansCeilingmS(sizeof Head + Len) (SerUSBIO.ino),
    then its discard until a second passes with nothing arriving; plus a
    margin."""
    return (500 * 10 + (_REU_HEADER_BYTES + data_bytes) // 2 + 1000) / 1000 + 0.3


_REU_HEADER_WAIT_S = _reu_write_ceiling_s(0)
# The firmware's refusal of a zero-span header (SerUSBIO.ino), which only
# firmware carrying WriteC64Spans can produce.
_SPANS_COUNT_REFUSAL = "Want 1 to 64 spans"
# WriteC64Spans header flag (C64Spans.h): start each slice on the cycle after
# the C64 writes the store address the first span-list entry names. Firmware
# without it refuses any flag before checking the span count.
SPANS_FLAG_LOCK_TO_STORE = 0x01
_SPANS_FLAGS_REFUSAL = "Flags must be 0"
# Its refusal of a locked header, and SampleWatch's, while another user (a
# cartridge's handler) holds the board's one bus snoop.
SNOOP_IN_USE = "Bus snoop in use"
# Its refusals at the token, when another DMA user holds the bus.
_SPANS_BUS_HELD = ("REU emulation is running", "C64 is paused")


@dataclass(frozen=True)
class SampleWatchStats:
    """What `TRClient.sample_watch` counted since the call before it: the
    intervals between consecutive watched stores and the ARM cycles they
    spanned, the longest one, and the locked WriteC64Spans slices that did and
    did not find a store to start on."""

    intervals: int
    interval_cycles: int
    longest_cycles: int
    locked_slices: int
    unlocked_slices: int
    cpu_hz: int

    def lost_ticks(self, period_s: float) -> float:
        """Stores that should have happened in the time counted and did not,
        for a store every `period_s` seconds."""
        if not self.cpu_hz:
            return 0.0
        return self.interval_cycles / self.cpu_hz / period_s - self.intervals


_SAMPLE_WATCH_REPLY = struct.Struct("<IQIIII")


@dataclass(frozen=True)
class ReuProbe:
    """What `TRClient.probe_reu` found: the REU's size in bytes while REU
    emulation runs, else None and the firmware's reason."""

    size: int | None
    detail: str


class SpansProbe(enum.Enum):
    """What `TRClient.probe_spans` learned about WriteC64Spans."""

    ABSENT = "absent"
    READY = "ready"
    # The command exists, but REU emulation or a pause holds the bus, so it is
    # refused at its token until that ends.
    HELD = "held"


def span_touches_cart_io(addr: int, length: int) -> bool:
    """True when [addr, addr+length) overlaps $DE00-$DFFF, which WriteC64Spans
    refuses and WriteC64Mem has to carry instead."""
    return addr < SPANS_IO_END and addr + length > SPANS_IO_START


def _encode_path(path: str) -> bytes:
    """NUL-terminated path bytes for the wire, as delete_file/post_file/
    launch_file all frame it. Validated here so a bad path raises the same
    TRError family every caller in this module already expects, instead of
    a bare UnicodeEncodeError (non-ASCII) or a wire-level desync (an embedded
    NUL truncates the device's parse early, leaving the rest of the encoded
    path as extra bytes that misalign whatever command follows)."""
    if "\x00" in path:
        raise TRError(f"TR path must not contain an embedded NUL: {path!r}")
    try:
        return path.encode("ascii") + b"\x00"
    except UnicodeEncodeError as e:
        raise TRError(f"TR paths must be ASCII: {path!r}") from e


class TRError(Exception):
    """Raised when the TR can't be reached, a command is NAK'd (FailToken),
    or a reply is malformed/times out. The CLI surfaces a user-actionable
    message (parallel to socket_dma.SocketDMAError on the Ultimate side)."""


class TRNak(TRError):
    """The firmware refused a command with FailToken or RetryToken. It sends
    that refusal once it has finished with the command, so the link is still
    in step: the next command needs no resync. A FailToken that comes with the
    firmware's ``Timeout!`` is not one: it gave up on bytes the host sent, and
    those are raised as a plain ``TRError``."""


class TRBusyError(TRNak):
    """Raised when the TR rejects a command because it's busy — a program is
    running, or the menu handler isn't active (the firmware replies "Busy!").
    A distinct subclass so callers can tell "try again from the menu / stop the
    running program" apart from a hard failure."""


class TRSpansRefused(TRNak):
    """WriteC64Spans was refused before anything was sent beyond its token,
    because another DMA user holds the bus (REU emulation running, or the C64
    paused). Nothing was written and the firmware is ready for its next
    command, so the caller can carry the same write with WriteC64Mem."""


class _ReuTokenUnanswered(TRError):
    """WriteREU's token got no reply, or one that is not WriteREU's: firmware
    that predates the command answers it with text."""


class TRTransport(ABC):
    """Byte-level link to a TR. Implementations guarantee `recv_exact` blocks
    until exactly n bytes arrive or the io timeout elapses (the ack handshake
    depends on it)."""

    # True when the last drain_text stopped at its hard cap (_DRAIN_MAX_S or
    # _DRAIN_MAX_BYTES) rather than on its quiet window. The text it returns
    # cannot say so: a flood of control bytes sanitizes to an empty string.
    drain_capped: bool = False

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def send_all(self, data: bytes) -> None: ...

    @abstractmethod
    def recv_exact(self, n: int) -> bytes: ...

    @abstractmethod
    def drain_text(self, quiet_s: float = 0.2) -> str:
        """Read whatever bytes are currently available (e.g. a text status
        line from Reset/Ping), stopping after `quiet_s` of silence. Best
        effort — never raises on timeout, returns what it got. Implementations
        sanitize the result (printable characters only) before returning it —
        this text reaches exception messages and log records, and the device
        is a LAN/USB peripheral in the trust model, not a fully trusted
        source."""
        ...

    @abstractmethod
    def close(self) -> None: ...

    def reopen(self) -> bool:
        """Open a new connection to the same device in place of this one,
        then drop the old one, so nothing still on its way down the old one
        can be read. False, the default, where a new connection would read
        the same stream."""
        return False

    def _hit_drain_cap(self) -> None:
        self.drain_capped = True
        log.warning(
            "teensyrom: drain_text hit its hard cap (%.1fs / %d bytes) — "
            "a misbehaving device may be flooding the link",
            _DRAIN_MAX_S,
            _DRAIN_MAX_BYTES,
        )

    @property
    @abstractmethod
    def description(self) -> str: ...

    @property
    def serial_number(self) -> str | None:
        """Best-effort per-unit hardware identifier, or None if this
        transport doesn't have one (a TCP-attached board offers none) or it
        isn't currently resolvable. Default: None; SerialTransport overrides
        it. A property (not abstract) so a future transport doesn't have to
        implement it just to be a TRTransport."""
        return None


# The TeensyROM is a Teensy 4.1 USB-CDC device under PJRC's vendor id 0x16C0;
# the TeensyROM firmware's USB type reports product id 0x0489. (VID, PID) is
# the only stable cross-platform key — macOS names the node
# /dev/cu.usbmodem<serial>, Linux /dev/ttyACM*, Windows COM<N>. The USB product
# string ("TeensyROM") is a fallback match only: Windows' generic usbser.sys
# driver drops it, leaving product None and description "USB Serial Device
# (COMn)".
_TEENSY_USB_VID = 0x16C0
_TEENSYROM_USB_PID = 0x0489
_TEENSYROM_PRODUCT_NAME = "teensyrom"  # matched case-insensitively


def _is_teensyrom_port(info: object) -> bool:
    """True if a pyserial ``ListPortInfo`` describes an attached TeensyROM.

    Pure + duck-typed (reads only ``.vid``/``.pid``/``.product``/``.description``)
    so it is unit-testable without hardware. Primary key is the (VID, PID) pair;
    a case-insensitive "teensyrom" product/description substring is accepted as a
    fallback for platforms that expose the USB product string."""
    vid = getattr(info, "vid", None)
    pid = getattr(info, "pid", None)
    if vid == _TEENSY_USB_VID and pid == _TEENSYROM_USB_PID:
        return True
    for text in (getattr(info, "product", None), getattr(info, "description", None)):
        if text and _TEENSYROM_PRODUCT_NAME in text.lower():
            return True
    return False


def _list_comports() -> list[Any]:
    """Enumerate serial ports via pyserial, returning ``ListPortInfo``-like
    objects (typed ``Any`` — pyserial ships no types and the matcher reads the
    fields via getattr). Best-effort: returns [] if pyserial (the ``tr`` extra)
    is missing or enumeration fails. Isolated behind this helper so tests can
    inject fake ports without requiring the extra to be installed."""
    try:
        from serial.tools import list_ports  # lazy: only the serial transport needs it
    except ImportError as e:
        log.debug("TR serial auto-detect: pyserial unavailable: %s", e)
        return []
    try:
        return list(list_ports.comports())
    except Exception as e:  # pragma: no cover - defensive; comports enumerates the OS
        log.debug("TR serial auto-detect: comports() failed: %s", e)
        return []


def autodetect_serial_port() -> str | None:
    """Best-effort: find the attached TeensyROM's USB-serial device path.

    Cross-platform via pyserial's ``list_ports.comports()`` (macOS
    /dev/cu.usbmodem*, Linux /dev/ttyACM*, Windows COMn) — each entry already
    carries the resolved device path plus USB (VID, PID) and product metadata, so
    no per-platform node resolution is needed. Returns the device of the first
    matching board, or None when pyserial is missing, no TeensyROM is attached,
    or none matches (the caller then falls back to requiring an explicit
    ``[teensyrom].serial_port``). Never raises."""
    found: list[str] = sorted(str(p.device) for p in _list_comports() if _is_teensyrom_port(p))
    if not found:
        return None
    if len(found) > 1:
        log.warning(
            "TR serial auto-detect: multiple TeensyROM boards attached (%s) — using "
            "%s; set [teensyrom].serial_port to pick a specific one",
            found,
            found[0],
        )
    return found[0]


def usb_serial_number(port: str) -> str | None:
    """Best-effort: the USB serial number pyserial reports for `port`, or None
    if the port isn't currently enumerated or the OS/driver doesn't expose one
    (e.g. Windows' generic usbser.sys). Unlike the device path (which macOS
    derives from the serial number but Linux/Windows don't — `/dev/ttyACM0`,
    `COM3`), the USB serial number is a genuine per-board hardware identifier,
    stable across replugs and across which physical machine the cartridge is
    currently seated in. Used by :mod:`c64cast.audio.dac_calibration` to key a
    per-cartridge calibration file. Never raises."""
    for p in _list_comports():
        if str(getattr(p, "device", None)) == port:
            sn = getattr(p, "serial_number", None)
            return str(sn) if sn else None
    return None


class SerialTransport(TRTransport):
    """USB-serial link via pyserial (the ``tr`` extra). 2 Mbaud 8N1."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD, io_timeout: float = 2.0):
        self.port = port
        self.baud = baud
        self.io_timeout = io_timeout
        self._ser: object | None = None

    def connect(self) -> None:
        try:
            import serial  # lazy: only needed for the serial transport
        except ImportError as e:
            raise TRError(
                "pyserial is not installed — install the 'tr' extra "
                "(uv tool install --force 'c64cast[all]') to use the TeensyROM serial "
                "transport."
            ) from e
        try:
            self._ser = serial.Serial(
                self.port,
                baudrate=self.baud,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=self.io_timeout,
                write_timeout=self.io_timeout,
            )
        except serial.SerialException as e:
            raise TRError(
                f"could not open serial port {self.port!r}: {e}. Check the "
                "USB cable to the TR's micro-USB-B port and the port name."
            ) from e

    def send_all(self, data: bytes) -> None:
        assert self._ser is not None
        self._ser.write(data)  # type: ignore[attr-defined]
        self._ser.flush()  # type: ignore[attr-defined]

    def recv_exact(self, n: int) -> bytes:
        assert self._ser is not None
        buf = bytearray()
        deadline = time.monotonic() + self.io_timeout
        while len(buf) < n:
            chunk = self._ser.read(n - len(buf))  # type: ignore[attr-defined]
            if chunk:
                buf.extend(chunk)
            # Checked every iteration, not only on an empty chunk: a link
            # trickling one byte per read() would otherwise never trip it and
            # would hold TRClient._lock past the ABC's io-timeout contract.
            if len(buf) < n and time.monotonic() > deadline:
                raise TRError(f"serial read timed out ({len(buf)}/{n} bytes)")
        return bytes(buf)

    def drain_text(self, quiet_s: float = 0.2) -> str:
        assert self._ser is not None
        buf = bytearray()
        hard_deadline = time.monotonic() + _DRAIN_MAX_S
        quiet_deadline = time.monotonic() + quiet_s
        # read() blocks up to self._ser.timeout — io_timeout (2s) from
        # __init__ — so without this override the common "nothing to drain"
        # case stalls a full io_timeout on every command instead of quiet_s.
        prev_timeout = self._ser.timeout  # type: ignore[attr-defined]
        self._ser.timeout = quiet_s  # type: ignore[attr-defined]
        self.drain_capped = False
        try:
            while time.monotonic() < quiet_deadline:
                if time.monotonic() > hard_deadline or len(buf) >= _DRAIN_MAX_BYTES:
                    self._hit_drain_cap()
                    break
                # read(64) would wait out the whole quiet_s for 64 bytes when
                # fewer arrive, so every burst would double the silence waited.
                waiting = self._ser.in_waiting  # type: ignore[attr-defined]
                chunk = self._ser.read(max(1, min(64, waiting)))  # type: ignore[attr-defined]
                if chunk:
                    buf.extend(chunk)
                    quiet_deadline = time.monotonic() + quiet_s
        finally:
            self._ser.timeout = prev_timeout  # type: ignore[attr-defined]
        return printable_device_text(buf.decode("ascii", errors="replace"))

    def close(self) -> None:
        if self._ser is not None:
            with contextlib.suppress(Exception):
                self._ser.close()  # type: ignore[attr-defined]
            self._ser = None

    @property
    def description(self) -> str:
        return f"serial {self.port}@{self.baud}"

    @property
    def serial_number(self) -> str | None:
        return usb_serial_number(self.port)


class TcpTransport(TRTransport):
    """Raw-TCP link to the TR's TCP listener (port 2112). No extra dep."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_TCP_PORT,
        connect_timeout: float = 5.0,
        io_timeout: float = 2.0,
    ):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.io_timeout = io_timeout
        self._sock: socket.socket | None = None

    def connect(self) -> None:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        except OSError as e:
            raise TRError(
                f"could not connect to {self.host}:{self.port}: {e}. Enable "
                "'Enable TCP Listener' in the TR setup and reboot it."
            ) from e
        sock.settimeout(self.io_timeout)
        # No Nagle — small ack-gated commands must ship immediately.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock

    def reopen(self) -> bool:
        old = self._sock
        self.connect()
        if old is not None:
            with contextlib.suppress(OSError):
                old.close()
        return True

    def send_all(self, data: bytes) -> None:
        assert self._sock is not None
        self._sock.sendall(data)

    def recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        # Each recv() gets a fresh io_timeout budget from the socket's
        # settimeout(), so a peer delivering one byte per window would never
        # trip a per-call TimeoutError. Tracked as a cumulative deadline.
        deadline = time.monotonic() + self.io_timeout
        while len(buf) < n:
            try:
                chunk = self._sock.recv(n - len(buf))
            except TimeoutError as e:
                raise TRError(f"tcp read timed out ({len(buf)}/{n} bytes)") from e
            if not chunk:
                raise TRError("tcp socket closed mid-read")
            buf.extend(chunk)
            if len(buf) < n and time.monotonic() > deadline:
                raise TRError(f"tcp read timed out ({len(buf)}/{n} bytes)")
        return bytes(buf)

    def drain_text(self, quiet_s: float = 0.2) -> str:
        assert self._sock is not None
        buf = bytearray()
        hard_deadline = time.monotonic() + _DRAIN_MAX_S
        prev = self._sock.gettimeout()
        self._sock.settimeout(quiet_s)
        self.drain_capped = False
        try:
            while True:
                if time.monotonic() > hard_deadline or len(buf) >= _DRAIN_MAX_BYTES:
                    self._hit_drain_cap()
                    break
                try:
                    chunk = self._sock.recv(64)
                except (TimeoutError, OSError):
                    break
                if not chunk:
                    break
                buf.extend(chunk)
        finally:
            self._sock.settimeout(prev)
        return printable_device_text(buf.decode("ascii", errors="replace"))

    def close(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None

    @property
    def description(self) -> str:
        return f"tcp {self.host}:{self.port}"


class TRClient:
    """Frames TR protocol commands over a `TRTransport`. Thread-safe *per
    command*: a lock serializes each command's own send+ack so render and
    audio threads can't interleave their own commands on the wire (mirrors
    SocketDMAClient's per-command mutex).

    That guarantee stops at the ack. The TR can keep streaming unsolicited
    chatter after a command's ack is read and the lock released (see the
    launcher-upload race in docs/architecture/hardware-io.md), and a
    different thread's next command can consume that stray chatter. Code
    that reaches into `self.transport` directly, instead of through a locked
    TRClient method, reopens exactly that gap — use `drain_after_command`
    rather than touching the transport post-command.

    Every memory write is acknowledged, so there is no separate flush step —
    by the time `write_segment` returns, the TR has executed the write."""

    # Cap a single WriteC64Mem segment. The 16-bit length field allows 65535,
    # but bounding segment size keeps a transient failure cheap to retry and
    # keeps the ack cadence regular. write_memory_file splits larger blobs.
    MAX_SEGMENT_BYTES = 4096

    def __init__(self, transport: TRTransport):
        self.transport = transport
        self._lock = threading.Lock()
        self._latencies: deque[float] = deque(maxlen=256)
        self.firmware = "unknown"  # "full" | "minimal" | "unknown"
        # Set when a command left the link out of step; see _command.
        self._out_of_step = False
        # Set while the link looks dead; see _resync.
        self._judged_dead = False
        # Set when this command's send raised an OSError; see _command.
        self._send_failed = False
        # When the last byte went to the transport (time.monotonic()).
        self._last_send = float("-inf")
        # When a reply the firmware may still send is due by, if later than
        # the resync's wait from the last send (time.monotonic()).
        self._reply_due = float("-inf")
        # Set once a WriteC64Spans has sent past its token, whose failure the
        # firmware follows with its one-second discard; see _resync.
        self._discard_owed = False

    def connect(self) -> None:
        """Open the transport and best-effort probe the firmware type.

        The transport opening is the real liveness gate (it raises TRError on
        failure). The FWCheck probe is best-effort — a minimal/older build
        may not answer it, which must not fail the connection."""
        self.transport.connect()
        # Clear any banner/boot chatter left in the buffer before probing.
        self._drain_stale()
        try:
            with self._command():
                self.firmware = self._fw_check_unlocked()
        except TRError:
            self.firmware = "unknown"
        log.info(
            "teensyrom: connected via %s (firmware: %s)", self.transport.description, self.firmware
        )

    def close(self) -> None:
        with self._lock:
            self.transport.close()

    @contextlib.contextmanager
    def _command(self) -> Iterator[None]:
        """Hold the lock for one command, and put the link back in step first
        when an earlier command left it out of step.

        A command that fails part way can leave the firmware owed the rest of
        a frame, which it then fills from the next command's bytes and writes
        to C64 memory, or leave a reply on its way that the next command would
        read as its own and put every later command one reply behind: a send
        an ``OSError`` or a ``KeyboardInterrupt`` cut short, or a reply that
        timed out or came back malformed. So anything leaving a command marks
        the link out of step except a ``TRNak``, which the firmware sends once
        it is done with the command, and the next command calls ``_resync``
        before it sends."""
        with self._lock:
            heard = True
            self._send_failed = False
            try:
                if self._out_of_step:
                    heard = self._resync()
                yield
            except TRNak:
                self._judged_dead = False
                self._reply_due = float("-inf")
                raise
            except BaseException:
                self._out_of_step = True
                if not heard and self._send_failed:
                    self._judged_dead = True
                raise
            self._judged_dead = False
            self._reply_due = float("-inf")

    def _resync(self) -> bool:
        """Under the caller's lock, wait until the firmware has given up on
        anything it was still owed and has sent any reply it still had,
        discarding what arrives. True when the device sent anything.

        The wait is ``_RESYNC_QUIET_S`` from the last byte sent, not from now,
        so a command that already timed out waiting on its reply has spent
        most of it, and then at least ``_RESYNC_MIN_QUIET_S`` of silence. Once
        a resync has heard nothing and the command after it failed as well,
        on a send the transport could not finish, the link is judged dead and
        the wait from the last byte sent shrinks to ``_RESYNC_DEAD_QUIET_S``,
        the firmware's wait for an owed byte, until the device next answers or
        a command completes: a link that has stopped accepting sends times
        each one out just after its last bytes went, and would otherwise add
        the whole wait to every failed command. A command whose reply the
        firmware may send later than that sets ``_reply_due``, and the wait
        runs until then instead. A WriteC64Spans that failed past its token
        is followed by the firmware's discard, which the short wait does not
        cover, so after one the wait is the whole ``_RESYNC_QUIET_S``, or
        until ``_SPANS_HEADER_WAIT_S`` after the token when its header did not
        all go out.

        A transport that can (TCP) first moves to a new connection, because
        silence on a TCP link does not show a reply is not still on its way: a
        network that stalls holds the replies while the resync hears nothing,
        then delivers them to whatever command comes next. The firmware takes
        a new client only once it has stopped the old one, so the wait still
        runs on the new connection, for the time the firmware may spend on the
        old one before it reads the next command.

        Raises TRError, leaving the link out of step, when a drain begun once
        that wait was over still ends at drain_text's hard cap: the device is
        still sending, so the caller's command would be read as part of
        whatever it is in the middle of, or when the new connection cannot be
        opened."""
        if self.transport.reopen():
            log.debug("teensyrom: opened a new connection to put the link back in step")
        dead = self._judged_dead and not self._discard_owed
        quiet = _RESYNC_DEAD_QUIET_S if dead else _RESYNC_QUIET_S
        stale = ""
        capped = False

        def left() -> float:
            now = time.monotonic()
            return max(quiet - (now - self._last_send), self._reply_due - now)

        # drain_text stops at its own hard cap while bytes keep coming, which
        # can be before a late reply is due, so a drain that got bytes is
        # followed by another until then. One that got none and was not capped
        # heard its silence; a capped one may have got only control bytes.
        while True:
            past_due = left() <= 0
            chunk = self.transport.drain_text(max(left(), _RESYNC_MIN_QUIET_S))
            stale += chunk
            if self.transport.drain_capped:
                capped = True
                if past_due:
                    raise TRError(
                        "TR link never went quiet: the device is still sending, "
                        "so the command was not sent"
                    )
                continue
            if not chunk or left() <= 0:
                break
        self._reply_due = float("-inf")
        self._discard_owed = False
        self._out_of_step = False
        if stale or capped:
            self._judged_dead = False
            log.debug("teensyrom: resync discarded %d bytes: %r", len(stale), stale[:32])
        return bool(stale) or capped

    def leave_out_of_step(self) -> None:
        """Make the next command resync before it sends, for a caller that
        knows the firmware may still send replies this client has no read for."""
        with self._lock:
            self._out_of_step = True

    def _send(self, data: bytes) -> None:
        try:
            self.transport.send_all(data)
        except OSError:
            self._send_failed = True
            raise
        finally:
            self._last_send = time.monotonic()

    # Wire byte order is asymmetric, confirmed on hardware (TeensyROM+
    # v0.7.2.4) and in the firmware source: the TR *reads* command tokens and
    # multi-byte fields MSB-first (dispatcher `(inVal<<8)|read()`, `GetUInt`)
    # but *sends* replies LSB-first (`SendU16` writes `val&0xff` then
    # `val>>8`). Send big-endian, parse replies little-endian — parsed the
    # other way a real Ack (0x64CC, on the wire `CC 64`) reads as 0xCC64 and
    # an executed write looks like a failure.
    @staticmethod
    def _u16(value: int) -> bytes:
        """16-bit big-endian (MSB first) — command tokens + fields."""
        return bytes([(value >> 8) & 0xFF, value & 0xFF])

    @staticmethod
    def _u32(value: int) -> bytes:
        return bytes(
            [(value >> 24) & 0xFF, (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF]
        )

    def _read_token(self) -> int:
        """Read a 16-bit reply token. Replies are little-endian (LSB first).

        The menu sends a SID-load token whenever it loads a SID, which it does
        on its own after a reset boots it, without any command: a run started
        within a second or two of another's closing reset gets it where its
        first replies are due. No command c64cast sends is answered with one."""
        while True:
            lo, hi = self.transport.recv_exact(2)
            tok = lo | (hi << 8)
            if tok not in (TOK_GOOD_SID, TOK_BAD_SID):
                return tok
            log.debug("teensyrom: skipped the menu's SID-load token 0x%04X", tok)

    def _drain_stale(self, quiet_s: float = 0.3) -> None:
        """Discard any unsolicited bytes sitting in the receive buffer before
        a control command. The TR emits boot/menu chatter (e.g. a GoodSID
        token after reset) that would otherwise be misread as the next
        command's ack. NOT used on the write_segment hot path — steady-state
        writing produces exactly one ack per command."""
        stale = self.transport.drain_text(quiet_s)
        if stale:
            log.debug(
                "teensyrom: drained %d stale bytes before command: %r", len(stale), stale[:32]
            )

    def _expect_ack(self, what: str, *, busy_possible: bool = False) -> None:
        """Read a command's ack, or raise the refusal it got instead.

        Only a FailToken or RetryToken without the firmware's ``Timeout!`` is
        a ``TRNak``. ``busy_possible`` is for the reply to a token the
        firmware's dispatcher refuses with ``Busy!`` while a program runs
        (PostFile, DeleteFile); every other command is served while
        busy, so a ``Busy!`` where its reply should be answered a stray
        command and is raised as a plain ``TRError``."""
        tok = self._read_token()
        if tok == TOK_ACK:
            return
        # A rejected command is followed by an error text line ("Busy!", "Not
        # enough room", "Failed to ensure directory"); draining it both resyncs
        # the stream and surfaces the reason.
        detail = self.transport.drain_text(0.15).strip()
        suffix = f" — {detail}" if detail else ""
        if _FIRMWARE_TIMEOUT_TEXT in detail:
            raise TRError(f"{what}: TR timed out receiving the command{suffix}")
        if tok not in (TOK_FAIL, TOK_RETRY):
            raise TRError(f"{what}: unexpected reply 0x{tok:04X} (expected ack){suffix}")
        if "busy" in detail.lower():
            if busy_possible:
                raise TRBusyError(f"{what}: TR busy{suffix}")
            raise TRError(f"{what}: a Busy! this command never gets, from a stray one{suffix}")
        name = "FailToken" if tok == TOK_FAIL else "RetryToken"
        raise TRNak(f"{what}: TR returned {name} (0x{tok:04X}){suffix}")

    def _fw_check_unlocked(self) -> str:
        # Caller (connect) is single-threaded at this point.
        self._send(self._u16(TOK_FW_CHECK))
        tok = self._read_token()
        if tok == TOK_FW_FULL:
            return "full"
        if tok == TOK_FW_MINIMAL:
            return "minimal"
        # A FailToken here is the firmware timing out on the token's second
        # byte, and anything else is not a reply to it: either way what follows
        # is the resync's to discard.
        raise TRError(f"FWCheck: unexpected reply 0x{tok:04X}")

    def write_segment(self, addr: int, data: bytes) -> None:
        """One WriteC64Mem command: token + addr(BE) + len(BE) + data, then
        read and verify the ack. Raises TRError on NAK/timeout."""
        frame = (
            self._u16(TOK_WRITE_C64_MEM) + self._u16(addr & 0xFFFF) + self._u16(len(data)) + data
        )
        with self._command():
            t0 = time.perf_counter()
            self._send(frame)
            self._expect_ack(f"WriteC64Mem ${addr:04X}")
            self._latencies.append(time.perf_counter() - t0)

    def write_spans(
        self,
        spans: Sequence[tuple[int, bytes]],
        slice_bytes: int,
        gap_us: int,
        *,
        lock_store: int | None = None,
    ) -> None:
        """One WriteC64Spans command. Three replies gate it, and each is
        awaited before anything more is sent: the token's (firmware without
        the command answers with text, never an ack, and would parse a header
        sent blind as commands of its own), the span list's, and the landing.

        `slice_bytes` 0 DMAs each span whole. With `lock_store`, each slice
        starts on the cycle after the C64 writes that address, and `gap_us` is
        how long to wait for that write before starting the slice anyway; the
        store's entry takes one of the 64 places in the span list. Raises
        TRError on a refusal, a failed slice, or a reply that never came, and
        OSError on a send or read the transport could not finish; in every
        case the firmware is back at its command dispatcher before the next
        command goes out (see `_close_spans_token` and `_resync`), so that
        command is not read as part of this one."""
        room = SPANS_MAX if lock_store is None else SPANS_MAX - 1
        if not 1 <= len(spans) <= room:
            raise ValueError(f"WriteC64Spans takes 1-{room} spans, got {len(spans)}")
        if not (0 <= slice_bytes <= SPANS_FIELD_MAX and 0 <= gap_us <= SPANS_FIELD_MAX):
            raise ValueError(f"slice_bytes/gap_us must be 0-{SPANS_FIELD_MAX}")
        flags = 0 if lock_store is None else SPANS_FLAG_LOCK_TO_STORE
        entries = len(spans) if lock_store is None else len(spans) + 1
        header = bytes([flags, slice_bytes, gap_us, entries])
        store_entry = b"" if lock_store is None else self._u16(lock_store & 0xFFFF) + self._u16(0)
        span_list = store_entry + b"".join(
            self._u16(addr & 0xFFFF) + self._u16(len(data)) for addr, data in spans
        )
        payload = b"".join(data for _, data in spans)
        first = spans[0][0]
        with self._command():
            t0 = time.perf_counter()
            try:
                self._send(self._u16(TOK_WRITE_C64_SPANS))
                tok = self._read_token()
            except BaseException:
                self._close_spans_token()
                raise
            if tok == TOK_FAIL:
                detail = self.transport.drain_text(0.15).strip()
                if _FIRMWARE_TIMEOUT_TEXT in detail:
                    raise TRError(f"WriteC64Spans ${first:04X}: TR timed out on the token")
                raise TRSpansRefused(f"WriteC64Spans ${first:04X}: bus held — {detail}")
            if tok != TOK_ACK:
                self._close_spans_token()
                raise TRError(f"WriteC64Spans ${first:04X}: unexpected reply 0x{tok:04X}")
            self._discard_owed = True
            try:
                self._send_header_after_token(header + span_list)
                self._expect_ack(f"WriteC64Spans ${first:04X} (spans)")
                self._send(payload)
                # Set once the whole payload is out: a cut one starts no job.
                self._reply_due = time.monotonic() + _SPANS_JOB_CEILING_S
                self._expect_ack(f"WriteC64Spans ${first:04X}")
            except TRNak:
                # A span list or payload the firmware refused part way is
                # followed by its discard of whatever was still owed.
                self._out_of_step = True
                raise
            self._latencies.append(time.perf_counter() - t0)

    def _close_spans_token(self) -> None:
        """End a WriteC64Spans whose token got no usable reply, under the
        caller's lock. Unlike WriteC64Mem, whose frame goes out whole, this
        command is sent in stages, and the firmware may yet act on the token
        (a reply lost to a reset's reboot chatter, say) and wait on a header,
        which would be the next command's bytes. Four zero bytes are a
        zero-span header, refused with nothing owed, and firmware that has
        already dropped the command reads them as one-byte commands it does
        not have, and ignores them. The resync before the next command covers
        the rest."""
        with contextlib.suppress(OSError):
            self._send_header_after_token(bytes(4))

    def _send_header_after_token(
        self, data: bytes, header_wait_s: float = _SPANS_HEADER_WAIT_S
    ) -> None:
        """Send what follows a staged command's token (WriteC64Spans,
        WriteREU), its header first, under the caller's lock, right after the
        token went out. Until it has all gone, the firmware may take the next
        command's bytes as that header, for ``header_wait_s`` after the token,
        so that is when the reply is due until the send completes."""
        self._reply_due = self._last_send + header_wait_s
        self._send(data)
        self._reply_due = float("-inf")

    def probe_spans(self) -> SpansProbe:
        """Does the connected firmware carry WriteC64Spans, and is the bus free
        for it? Sends the token, then a header announcing zero spans, which the
        firmware refuses before anything is owed — so the probe writes no C64
        memory and leaves no discard window behind.

        The header goes out whatever the token's reply was, unless it was a
        FailToken (see `_finish_spans_probe`). Boot chatter after a reset can
        arrive where the reply should be, and the firmware may then act on the
        token *after* the probe has given up on it, waiting on a header that
        would otherwise be the next command's bytes. Four zero bytes are safe
        on every firmware: refused as a header, and ignored as one-byte
        commands by firmware without the command.

        An ack to the token, or the zero-span refusal's text when chatter hid
        the reply, is READY. A FailToken, or the bus-held refusal's text, is
        HELD: the command exists but REU emulation or a pause holds the bus.
        Anything else is ABSENT, which keeps every write on WriteC64Mem. A
        firmware ``Timeout!`` raises TRError instead, since it answers nothing
        about support, unless the token was acked: only firmware carrying the
        command acks it, so that probe is READY and leaves the link out of
        step.

        Anything but a FailToken in the token reply's place owes the zero
        header's refusal, chatter included, since the firmware may act on the
        token after it; when the refusal is not in the drain it may still be
        on its way, and the link is left out of step for the next command's
        resync."""
        with self._command():
            self._drain_stale()
            try:
                self._send(self._u16(TOK_WRITE_C64_SPANS))
                try:
                    tok: int | None = self._read_token()
                except TRError:
                    tok = None
            except BaseException:
                self._close_spans_token()
                raise
            text = self._finish_spans_probe(tok, bytes(4))
            timed_out = _FIRMWARE_TIMEOUT_TEXT in text
            if timed_out and tok != TOK_ACK:
                raise TRError("WriteC64Spans probe: TR timed out on the token")
            if timed_out or (tok != TOK_FAIL and _SPANS_COUNT_REFUSAL not in text):
                self._out_of_step = True
            if tok == TOK_ACK or _SPANS_COUNT_REFUSAL in text:
                return SpansProbe.READY
            if tok == TOK_FAIL or any(reason in text for reason in _SPANS_BUS_HELD):
                return SpansProbe.HELD
            return SpansProbe.ABSENT

    def probe_spans_lock(self) -> bool:
        """Does WriteC64Spans carry the lock-to-store flag (and SampleWatch
        with it)? For firmware `probe_spans` found READY: a zero-span header
        with the flag set is refused for its span count by firmware that knows
        the flag, and for the flag by firmware that does not, with nothing
        owed either way. A FailToken (a held bus) counts as no, and one with
        the firmware's ``Timeout!`` raises TRError, as `probe_spans` does; any
        other answer leaves the link out of step and counts as no too."""
        with self._command():
            self._drain_stale()
            try:
                self._send(self._u16(TOK_WRITE_C64_SPANS))
                tok = self._read_token()
            except BaseException:
                self._close_spans_token()
                raise
            text = self._finish_spans_probe(tok, bytes([SPANS_FLAG_LOCK_TO_STORE, 0, 0, 0]))
            if tok == TOK_FAIL:
                if _FIRMWARE_TIMEOUT_TEXT in text:
                    raise TRError("WriteC64Spans lock probe: TR timed out on the token")
                return False
            if tok != TOK_ACK or _SPANS_COUNT_REFUSAL not in text:
                if _SPANS_FLAGS_REFUSAL not in text:
                    self._out_of_step = True
                return False
            return True

    def _finish_spans_probe(self, tok: int | None, header: bytes) -> str:
        """Send a probe's zero-span header unless the token was refused, under
        the caller's lock, and return the text that answers the probe."""
        # The firmware answers this token with FailToken only on its way back
        # to the dispatcher (a held bus in WriteC64SpansCommand, or a timeout
        # on the token's second byte), and ServiceSerial reads whatever comes
        # next as one-byte commands of its own.
        if tok != TOK_FAIL:
            self._send_header_after_token(header)
        return self.transport.drain_text(0.3)

    def write_reu(self, offset: int, data: bytes) -> None:
        """One WriteREU: copy `data` into REU emulation's memory at `offset`,
        never touching the C64 bus. Three replies gate it, as WriteC64Spans'
        do, and each is awaited before more is sent: the token's (firmware
        without the command answers with text, and would read a header sent
        blind as commands of its own), the header's, and the landing.

        Raises TRNak when REU emulation is not running or the write runs past
        the end of the REU, with nothing written; TRError or OSError on a
        failure part way, after which the bytes that arrived stay in REU
        memory."""
        if not (0 <= offset <= REU_FIELD_MAX and len(data) <= REU_FIELD_MAX):
            raise ValueError(f"WriteREU fields are 0-{REU_FIELD_MAX}")
        header = offset.to_bytes(_REU_FIELD_BYTES, "big") + len(data).to_bytes(
            _REU_FIELD_BYTES, "big"
        )
        what = f"WriteREU ${offset:06X}"
        with self._command():
            t0 = time.perf_counter()
            self._open_reu_write(what)
            token_sent = self._last_send
            self._send_header_after_token(header, _REU_HEADER_WAIT_S)
            self._expect_ack(f"{what} (header)")
            self._discard_owed = True
            try:
                self._send(data)
                self._reply_due = token_sent + _reu_write_ceiling_s(len(data))
                self._expect_ack(what)
            except TRNak:
                self._out_of_step = True
                raise
            self._discard_owed = False
            self._latencies.append(time.perf_counter() - t0)

    def probe_reu(self) -> ReuProbe:
        """Is REU emulation running, and how big is its REU? A WriteREU of
        length 0 at offset 0, which the firmware documents as this probe: it
        writes nothing. Firmware without the command, a TR without the REU and
        REU emulation that is off all answer with a size of None, and the
        firmware's own words in `detail`."""
        with self._command():
            self._drain_stale()
            try:
                size = self._open_reu_write("WriteREU probe")
            except (TRNak, _ReuTokenUnanswered) as e:
                return ReuProbe(None, str(e))
            self._send_header_after_token(bytes(_REU_HEADER_BYTES), _REU_HEADER_WAIT_S)
            self._expect_ack("WriteREU probe (header)")
            self._expect_ack("WriteREU probe")
            return ReuProbe(size, "")

    def _open_reu_write(self, what: str) -> int:
        """Send WriteREU's token under the caller's lock and return the REU
        size its AckToken carries. A FailToken (REU emulation off, no REU on
        this board, the minimal image's Busy!) raises TRNak with nothing owed.
        Anything else, or no reply, is not this command's answer: the firmware
        may yet act on the token, so a zero-length header at offset 0, which
        writes nothing, goes out for it before `_ReuTokenUnanswered` is
        raised, and the resync before the next command drains whatever answers
        it."""
        try:
            self._send(self._u16(TOK_WRITE_REU))
            tok = self._read_token()
        except TRError as e:
            self._close_reu_token()
            raise _ReuTokenUnanswered(f"{what}: no reply to the token ({e})") from e
        except BaseException:
            self._close_reu_token()
            raise
        if tok == TOK_FAIL:
            detail = self.transport.drain_text(0.15).strip()
            if _FIRMWARE_TIMEOUT_TEXT in detail:
                raise TRError(f"{what}: TR timed out on the token")
            raise TRNak(f"{what}: refused — {detail}")
        if tok != TOK_ACK:
            self._close_reu_token()
            raise _ReuTokenUnanswered(f"{what}: unexpected reply 0x{tok:04X}")
        return int.from_bytes(self.transport.recv_exact(4), "little")

    def _close_reu_token(self) -> None:
        """End a WriteREU whose token got no usable reply, under the caller's
        lock. A zero-length header writes nothing on firmware that acted on
        the token, and firmware that did not reads its zero bytes as commands
        it does not have, and ignores them."""
        self._out_of_step = True
        with contextlib.suppress(OSError):
            self._send_header_after_token(bytes(_REU_HEADER_BYTES), _REU_HEADER_WAIT_S)

    def sample_watch(self, store: int | None) -> SampleWatchStats:
        """One SampleWatch: watch the C64's writes to `store`, or stop
        watching when None, and return what was counted since the previous
        call. Only firmware `probe_spans_lock` answered yes for carries it.
        Raises TRNak when the board's single bus snoop is held by something
        else, such as a cartridge's handler."""
        mode = 0 if store is None else 1
        frame = self._u16(TOK_SAMPLE_WATCH) + bytes([mode]) + self._u16((store or 0) & 0xFFFF)
        with self._command():
            self._send(frame)
            self._expect_ack("SampleWatch")
            reply = self.transport.recv_exact(_SAMPLE_WATCH_REPLY.size)
        return SampleWatchStats(*_SAMPLE_WATCH_REPLY.unpack(reply))

    def read_segment(self, addr: int, length: int) -> bytes:
        """One ReadC64Mem command: token + addr(BE) + len(BE), verify the ack,
        then read back exactly `length` data bytes. The mirror of write_segment
        for the read direction. Raises TRError on NAK/timeout (callers that
        must not crash — keyboard.py — catch it and treat it as "couldn't
        tell"). Bound `length` to MAX_SEGMENT_BYTES; chunk larger reads above
        this in the caller."""
        frame = self._u16(TOK_READ_C64_MEM) + self._u16(addr & 0xFFFF) + self._u16(length)
        with self._command():
            self._send(frame)
            self._expect_ack(f"ReadC64Mem ${addr:04X}")
            return self.transport.recv_exact(length)

    def reset(self) -> None:
        """Reset the C64 (boots to the TR menu). The firmware answers with a
        text line ("Reset cmd received"), NOT a binary ack — drain it so it
        doesn't pollute the next command's reply. A line that did not come in
        the drain may still be on its way, and a drain its hard cap ended
        stopped while the device was still sending, so either leaves the link
        out of step."""
        with self._command():
            self._send(self._u16(TOK_RESET_C64))
            line = self.transport.drain_text()
            if "Reset" not in line or self.transport.drain_capped:
                self._out_of_step = True
                log.debug("teensyrom reset: unexpected response %r", line)

    def drain_after_command(self, quiet_s: float = 0.2) -> str:
        """Drain unsolicited post-command chatter, under the lock. Use this
        instead of reaching into `self.transport` directly after a command's
        lock has already been released (e.g. waiting out LaunchFile's
        post-launch console text) — see the class docstring's note on why
        the per-command lock alone doesn't cover asynchronous chatter."""
        with self._command():
            return self.transport.drain_text(quiet_s)

    def delete_file(self, path: str, drive: int = DRIVE_SD) -> None:
        """Delete `path` from storage. Workflow: token -> ack ->
        storage(1)+path\\0 -> ack/fail. Raises TRError if the file doesn't
        exist (callers that delete-before-write should ignore that), and
        also (see `_encode_path`) if `path` is non-ASCII or contains an
        embedded NUL."""
        payload = bytes([drive & 0xFF]) + _encode_path(path)
        with self._command():
            self._drain_stale()
            self._send(self._u16(TOK_DELETE_FILE))
            self._expect_ack("DeleteFile (open)", busy_possible=True)
            self._send(payload)
            self._expect_ack(f"DeleteFile {path!r}")

    def post_file(self, data: bytes, dest_path: str, drive: int = DRIVE_SD) -> None:
        """Upload `data` to `dest_path` on the given storage (DRIVE_SD /
        DRIVE_USB). Requires the TR menu to be the active handler, else the
        firmware replies "Busy!". Checksum = sum(bytes) mod 2^16, checked
        device-side against the bytes it actually received — this guards the
        transfer itself, but the protocol has no ReadFile-from-storage token,
        so there is no way for the host to read back and independently verify
        the file that ends up on SD/USB before launch_file() runs it. Raises
        TRError (see `_encode_path`) if `dest_path` is non-ASCII or contains
        an embedded NUL.

        NOTE: the firmware REFUSES to overwrite — PostFile to an existing path
        returns FailToken ("File already exists."). Callers that re-upload the
        same path must delete_file() first.

        Workflow: token -> ack -> len(4)+cksum(2)+storage(1)+path\\0 ->
        ack/fail -> file data -> ack/fail.
        """
        checksum = sum(data) & 0xFFFF
        path_bytes = _encode_path(dest_path)
        header = self._u32(len(data)) + self._u16(checksum) + bytes([drive & 0xFF]) + path_bytes
        with self._command():
            self._drain_stale()  # clear post-reset/menu boot chatter
            self._send(self._u16(TOK_POST_FILE))
            self._expect_ack("PostFile (open)", busy_possible=True)
            self._send(header)
            self._expect_ack(f"PostFile header {dest_path!r}")
            self._send(data)
            self._expect_ack(f"PostFile data {dest_path!r}")

    def launch_file(self, path: str, drive: int = DRIVE_SD) -> None:
        """Launch a file already present on storage. Workflow: token -> ack ->
        drive(1)+path\\0 -> ack -> C64 launches. Raises TRError (see
        `_encode_path`) if `path` is non-ASCII or contains an embedded NUL."""
        path_bytes = bytes([drive & 0xFF]) + _encode_path(path)
        with self._command():
            self._drain_stale()  # clear post-reset/menu boot chatter
            self._send(self._u16(TOK_LAUNCH_FILE))
            self._expect_ack("LaunchFile (open)")
            self._send(path_bytes)
            self._expect_ack(f"LaunchFile {path!r}")

    def ping(self) -> str:
        """Liveness check. The firmware answers with a text status line; when
        none came in the drain it may still be on its way, and a drain its hard
        cap ended stopped while the device was still sending, so either leaves
        the link out of step."""
        with self._command():
            self._send(self._u16(TOK_PING))
            line = self.transport.drain_text().strip()
            if not line or self.transport.drain_capped:
                self._out_of_step = True
            return line

    def flush(self) -> None:
        """No-op: every write is acked, so by the time write_segment returns
        the TR has already executed it. Present for API parity with the
        Ultimate's DMA-flush barrier."""
        return

    def latency_summary(self) -> tuple[float, float, float, float, int]:
        with self._lock:
            snap = list(self._latencies)
        n = len(snap)
        if n == 0:
            return 0.0, 0.0, 0.0, 0.0, 0
        snap.sort()
        avg = sum(snap) / n
        p50 = snap[min(n - 1, int(0.50 * n))]
        p95 = snap[min(n - 1, int(0.95 * n))]
        return avg, p50, p95, snap[-1], n

    def format_latency(self) -> str | None:
        avg, p50, p95, mx, n = self.latency_summary()
        if n == 0:
            return None
        return (
            f"tr write latency: n={n} avg={avg * 1000:.1f} "
            f"p50={p50 * 1000:.1f} p95={p95 * 1000:.1f} "
            f"max={mx * 1000:.1f} ms"
        )
