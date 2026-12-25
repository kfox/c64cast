"""Video input sources.

* `WebcamSource` -- always-on shared camera broker: one background grab thread
  owns the VideoCapture and hands copies of the latest frame to any number of
  consumers (the webcam scene + the vision controller).
* `AVFileSource` -- PyAV demuxer for file and URL playback. Splits one container
  (which may read its picture and its sound from two URLs) into
  audio (pushed straight through to AudioStreamer) and video (queued with PTS).
  Consumers select the next video frame by passing the current audio clock
  position to `current_frame()`, which drops anything behind and returns the
  newest frame whose PTS is ≤ the clock. This is the audio-master sync model.

See docs/architecture/video-color.md#videopy--webcamsource-shared-broker--avfilesource-pyav.
"""

from __future__ import annotations

import contextlib
import errno
import io
import itertools
import logging
import math
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit

import cv2
import numpy as np

from c64cast._native_io import silence_native_stderr
from c64cast._pollthread import PollThread
from c64cast.audio.audio_handlers import DAC_VOLUME_SCALE, INT16_FULL_SCALE, INT16_MAX, INT16_MIN

from .aspect import crop_for_mode, kept_aspect, pads
from .palette import ColorFit, ColorFitAccumulator, ColorMap, ColorMapAccumulator, FrameSampler
from .palette_shots import PaletteShot, PaletteShotTracker
from .shots import ShotFit, ShotTracker

# Audio is fed toward the sink on the picture's timeline: a packet that starts
# later than the audio fed so far is preceded by silence, and one that starts
# earlier is trimmed. Within this much either way it is fed as it is, so the
# few samples a resampler holds back or a muxer rounds do not split a packet.
AUDIO_ALIGN_TOLERANCE_S = 0.03
# An audio timestamp this far past the newest picture read, or this far behind
# the audio fed, is a discontinuity in the file's timestamps rather than a
# silence it means: the frame follows on and the rest of the pass is shifted
# by the jump. Unbounded, one packet stamped hours ahead fed that much silence
# at the sink's real-time pace, and the scene never ended; one stamped behind
# had every later frame trimmed whole. A muxer interleaves its streams well
# inside this, while a sound that starts late or comes back after a gap has
# its picture read up to it first, so only a stamp the picture never reaches
# trips it. Measured from the picture rather than from the audio fed, so a
# file that steps each packet a little under the bound past the last still
# never has its silence take the audio fed more than the bound past the
# picture.
AUDIO_DISCONTINUITY_S = 30.0
# The picture held for a pass's target (`AVFileSource._admit_frame`) waits for
# the first picture at or after the target, and is queued anyway once any
# stream has been read this far past the target: a stream whose pictures are
# seconds apart (a screen capture, a slide show) would otherwise leave the
# last screen up for as long as it takes the demuxer to reach the next one.
PRE_TARGET_RELEASE_S = 1.0
_ON_TARGET_S = 1e-6
# A full video buffer with no audio coming is fed silence up to its newest
# frame less this much, or less the furthest the file has been seen to write
# audio behind its picture if that is more: audio for anything earlier would
# already have been read.
DRY_FILL_INTERLEAVE_S = 0.5
# ... and, once the picture has drained under `DRY_FILL_STALL_PACE` of real
# time for `DRY_FILL_STALL_S`, never less than this far past its oldest frame,
# though not past the newest. Each sink holds audio back before its clock
# moves (the DAC's 6 x 1024 B prebuffer plus a ring lead around 4096 B: about
# 0.85 s at its 12 kHz default, 1.28 s at 8 kHz; the sampler's 1.0 s lead),
# so in a buffer spanning less than that plus the allowance, a fill short of
# the newest frame never brings the clock to the oldest. Only a stall takes
# this lead: a file that writes its audio late in a short buffer otherwise
# has it covered by silence and trimmed.
DRY_FILL_MIN_LEAD_S = 1.5
DRY_FILL_STALL_S = 1.0
DRY_FILL_STALL_PACE = 0.5
# ... and past the newest frame of a full buffer by this much more for each
# further `DRY_FILL_STALL_S` the picture does not move at all, up to
# `DRY_FILL_MAX_PAST_NEWEST_S`: a sink can hold back more than the whole
# buffer spans (the DAC's prebuffer alone is 1.5 s at 4 kHz). The buffer reads
# that far ahead (`_dry_extra_frames`, up to its size again) so the fill stays
# within frames read; past that bound it covers sound not yet read, and a
# sound coming back there is trimmed by as much. Small steps, stopping once
# the clock moves.
DRY_FILL_PAST_NEWEST_STEP_S = 0.25
DRY_FILL_MAX_PAST_NEWEST_S = 20.0
# Silence goes out in pieces no larger than this, so each one fits the sink's
# backpressure bound and a seek or close is seen between them.
SILENCE_PIECE_SAMPLES = 1024

# The smallest tempo compensation a single atempo stage can realize: content
# is compressed by 1/tempo_scale, and one stage spans at most 2.0.
TEMPO_SCALE_MIN = 0.5


def place_audio_frame(
    start_s: float, duration_s: float, fed_s: float, rate: int
) -> tuple[int, int, float]:
    """Where a decoded audio frame starting at ``start_s`` and lasting
    ``duration_s`` goes, given audio fed so far up to ``fed_s`` (seconds on
    one timeline) at ``rate`` samples per second: the silence to feed ahead
    of it and the samples to drop from its front, both counted at ``rate``,
    and where the audio fed then ends.

    That end advances by what is fed, never to the frame's own timestamp: a
    frame within `AUDIO_ALIGN_TOLERANCE_S` follows on, and its gap stays in
    the next frame's, so gaps and overlaps each too small to correct add up
    until one is corrected rather than drifting the sound from its picture
    without bound."""
    gap = start_s - fed_s
    if gap > AUDIO_ALIGN_TOLERANCE_S:
        silence = round(gap * rate)
        return silence, 0, fed_s + silence / rate + duration_s
    if gap < -AUDIO_ALIGN_TOLERANCE_S:
        trim = round(min(-gap, duration_s) * rate)
        return 0, trim, fed_s + duration_s - trim / rate
    return 0, 0, fed_s + duration_s


def audio_frame_duration_s(frame: Any, fallback_rate: int) -> float:
    """How long a decoded audio frame lasts, at its own sample rate, or at
    ``fallback_rate`` when the frame reports none."""
    rate = frame.sample_rate or fallback_rate
    return frame.samples / rate if rate else 0.0


def timestamp_s(ts: int | None, time_base: Any) -> float | None:
    """``ts`` in seconds, or None when either half is unset. PyAV 18 reports
    an unset time base as None and PyAV 19 as a falsy ``AVRational(0, 1)``."""
    if ts is None or not time_base:
        return None
    return float(ts * time_base)


def is_audio_discontinuity(
    start_s: float, fed_s: float, horizon_s: float | None, floor_s: float | None = None
) -> bool:
    """Whether an audio frame starting at ``start_s``, with the audio fed so
    far ending at ``fed_s``, is a jump in the file's timestamps (see
    `AUDIO_DISCONTINUITY_S`): more than the bound behind the audio fed, or
    starting after it and more than the bound past ``horizon_s``, the newest
    picture read. ``horizon_s`` None (no picture to measure from) checks the
    backward bound only, because a forward bound measured from the audio fed
    would pull a sound that starts late to the front.

    ``floor_s`` is where the timeline starts, when audio from before it is
    read (a seek lands on a keyframe before its target): until the audio fed
    passes it, a frame behind it is the lead-in to be trimmed, however far,
    not a jump."""
    if floor_s is not None and start_s < fed_s <= floor_s + AUDIO_ALIGN_TOLERANCE_S:
        return False
    if fed_s - start_s > AUDIO_DISCONTINUITY_S:
        return True
    return (
        horizon_s is not None
        and start_s - fed_s > AUDIO_ALIGN_TOLERANCE_S
        and start_s - horizon_s > AUDIO_DISCONTINUITY_S
    )


log = logging.getLogger(__name__)

# Peak-normalization for video-scene audio. The SID volume DAC is 4-bit and
# `(float + 1) * 7.5` puts samples within ±0.067 of zero on NEUTRAL_SAMPLE, so
# a source peaking below ~30% of int16 full scale plays as silence-with-clicks.
# MAX_GAIN caps the boost so a near-silent file isn't amplified into noise.
NORMALIZATION_TARGET_PEAK = 0.9
NORMALIZATION_MAX_GAIN = 16.0

# Half-width of the NEUTRAL band in int16 sample units: (sample/32768 + 1) * 7.5
# is in [7, 8) iff |sample| < 32768 * 0.5 / 7.5, so any post-gain |sample| below
# this encodes to NEUTRAL_SAMPLE (=7). Pre-gain gate = NEUTRAL_BAND_INT16 / gain.
NEUTRAL_BAND_INT16 = INT16_FULL_SCALE * 0.5 / DAC_VOLUME_SCALE

# FFmpeg http/https protocol reconnect options, applied to remote URLs only
# (`av_open`) because FFmpeg warns about unrecognized options on a local path.
# A CDN drop mid-stream otherwise surfaces as `OSError: [Errno 5] Input/output
# error` out of `container.demux()` and ends playback.
#   reconnect                  reconnect on connection close / EOF
#   reconnect_streamed         reconnect for non-seekable (streamed) inputs
#   reconnect_on_network_error reconnect on any network error mid-stream
#   reconnect_delay_max        cap the exponential backoff (seconds)
_HTTP_RECONNECT_OPTIONS = {
    "reconnect": "1",
    "reconnect_streamed": "1",
    "reconnect_on_network_error": "1",
    "reconnect_delay_max": "5",
}

# For FFmpeg's HLS demuxer, which passes the options above to no segment.
# `seg_max_retry` is its own retry, 0 by default, which skips the segment.
# `http_persistent`, on by default, aborts the whole process on a failed
# assertion when a playlist's last segment cannot be fetched.
_HLS_OPTIONS = {"seg_max_retry": "3", "http_persistent": "0"}

# Remote inputs only, passed as PyAV's `timeout=(open, read)`. Without them a
# server that accepts the connection and then stops answering blocks the
# opening thread forever: FFmpeg's own socket timeouts default to none, and
# the reconnect options above fire on an error or EOF, never on silence. The
# read bound applies per blocking read, so a slow-but-flowing stream is fine,
# and it sits well above the reconnect backoff cap so a reconnect completes.
_REMOTE_OPEN_TIMEOUT_S = 20.0
_REMOTE_READ_TIMEOUT_S = 30.0
# The audio peak scan reads its input to the end before playback starts, and
# a live stream, which keeps answering, has none: on a network input that
# reports no length it stops this long after the open and keeps the peak read
# so far. One that reports a length is read to its end however slowly.
_REMOTE_PEAK_SCAN_S = 10.0
# A scene's color pre-scan on a network input stops this long after its open,
# once it has _PRESCAN_MIN_SAMPLES. Each jump costs a request: 120 of them took
# 40 s on archive.org. With fewer samples than the minimum, the auto-fit's
# white point came out up to 70 levels from the full scan's.
_REMOTE_PRESCAN_S = 3.0
_PRESCAN_MIN_SAMPLES = 9


def _protocol_options(path: str) -> dict[str, str]:
    """FFmpeg's own per-IO ``rw_timeout`` (microseconds) for a network input.

    PyAV's bound is an interrupt callback it arms only inside ``demux()``, so
    a seek `_seek` abandons has no bound of its own and would hold its
    worker, socket and container for as long as the server holds the
    connection. Twice the read bound, so inside ``demux()`` PyAV's bound still
    fires first and playback behaves as before.

    The RTSP demuxer opens its control connection without the caller's
    protocol options, so ``rw_timeout`` never reaches it; it takes the same
    bound as its own ``timeout`` option instead."""
    bound = str(int(_REMOTE_READ_TIMEOUT_S * 2 * 1_000_000))
    options = {"rw_timeout": bound}
    if path.lower().startswith(("rtsp://", "rtsps://")):
        options["timeout"] = bound
    return options


def _is_remote_url(path: str) -> bool:
    """True for http(s) inputs, which get the FFmpeg reconnect options."""
    return path.startswith(("http://", "https://"))


# FFmpeg's own protocol test (`url_find_protocol`): a run of these characters
# followed by `:` names a protocol, except a single letter, which is a DOS
# drive. Everything else, and an explicit `file:`, opens as a local file.
_FFMPEG_PROTOCOL_PREFIX = re.compile(r"^([A-Za-z0-9+.-]+):")


def _is_local_file(path: str) -> bool:
    """True when FFmpeg opens `path` with its `file` protocol.

    The open/read bound is keyed to this rather than to `_is_remote_url`
    because http(s) is not the only network protocol FFmpeg honors: an
    audio-file entry such as ``tcp://host:port/x.wav`` or ``rtsp://…`` passes
    `resolve_file_spec` on its extension alone, has no existence check, and
    blocks on a silent peer exactly as http does. Anything this does not
    recognize as local is bounded, which is the safe direction."""
    m = _FFMPEG_PROTOCOL_PREFIX.match(path)
    return m is None or len(m.group(1)) == 1 or m.group(1) == "file"


def media_log_name(path: str) -> str:
    """`path` as a log line may carry it: a local file whole, a URL as its host
    and last path segment. A signed URL holds its signature in the query or,
    on YouTube's HLS, in the path."""
    if _is_local_file(path):
        return path
    url = urlsplit(path)
    return f"{url.hostname}/.../{os.path.basename(url.path)}"


def media_short_name(path: str) -> str:
    """`media_log_name`, with a local file cut to its name."""
    return os.path.basename(path) if _is_local_file(path) else media_log_name(path)


def media_error_text(e: Any) -> str:
    """`e` without the URL PyAV appends to an `FFmpegError`'s string form."""
    if av is not None and isinstance(e, av.error.FFmpegError):
        return e.strerror or type(e).__name__
    return str(e)


def log_media_failure(logger: logging.Logger, msg: str, path: str, e: Exception) -> None:
    """`msg`, which names the media `path` once, from an ``except`` block: with
    the traceback, unless its last line would carry the URL."""
    if av is not None and isinstance(e, av.error.FFmpegError):
        logger.error(f"{msg} (%s)", media_log_name(path), media_error_text(e))
    else:
        logger.exception(msg, media_log_name(path))


_EXPIRED_SIGNATURE_ADVICE = (
    "For a URL resolved from a "
    "page (YouTube and friends), an expired signature is the likeliest cause: the "
    "stream URL is resolved once when the playlist is built, and a long show "
    "replays it. Reload the playlist to re-resolve it — SIGHUP, or POST /reload "
    "on the control plane."
)


def _remote_refusal_message(e: Any) -> str:
    """The operator-facing text for a remote 4xx, carrying no URL.

    ``str(e)`` cannot be used here, which is the whole reason this is a
    function: PyAV appends the filename it was opening to an ``FFmpegError``'s
    string form, so interpolating the exception quotes the signed URL —
    signature, token and all — into a message that gets logged and shown.
    ``strerror`` is the same explanatory text with the filename left off.

    The expiry advice is limited to the two statuses a stale signature
    actually answers with. A 404 is a pulled video and a 429 is rate limiting;
    sending the operator to reload the playlist for either points them at the
    wrong thing."""
    detail = e.strerror or type(e).__name__
    if not isinstance(e, (av.error.HTTPUnauthorizedError, av.error.HTTPForbiddenError)):
        return f"the media server refused this stream ({detail})."
    return f"the media server refused this stream ({detail}). {_EXPIRED_SIGNATURE_ADVICE}"


def av_open(path: str):
    """`av.open` wrapper that injects the HTTP reconnect options for remote
    URLs so a transient CDN drop mid-stream resumes instead of crashing the
    demuxer, and bounds the open and every later demux read
    (`_REMOTE_OPEN_TIMEOUT_S` / `_REMOTE_READ_TIMEOUT_S`) so a stalled server
    raises instead of hanging the playlist. Any other network protocol gets
    the same bound without the http-only reconnect options; local files
    (`_is_local_file`) open unchanged.

    A remote 4xx is re-raised naming the likeliest cause, because the raw
    ``HTTPForbiddenError`` is unreadable on the one shape it usually means.
    `scene_factory._resolve_video_source` resolves a page URL through yt-dlp
    at **build** time and `scenes_from_config` runs once at startup, so a
    playlist holds whatever signed stream URL it got then and replays it on
    every loop pass — and those signatures expire (YouTube's in a few hours).
    A looping show that ran fine all afternoon starts 403ing, with nothing
    saying why. `SIGHUP` reloads the playlist, which rebuilds the scenes and
    re-resolves the URL, so there is a remedy worth naming.

    The wording is built by :func:`_remote_refusal_message`, which is where
    the URL is kept out of it."""
    if _is_local_file(path):
        return av.open(path)
    if not _is_remote_url(path):
        # A non-http network protocol: no reconnect options (they are
        # http-only), but the same bound on a peer that goes silent.
        return av.open(
            path,
            options=_protocol_options(path),
            timeout=(_REMOTE_OPEN_TIMEOUT_S, _REMOTE_READ_TIMEOUT_S),
        )
    try:
        return av.open(
            path,
            options={**_HTTP_RECONNECT_OPTIONS, **_HLS_OPTIONS, **_protocol_options(path)},
            timeout=(_REMOTE_OPEN_TIMEOUT_S, _REMOTE_READ_TIMEOUT_S),
        )
    except av.error.HTTPClientError as e:
        raise RuntimeError(_remote_refusal_message(e)) from e


# The HLS demuxer opens each segment itself and hands those connections neither
# `_HTTP_RECONNECT_OPTIONS` nor, for a playlist held in memory, `rw_timeout`.
# The whitelist is FFmpeg's own for an http input less its UDP protocols: a
# playlist opened from memory has none, and the default would let the remote
# playlists it names read local files.
_SPLIT_STREAM_OPTIONS = {
    **_HLS_OPTIONS,
    "protocol_whitelist": "http,https,httpproxy,tls,tcp,crypto,data",
}


def split_stream_playlist(video_url: str, audio_url: str) -> str:
    """An HLS master playlist naming one picture stream and its sound, both
    themselves HLS media playlists. FFmpeg reads it as one container, with the
    packets of the two interleaved by timestamp."""
    return (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="sound",NAME="sound",DEFAULT=YES,AUTOSELECT=YES,'
        f'URI="{audio_url}"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=1500000,AUDIO="sound"\n'
        f"{video_url}\n"
    )


def open_split_streams(video_url: str, audio_url: str) -> Any:
    """One container reading its picture from `video_url` and its sound from
    `audio_url`, bounded like `av_open`.

    FFmpeg drops a playlist it is refused and opens the rest, so a container
    missing either stream is a refusal, not a silent video."""
    container = av.open(
        io.BytesIO(split_stream_playlist(video_url, audio_url).encode()),
        format="hls",
        options=dict(_SPLIT_STREAM_OPTIONS),
        timeout=(_REMOTE_OPEN_TIMEOUT_S, _REMOTE_READ_TIMEOUT_S),
    )
    if not (container.streams.video and container.streams.audio):
        container.close()
        raise RuntimeError(
            "the media server did not serve both the picture and the sound of this "
            f"stream. {_EXPIRED_SIGNATURE_ADVICE}"
        )
    return container


def _packets_until_stall(packets: Any) -> Iterator[Any]:
    """`packets`, raising once a single read takes the read bound.

    With two streams PyAV's own bound ends the read of the silent one and the
    HLS demuxer goes on with the other, so one read in every bound returns and
    playback crawls instead of failing."""
    with contextlib.closing(packets):
        while True:
            asked = time.monotonic()
            packet = next(packets, None)
            if time.monotonic() - asked >= _REMOTE_READ_TIMEOUT_S:
                raise TimeoutError(
                    f"the media server did not answer a read within {_REMOTE_READ_TIMEOUT_S:g} s"
                )
            if packet is None:
                return
            yield packet


# A split stream read this far short of its end has lost segments: FFmpeg asks
# for a failing one again at once, then skips it, and an outage of a second
# skips every segment left. A muxer's rounding and the packets of a slow
# picture stay well inside it.
_LOST_READ_S = 2.0
# Waits before each new try at lost segments. Together about as long as
# `reconnect_delay_max` rides out an outage on a single stream.
_LOST_READ_RETRIES_S = (1.0, 2.0, 4.0)
# How far before the loss a new try starts reading. The first frame an audio
# decoder gives after a seek is faded in; this puts it in sound already fed.
_LOST_READ_OVERLAP_S = 0.1


class _SplitReadWatch:
    """How far the picture and the sound of a split container have been read,
    in stream seconds, to tell segments FFmpeg skipped from a stream's end."""

    def __init__(self, starts: dict[int, float], ends: dict[int, float]) -> None:
        self._starts = starts
        self._ends = ends
        self._read = dict(starts)
        self._lost_at_s: float | None = None
        self._tries = 0

    def restart(self, at_s: float) -> None:
        """A seek to ``at_s``: nothing read there yet."""
        self._read = {index: max(at_s, start) for index, start in self._starts.items()}
        self._lost_at_s, self._tries = None, 0

    def _lost(self, reached_s: float) -> list[float]:
        """Where each stream stops that is behind ``reached_s`` and its end."""
        return [
            read
            for index, read in self._read.items()
            if index in self._ends and min(reached_s, self._ends[index]) - read > _LOST_READ_S
        ]

    def lost_before(self, packet: Any) -> bool:
        """Whether segments are missing ahead of ``packet``; notes it if not."""
        stamp = timestamp_s(packet.pts, packet.time_base)
        if stamp is None or packet.stream.index not in self._read:
            return False
        if self._lost(stamp):
            return True
        self._read[packet.stream.index] = max(self._read[packet.stream.index], stamp)
        return False

    def lost_at_eof(self) -> bool:
        return bool(self._lost(math.inf))

    def next_try(self) -> tuple[float, float] | None:
        """The wait before the next try and where it starts reading, or None
        once the same loss has had them all."""
        at_s = min(self._lost(math.inf))
        if self._lost_at_s is None or at_s > self._lost_at_s + _LOST_READ_S:
            self._tries = 0
        self._lost_at_s = at_s
        if self._tries == len(_LOST_READ_RETRIES_S):
            return None
        wait_s = _LOST_READ_RETRIES_S[self._tries]
        self._tries += 1
        return wait_s, at_s - _LOST_READ_OVERLAP_S


class RemoteSeekStalled(RuntimeError):
    """A seek on a network input got no answer within the read bound.

    The container's close now waits on the abandoned seek: the worker still
    inside FFmpeg closes it once the seek returns and the owner has released
    it — closing it any sooner would free the context that read is using."""


class _ContainerCloser:
    """Closes a container once its owner has released it and no thread that
    entered it (a `_seek` worker, the demux thread) is still inside it,
    whichever comes last.

    An owner whose close can run while another thread reads the container
    (`AVFileSource.close` against the demux thread's read or transport seek)
    releases through this rather than closing directly, because a read from a
    network input that stops sending outlives any join the owner is willing
    to wait for, and closing under it frees the context it reads through."""

    def __init__(self, container: Any) -> None:
        self._container = container
        self._lock = threading.Lock()
        self._seeks = 0
        self._released = False
        self._closed = False

    def enter(self) -> None:
        with self._lock:
            self._seeks += 1

    def leave(self) -> None:
        with self._lock:
            self._seeks -= 1
        self._close_if_done()

    def release(self) -> None:
        with self._lock:
            self._released = True
        self._close_if_done()

    def _close_if_done(self) -> None:
        with self._lock:
            if self._closed or not self._released or self._seeks:
                return
            self._closed = True
        try:
            self._container.close()
        except Exception as e:
            log.debug("container close: %s", e)


# How far short of an HLS playlist's end a seek is held, in microseconds.
_HLS_SEEK_END_MARGIN_US = 1_000_000


def _within_hls_length(container: Any, offset: int) -> int:
    """``offset`` (microseconds), held inside an HLS input: its demuxer refuses
    a seek at or past the end with EPERM, where others land on the last
    keyframe."""
    if container.format.name != "hls" or not container.duration:
        return offset
    start: int = container.start_time or 0
    return max(start, min(offset, start + container.duration - _HLS_SEEK_END_MARGIN_US))


def _seek(
    container: Any,
    path: str,
    offset: int,
    closer: _ContainerCloser | None = None,
    **kwargs: Any,
) -> None:
    """``container.seek`` bounded by `_REMOTE_READ_TIMEOUT_S` for any input
    `av_open` bounds (see `_is_local_file`), raising `RemoteSeekStalled` past
    it.

    PyAV arms its read bound only while a ``demux()`` generator is live, and
    times a seek inside one against that generator's last read, so the bound
    cannot come from PyAV: a seek outside one waits on a server that stops
    answering the range request it opens until FFmpeg's own IO timeout
    (`_protocol_options`, twice the read bound per IO, retried by the
    reconnect options on an http(s) input) gives up, and one inside a generator
    held open by a paused scene fails at once against a healthy server. The
    seek runs on a worker instead, which the caller abandons on a stall.

    ``closer`` is the owner's `_ContainerCloser` when another thread may close
    the container while this seek runs; the owner then releases it as usual.
    Without one, a stall releases the container here, so the caller must not
    touch it again."""
    if "stream" not in kwargs:
        offset = _within_hls_length(container, offset)
    if _is_local_file(path):
        container.seek(offset, **kwargs)
        return
    owned = closer is None
    guard = closer if closer is not None else _ContainerCloser(container)
    outcome: list[BaseException | None] = []
    guard.enter()

    def run() -> None:
        try:
            container.seek(offset, **kwargs)
            result: BaseException | None = None
        except BaseException as e:  # noqa: BLE001 — handed to the caller
            result = e
        outcome.append(result)
        guard.leave()

    worker = threading.Thread(target=run, name="av-seek", daemon=True)
    worker.start()
    worker.join(_REMOTE_READ_TIMEOUT_S)
    if not outcome:
        if owned:
            guard.release()
        raise RemoteSeekStalled(
            f"the media server did not answer a seek within {_REMOTE_READ_TIMEOUT_S:g} s"
        )
    if outcome[0] is not None:
        raise outcome[0]


def probe_container_title(path: str) -> str | None:
    """A cheap, header-only peek at a local file's own `title` tag (PyAV
    parses container metadata without decoding any frames) — lets
    VideoScene prefer a file's real name over its bare filename on the
    "UP NEXT" interstitial card, which is built from `prepare_next()`
    before `setup()` opens the file for real playback.

    Local files only — a URL's real title already comes from yt-dlp,
    resolved before the scene even exists (see
    scene_factory._resolve_video_source); probing a remote stream here would
    add real network I/O just to pick a display name. Returns None on
    anything going wrong (missing/corrupt/unsupported file, PyAV
    unavailable) — that's setup()'s problem to report moments later, not
    this best-effort peek's."""
    if _is_remote_url(path) or not ensure_pyav() or not os.path.exists(path):
        return None
    try:
        container = av_open(path)
    except Exception:
        return None
    try:
        title = container.metadata.get("title")
    except Exception:
        return None
    finally:
        container.close()
    return title.strip() if title and title.strip() else None


def _compute_normalization_gain(
    peak_int16: int,
    target_peak: float = NORMALIZATION_TARGET_PEAK,
    max_gain: float = NORMALIZATION_MAX_GAIN,
) -> float:
    """Map a measured int16 peak to a multiplicative gain. Returns 1.0 for
    zero/negative peaks (defensive) and for peaks already at-or-above the
    target. Caps at max_gain so near-silent input doesn't get boosted into
    noise."""
    if peak_int16 <= 0:
        return 1.0
    gain = (target_peak * INT16_MAX) / peak_int16
    return min(max(gain, 1.0), max_gain)


# How much bigger than the display mode's final target the decode output is
# kept, in each axis, after the center-crop, so the mode's INTER_AREA resize
# stays a pure downscale with area-averaging headroom. Decode is capped at the
# source size regardless.
DECODE_HEADROOM = 2.0


class DecodeTarget(NamedTuple):
    """What a decode is planned for: the display mode's ``frame_target_size``,
    the screen aspect (`aspect.screen_aspect`), and the scene's
    ``aspect_mode``, which together say what part of each frame the mode is
    given and how it is padded to the screen before the mode resizes it."""

    width: int
    height: int
    aspect: float
    aspect_mode: str = "crop"


def _plan_decode_size(
    src_w: int,
    src_h: int,
    target: DecodeTarget,
    headroom: float = DECODE_HEADROOM,
) -> tuple[int, int] | None:
    """Plan a decode ``(width, height)`` for a source frame that the scene will
    frame for ``target.aspect`` the way ``target.aspect_mode`` asks and the
    display mode will then downscale to ``(target.width, target.height)``.

    Returns the smallest even (w, h) — preserving the source aspect — whose
    *post-crop*, post-padding dimensions still exceed the target by ``headroom`` in both
    axes, so the final resize is a pure INTER_AREA downscale. Returns None when
    the source is already small enough that no downscale helps (the planned
    size would meet or exceed the source), so the caller keeps the plain
    full-resolution yuv→bgr convert.

    The point: a 4K source frame decoded to a full-res BGR buffer then
    cv2.resize-d to 320px costs ~40 ms/frame of host convert+resize — over the
    ~33 ms budget at 30 fps — which starves the audio-master video clock and
    makes playback lag + drift on clips the box can't decode in real time. Doing
    the downscale *inside* the swscale pass (av.VideoFrame.reformat) drops that
    to ~4 ms/frame: the conversion and every downstream op work on a ~640px
    frame instead of 4K. See AVFileSource._demux_loop and
    project_av_sync_decode_bound.
    """
    if src_w <= 0 or src_h <= 0 or target.width <= 0 or target.height <= 0:
        return None
    kept = kept_aspect(src_w, src_h, target.aspect_mode, target.aspect)
    # Unrounded, unlike crop_box: a source a few pixels across would crop to 0.
    crop_w = min(float(src_w), src_h * kept)
    crop_h = min(float(src_h), src_w / kept)
    if pads(target.aspect_mode):
        crop_w, crop_h = (
            max(crop_w, crop_h * target.aspect),
            max(crop_h, crop_w / target.aspect),
        )
    scale = headroom * max(target.width / crop_w, target.height / crop_h)
    if scale >= 1.0:
        return None  # source already at/below the resolution the mode needs
    # Even dimensions: chroma-subsampled source codecs want them and swscale
    # warns otherwise.
    dw = max(2, round(src_w * scale / 2) * 2)
    dh = max(2, round(src_h * scale / 2) * 2)
    return dw, dh


def _trim_to_crop(img: np.ndarray, target: DecodeTarget) -> np.ndarray:
    """``img`` cut down to the picture ``target``'s aspect mode keeps
    (`aspect.crop_for_mode`), as a copy so the full frame is released.

    This is the one place a video frame is cropped: the hybrid crop depends
    on the source's own aspect, which a frame already cropped no longer has.
    `_plan_decode_size` cannot shrink the kept axis below its headroom, so a
    frame of extreme aspect (16000x250) otherwise reached the video buffer
    whole."""
    picture = crop_for_mode(img, target.aspect_mode, target.aspect)
    return img if picture is img else picture.copy()


class _DecodePlan:
    """`_plan_decode_size` for each frame, re-planned whenever the frame size
    changes: a stream can open small and switch resolution mid-way, and a
    plan kept from its first frame converted every later one at full size."""

    def __init__(self, target: DecodeTarget | None) -> None:
        self.target = target
        self.size: tuple[int, int] | None = None
        self._source: tuple[int, int] | None = None

    def update(self, frame: Any) -> bool:
        """Plan for ``frame``'s size; True when that changed the plan's source."""
        source = (frame.width, frame.height)
        if source == self._source:
            return False
        self._source = source
        self.size = None if self.target is None else _plan_decode_size(*source, self.target)
        return True

    def retargeted(self, target: DecodeTarget | None) -> _DecodePlan:
        """The plan for ``target`` and the same source."""
        plan = _DecodePlan(target)
        if self._source is not None:
            plan._source = self._source
            plan.size = None if target is None else _plan_decode_size(*self._source, target)
        return plan

    def picture_lines(self) -> int:
        """The height `_frame_to_picture` gives a picture; 0 before a frame
        has said what the source is."""
        if self._source is None:
            return 0
        width, height = self.size or self._source
        frame = np.broadcast_to(np.uint8(0), (height, width, 3))
        if self.target is None:
            return height
        return int(crop_for_mode(frame, self.target.aspect_mode, self.target.aspect).shape[0])


# PyAV is imported lazily on first AVFileSource construction. On macOS the av
# wheel bundles a different libavdevice major version than the cv2 wheel, so as
# av's libavdevice loads on top of cv2's the Obj-C runtime prints a one-time
# "Class AVFFrameReceiver/AVFAudioReceiver is implemented in both ..." warning
# to fd 2 — duplicated AVFoundation device classes, harmless here since neither
# file-decode path touches the avfoundation input device. Hence the
# silence_native_stderr wrapper on the import.
av: Any = None
PYAV_AVAILABLE: bool | None = None  # tri-state: None = not yet probed


def ensure_pyav() -> bool:
    """Import PyAV on demand; cache the result. Returns availability."""
    global av, PYAV_AVAILABLE
    if PYAV_AVAILABLE is not None:
        return PYAV_AVAILABLE
    try:
        # fd-level mute: the objc warning is printed by the runtime as the
        # native libs load, below Python.
        with silence_native_stderr():
            import av as _av

        av = _av
        PYAV_AVAILABLE = True
    except ImportError:
        PYAV_AVAILABLE = False
    return PYAV_AVAILABLE


class _RateScaler:
    """Changes how many samples a second of sound takes: played at the rate
    it came in at, the sound is ``scale`` as long and that much higher. For a
    sink that plays slow, which undoes both. Stands in for the `atempo` graph,
    which keeps the pitch and so leaves such a sink flat."""

    @staticmethod
    def nearest_scale(rate: int, scale: float) -> float:
        """The scale a whole-number resampler rate gives. The picture's
        stamps are scaled by the same figure, or the two drift apart."""
        return round(rate * scale) / rate

    def __init__(self, rate: int, scale: float) -> None:
        self._rate = rate
        self._ready: deque[Any] = deque()
        self._resampler = self._new_resampler(scale)

    def _new_resampler(self, scale: float) -> Any:
        return av.AudioResampler(format="s16", layout="mono", rate=round(self._rate * scale))

    def set_scale(self, scale: float) -> None:
        self.push(None)
        self._resampler = self._new_resampler(scale)

    def push(self, frame: Any) -> None:
        if frame is not None:
            frame.pts = None
        self._ready.extend(self._resampler.resample(frame))

    def pull(self) -> Any:
        if not self._ready:
            raise av.error.BlockingIOError(errno.EAGAIN, "no frame ready")
        return self._ready.popleft()

    def take(self) -> list[Any]:
        """Every frame that is ready."""
        ready = list(self._ready)
        self._ready.clear()
        return ready


class _RaisedAtempo:
    """An `atempo` graph fed sound ``pitch`` as long and that much higher, for
    a sink that plays that much flat whatever its speed."""

    def __init__(self, rate: int, pitch: float, graph: Any) -> None:
        self._rate = rate
        self._scaler = _RateScaler(rate, pitch)
        self._graph = graph

    def push(self, frame: Any) -> None:
        self._scaler.push(frame)
        for raised in self._scaler.take():
            raised.sample_rate = self._rate
            raised.pts = None
            self._graph.push(raised)
        if frame is None:
            self._graph.push(None)

    def pull(self) -> Any:
        return self._graph.pull()


def _build_atempo(target_sample_rate: int, tempo_scale: float) -> tuple[Any, Any]:
    """Build a one-stage `atempo` filter graph that time-compresses mono/s16
    audio (pitch-preserving) by ``1 / tempo_scale``. Fed the s16/mono/
    target_sample_rate frames the AVFileSource resampler already produces, so
    the abuffer format is fixed. Used by the bitmap+DAC tempo-compensation path
    (see AVFileSource + the `video.py` note in docs/architecture.md).

    Callers keep ``tempo_scale`` in 0.5..1.0 (validate_dac_bitmap_tempo_cfg,
    TEMPO_SCALE_MIN), so ``1/tempo_scale`` lands in 1.0..2.0 — inside atempo's
    single-stage 0.5..2.0 range. Requires PyAV (`ensure_pyav()` first).

    Returns the graph and its `atempo` filter, whose ``tempo`` command
    retunes the ratio mid-stream (`AVFileSource._apply_pending_tempo`)."""
    graph = av.filter.Graph()
    abuffer = graph.add(
        "abuffer",
        sample_rate=str(target_sample_rate),
        sample_fmt="s16",
        channel_layout="mono",
        time_base=f"1/{target_sample_rate}",
    )
    atempo = graph.add("atempo", f"{1.0 / tempo_scale:.6f}")
    sink = graph.add("abuffersink")
    abuffer.link_to(atempo)
    atempo.link_to(sink)
    graph.configure()
    return graph, atempo


def decode_audio_full(path: str, target_sample_rate: int) -> np.ndarray:
    """Decode the entire audio track of ``path`` to mono int16 at
    ``target_sample_rate``, for the measuring scripts under scripts/diags/.

    Raises RuntimeError if PyAV isn't available or there's no audio stream
    in the container."""
    if not ensure_pyav():
        raise RuntimeError(
            "PyAV not installed; install with `uv tool install --force 'c64cast[all]'`"
        )
    container = av_open(path)
    try:
        if not container.streams.audio:
            raise RuntimeError(f"no audio stream in {path}")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=target_sample_rate)
        chunks: list[np.ndarray] = [np.zeros(0, dtype=np.int16)]
        # The trailing None flushes the filter tail the resampler holds back.
        for frame in itertools.chain(container.decode(container.streams.audio[0]), [None]):
            for resampled in resampler.resample(frame):
                chunks.append(resampled.to_ndarray().reshape(-1).astype(np.int16, copy=False))
    finally:
        container.close()
    return np.concatenate(chunks)


def _nominal_fps(v_stream: Any) -> float:
    return float(v_stream.average_rate) if v_stream.average_rate else 30.0


def _frame_to_scan_bgr(frame: Any, plan: _DecodePlan) -> np.ndarray:
    """Convert one decoded frame to a BGR ndarray, downscaling DURING the
    yuv→bgr swscale pass when ``plan`` has a decode size for its size."""
    plan.update(frame)
    decode_size = plan.size
    if decode_size is not None:
        return frame.reformat(
            width=decode_size[0], height=decode_size[1], format="bgr24"
        ).to_ndarray()
    return frame.to_ndarray(format="bgr24")


def _frame_to_picture(frame: Any, plan: _DecodePlan) -> np.ndarray:
    """``frame`` converted (`_frame_to_scan_bgr`) and cut to the picture its
    plan's aspect mode keeps (`_trim_to_crop`)."""
    img = _frame_to_scan_bgr(frame, plan)
    return img if plan.target is None else _trim_to_crop(img, plan.target)


class RemoteScanStalled(RuntimeError):
    """A network input went `_REMOTE_READ_TIMEOUT_S` without a picture
    during the color pre-scan."""


def _video_frames(container: Any, path: str, v_stream: Any) -> Iterator[Any]:
    """``container.decode(v_stream)``, raising `RemoteScanStalled` on a
    network input once reading goes `_REMOTE_READ_TIMEOUT_S` without a
    picture. ``decode(v_stream)`` reads the other streams' packets inside
    PyAV's generator, so a live stream whose picture never comes kept it
    reading for good while every read answered within PyAV's own bound."""
    bounded = not _is_local_file(path)
    since = time.monotonic()
    for packet in container.demux():
        if bounded and time.monotonic() - since > _REMOTE_READ_TIMEOUT_S:
            raise RemoteScanStalled(
                f"the media server sent no picture within {_REMOTE_READ_TIMEOUT_S:g} s"
            )
        if packet.stream is v_stream:
            for frame in packet.decode():
                yield frame
                since = time.monotonic()


def _source_duration_s(container: Any, v_stream: Any) -> float | None:
    """Playback duration of ``v_stream`` (any stream) in seconds, or None when unknown.

    Prefers the stream's own duration (stream time_base units); falls back to
    the container duration (AV_TIME_BASE microseconds). None on a live/unbounded
    stream where neither is set — the caller then decodes sequentially."""
    stream_s = timestamp_s(v_stream.duration, v_stream.time_base)
    if stream_s is not None:
        return stream_s
    if container.duration is not None:
        return float(container.duration) / float(av.time_base)
    return None


def _coarse_to_fine(count: int) -> Iterator[int]:
    """``range(count)`` in bit-reversed order, so the part taken before an
    early stop is spread over the whole range. 0 comes last: a video's opening
    is often black."""
    bits = (count - 1).bit_length()
    for i in range(1, 1 << bits):
        n = int(f"{i:0{bits}b}"[::-1], 2)
        if n < count:
            yield n
    yield 0


def _budgeted_order(count: int) -> list[int]:
    """`_coarse_to_fine`, with the samples no budget cuts short in timeline
    order but for the first two, which are swapped. A server without Range
    support fails the first jump back, and everything read up to there is read
    again by the sequential fallback."""
    order = list(_coarse_to_fine(count))
    always = sorted(order[:_PRESCAN_MIN_SAMPLES])
    always[:2] = always[1::-1]
    return always + order[_PRESCAN_MIN_SAMPLES:]


def _budget_spent(deadline: float | None, taken: int) -> bool:
    return deadline is not None and taken >= _PRESCAN_MIN_SAMPLES and time.monotonic() >= deadline


def _seek_sample_frames(
    container: Any,
    path: str,
    v_stream: Any,
    accumulators: list[Any],
    max_samples: int,
    duration_s: float,
    decode_target: DecodeTarget | None,
    deadline: float | None = None,
) -> int:
    """Seek to ``max_samples`` evenly spaced timestamps across ``duration_s``,
    decode one frame at each, feed the accumulators. Returns the number of
    frames actually sampled (0 = seeking produced nothing → caller falls back).

    Seeks land on the keyframe at/before each target (``backward``), which is
    exactly right for color statistics — they're distribution-based, so a
    keyframe near each timestamp represents that region as well as an exact
    frame would, and keyframe-only seeking is the point: it makes the scan
    roughly constant-time regardless of file length or codec (a full-decode
    scan of a long/4K source is decode-bound and scales with the whole file).

    Past ``deadline`` (``time.monotonic``) it stops once it has
    `_PRESCAN_MIN_SAMPLES`. A jump back that lands later drops the deadline
    and takes the rest in timeline order: FFmpeg reads an MKV from a server
    without Range support straight on through every seek, so stopping early
    can sample only its opening, and each further jump back only its end."""
    time_base = v_stream.time_base
    if not time_base:
        return 0
    start_time = v_stream.start_time or 0
    plan = _DecodePlan(decode_target)
    taken = 0
    last: tuple[int, int] | None = None
    order = iter(range(max_samples) if deadline is None else _budgeted_order(max_samples))
    while (n := next(order, None)) is not None:
        # Interval midpoints, so the last target is not at/after EOF, where it
        # can decode to nothing.
        target_s = (n + 0.5) / max_samples * duration_s
        ts = start_time + int(target_s / time_base)
        _seek(container, path, ts, stream=v_stream)  # backward=True (default) → keyframe ≤ ts
        frame = next(_video_frames(container, path, v_stream), None)
        if frame is None:
            continue
        if last is not None and n < last[0] and frame.pts > last[1]:
            deadline = None
            order = iter(range(last[0] + 1, max_samples))
        last = (n, frame.pts)
        img = _frame_to_picture(frame, plan)
        for acc in accumulators:
            acc.add(img)
        taken += 1
        if _budget_spent(deadline, taken):
            break
    return taken


def _decode_sample_frames(
    container: Any,
    path: str,
    v_stream: Any,
    accumulators: list[Any],
    max_samples: int,
    decode_target: DecodeTarget | None,
    deadline: float | None = None,
) -> None:
    """Sequential-decode fallback: stride through decoded frames and feed up to
    ``max_samples`` into the accumulators. Used when the source can't seek or
    has no known duration (live streams). Decode-bound, but the only option for
    a non-seekable source. Stride comes from the frame count when known.

    Past ``deadline`` (``time.monotonic``) it stops once it has
    `_PRESCAN_MIN_SAMPLES`."""
    total = v_stream.frames or 0
    stride = -(-total // max_samples) if total else 5
    taken = 0
    plan = _DecodePlan(decode_target)
    for i, frame in enumerate(_video_frames(container, path, v_stream)):
        if i % stride:
            continue
        img = _frame_to_picture(frame, plan)
        for acc in accumulators:
            acc.add(img)
        taken += 1
        if taken >= max_samples or _budget_spent(deadline, taken):
            break


class _SampleProgressTap:
    """An accumulator that only counts: reports ``n / total`` to ``notify``
    per sampled frame, so a caller can show scan progress without the
    sampling functions knowing anything beyond their accumulator list. Under a
    ``budget_s``, running from here, a scan ends at whichever of its total and
    its budget comes first (`_budget_spent`), and so does the fraction."""

    def __init__(self, total: int, notify: Callable[[float], None], budget_s: float | None = None):
        self._total = max(1, total)
        self._notify = notify
        self._budget_s = budget_s
        self._started = time.monotonic()
        self._n = 0

    def add(self, img: Any) -> None:
        self._n += 1
        done = self._n / self._total
        if self._budget_s is not None:
            spent = (time.monotonic() - self._started) / self._budget_s
            done = max(done, min(spent, self._n / _PRESCAN_MIN_SAMPLES, 1.0))
        self._notify(done)


def scan_video_samples(
    path: str,
    accumulators: list[Any],
    max_samples: int = 120,
    decode_target: DecodeTarget | None = None,
    on_progress: Callable[[float], None] | None = None,
    budget_s: float | None = None,
) -> bool:
    """Sample up to ``max_samples`` frames spread across ``path`` and feed each
    into every accumulator's ``.add(img_bgr)``.

    Prefers **seek-sampled** collection (`_seek_sample_frames`): jump to evenly
    spaced timestamps and decode one keyframe each, so the scan is roughly
    constant-time regardless of length/codec. Falls back to a sequential decode
    (`_decode_sample_frames`) when the source has no known duration (a live
    stream) or seeking yields nothing (non-seekable). Blocking — call at scene
    setup, before playback. Returns True on a clean scan, False when PyAV is
    unavailable or decode failed (callers then treat each accumulator's result
    as None). Shared by the auto_fit and force_palette pre-scans so a source is
    decoded ONCE for both.

    ``decode_target`` (the display mode's frame_target_size) downscales
    each sampled frame DURING the yuv→bgr swscale pass (same win as playback —
    see _plan_decode_size). Color statistics are distribution-based, so the
    downscaled frame yields the same fit/palette as the full-res one at a
    fraction of the cost.

    ``on_progress`` (fraction 0..1) is called per sampled frame. The sequential
    fallback and a spent budget may sample fewer than ``max_samples`` frames, so
    the fraction can end short of 1.0 — callers mark their own completion.

    ``budget_s`` stops the sampling that long after the open, once it has
    `_PRESCAN_MIN_SAMPLES`. It does not apply to a source with a length that
    cannot seek: its opening alone would set the colors of the whole video.
    """
    if not accumulators or not ensure_pyav():
        return False
    if on_progress is not None:
        accumulators = [*accumulators, _SampleProgressTap(max_samples, on_progress, budget_s)]
    try:
        container = av_open(path)
        deadline = None if budget_s is None else time.monotonic() + budget_s
        try:
            v_stream = container.streams.video[0]
            v_stream.codec_context.thread_type = "AUTO"
            duration_s = _source_duration_s(container, v_stream)
            seeked = False
            if duration_s is not None and duration_s > 0:
                try:
                    seeked = (
                        _seek_sample_frames(
                            container,
                            path,
                            v_stream,
                            accumulators,
                            max_samples,
                            duration_s,
                            decode_target,
                            deadline,
                        )
                        > 0
                    )
                except RemoteSeekStalled:
                    # The abandoned seek owns the container now.
                    container = None
                    raise
                except RemoteScanStalled:
                    raise
                except Exception as e:
                    # Non-seekable source: fall through to sequential decode.
                    log.debug(
                        "seek-sampled pre-scan of %s failed (%s); using sequential decode",
                        media_log_name(path),
                        media_error_text(e),
                    )
            if not seeked:
                # Re-open to reset any partial seek state.
                container.close()
                container = av_open(path)
                v_stream = container.streams.video[0]
                v_stream.codec_context.thread_type = "AUTO"
                _decode_sample_frames(
                    container,
                    path,
                    v_stream,
                    accumulators,
                    max_samples,
                    decode_target,
                    None if duration_s else deadline,
                )
        finally:
            if container is not None:
                container.close()
    except Exception as e:
        log.warning(
            "color pre-scan of %s failed (%s); skipping", media_log_name(path), media_error_text(e)
        )
        return False
    return True


def prescan_source_color(
    path: str,
    *,
    fit_strength: float | None = None,
    map_colors: int | None = None,
    map_indices: list[int] | None = None,
    frames: FrameSampler | None = None,
    decode_target: DecodeTarget | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> tuple[ColorFit | None, ColorMap | None]:
    """Pre-scan a video once and derive the enabled per-source color stages.

    ``fit_strength`` not None enables the adaptive ColorFit ([color].auto_fit);
    ``map_colors``/``map_indices`` not None/empty enables the forced-palette
    ColorMap ([color].force_palette). Both stages share a single decode pass,
    and so does ``frames``, which keeps the sampled frames for a derivation that
    needs the fit first ([color].hardware_palette).
    ``decode_target`` downscales sampled frames during decode (see
    scan_video_samples), and a network input is sampled on a budget of
    `_REMOTE_PRESCAN_S`. Returns (ColorFit|None, ColorMap|None); a disabled or
    failed stage is None, so callers can unconditionally pass the results to
    set_color_fit / set_color_map. A failed scan also empties ``frames``, so
    nothing is fitted to, or kept from, a partial pass. See
    palette.ColorFitAccumulator / palette.ColorMapAccumulator.
    """
    fit_acc = ColorFitAccumulator(strength=fit_strength) if fit_strength is not None else None
    map_acc = (
        ColorMapAccumulator(n_colors=map_colors or 16, indices=map_indices)
        if (map_colors is not None or map_indices)
        else None
    )
    accs = [a for a in (fit_acc, map_acc, frames) if a is not None]
    if not scan_video_samples(
        path,
        accs,
        decode_target=decode_target,
        on_progress=on_progress,
        budget_s=None if _is_local_file(path) else _REMOTE_PRESCAN_S,
    ):
        if frames is not None:
            frames.frames.clear()
        return None, None
    return (fit_acc.result() if fit_acc else None, map_acc.result() if map_acc else None)


def prescan_color_fit(path: str, *, strength: float = 1.0) -> ColorFit | None:
    """Back-compat thin wrapper over `prescan_source_color` (auto_fit only)."""
    fit, _ = prescan_source_color(path, fit_strength=strength)
    return fit


#: How long a camera may go without a frame before it counts as gone. Many
#: frame periods even at a low rate.
FRAME_STALE_S = 0.5

#: How long `WebcamSource.read` keeps serving a gone camera's last frame before
#: it serves black, so a cable knocked out and pushed back costs no blank.
CAMERA_LOSS_GRACE_S = 3.0


class WebcamSource:
    """Always-on shared camera broker.

    A single `cv2.VideoCapture` can only be pull-read by one consumer — every
    `.read()` consumes the next frame off the device and concurrent reads from
    two threads aren't safe. So instead of letting each consumer pull the
    device directly, one background grab thread owns the capture, continuously
    reads the newest frame, and hands out independent *copies* to any number of
    consumers via `read()`. That lets the webcam scene (when active) and the
    vision controller (always) share a single physical camera with no
    contention — see [c64cast/control/vision.py](../control/vision.py).

    Returning the latest grabbed frame (rather than blocking for the next one)
    also keeps the live-webcam path low-latency: a consumer always gets the
    freshest available frame and stale ones are simply overwritten.
    """

    def __init__(self, device: int | str):
        # -1 = system default camera, mirroring the audio convention. OpenCV has
        # no portable default sentinel (passing -1 errors with "out device of
        # bound"), but index 0 is the platform default on AVFoundation, V4L2,
        # DSHOW and MSMF alike.
        #
        # A string-resolved device also carries the backend it was enumerated
        # against, since the enumerated index is only valid for that
        # apiPreference; an int device resolves to backend=None and the
        # single-arg CAP_ANY open.
        from c64cast.control import camera

        self._device = device
        index, backend = camera.resolve_camera_index(device)
        self.cap: cv2.VideoCapture | None = (
            cv2.VideoCapture(index, backend) if backend is not None else cv2.VideoCapture(index)
        )
        if not self.cap.isOpened():
            raise RuntimeError(f"Could not open video device {device!r} (cv2 index {index})")
        self._lock = threading.Lock()
        self._latest: np.ndarray | None = None
        self._latest_at = time.monotonic()
        self._lost = False
        # manual=True: the grab loop blocks in cap.read() at the device frame
        # rate, so it paces itself.
        self._poll = PollThread(self._grab_loop, name="webcam-grab", manual=True, join_timeout=1.0)
        self._poll.start()

    def _grab_loop(self, stop: threading.Event) -> None:
        while not stop.is_set() and self.cap is not None:
            self._grab_step(stop)

    def _grab_step(self, stop: threading.Event) -> None:
        """One read, marking the camera lost once no frame has come for
        `FRAME_STALE_S`. OpenCV's `VideoCapture.read()` answers
        ``(False, None)`` for a device that is gone; AVFoundation can also sit
        in `read()` for a while first, which is why loss is judged by the time
        since the last good frame rather than by counting failed reads."""
        cap = self.cap
        if cap is None:
            return
        ok, img = cap.read()
        now = time.monotonic()
        if ok:
            with self._lock:
                self._latest, self._latest_at = img, now
            if self._lost:
                log.info("camera %r is back", self._device)
                self._lost = False
            return
        if now - self._latest_at >= FRAME_STALE_S and not self._lost:
            self._lost = True
            log.warning(
                "camera %r stopped sending frames; holding its last frame for %.0f s, "
                "then black until it sends again",
                self._device,
                CAMERA_LOSS_GRACE_S,
            )
        stop.wait(0.01)

    def read(self) -> np.ndarray | None:
        """Return an independent copy of the most recent grabbed frame, or a
        black one of the same size once the camera has sent nothing for
        `CAMERA_LOSS_GRACE_S`.

        Copies so concurrent consumers can't race the grab thread's in-place
        overwrite or each other's downstream mutations (flip/crop/smoothing)."""
        with self._lock:
            if self._latest is None:
                return None
            if time.monotonic() - self._latest_at >= CAMERA_LOSS_GRACE_S:
                return np.zeros_like(self._latest)
            return self._latest.copy()

    def read_live(self) -> np.ndarray | None:
        """Like `read`, but None once the latest frame is older than
        `FRAME_STALE_S`: for a consumer that would act on what the frame shows,
        which a frame held over from a camera that went away no longer does."""
        with self._lock:
            if self._latest is None or time.monotonic() - self._latest_at >= FRAME_STALE_S:
                return None
            return self._latest.copy()

    def release(self) -> None:
        self._poll.stop()
        with self._lock:
            self._latest = None
        if self.cap is not None:
            self.cap.release()
            self.cap = None


class _TempoStage(NamedTuple):
    """How the sound is compressed to a tempo map: `AVFileSource`'s
    ``tempo_by_rate``, ``tempo_pitch`` and ``tempo_follow``."""

    by_rate: bool
    pitch: float
    follow: bool


class _BufferRefresh:
    """Decodes pictures already waiting in a video buffer again, for a display
    mode that shows more of them than they were decoded for. On a container
    and a thread of its own: read again through the demuxer's, they would hold
    up the sound that comes after them."""

    def __init__(
        self,
        path: str,
        target: DecodeTarget | None,
        wanted: dict[int, float],
        waiting: Callable[[float], bool],
        replace: Callable[[float, np.ndarray], None],
    ) -> None:
        """``wanted`` maps a frame's own timestamp to its stamp in the buffer.
        ``waiting`` says whether a stamp is still there."""
        self._path = path
        self._plan = _DecodePlan(target)
        self._wanted = wanted
        self._waiting = waiting
        self._replace = replace
        self._poll = PollThread(self._run, name="av-refresh", manual=True, join_timeout=1.0)

    def start(self) -> None:
        self._poll.start()

    def cancel(self) -> None:
        """Without waiting for the thread; `close` does."""
        self._poll.stop_event.set()

    def close(self) -> None:
        self._poll.stop()

    def _run(self, stop: threading.Event) -> None:
        try:
            self._decode(stop)
        except Exception as e:
            log.warning(
                "av %s: could not decode the waiting pictures again (%s); they show as they are",
                media_log_name(self._path),
                media_error_text(e),
            )

    def _decode(self, stop: threading.Event) -> None:
        container = av_open(self._path)
        closer = _ContainerCloser(container)
        try:
            v_stream = container.streams.video[0]
            v_stream.codec_context.thread_type = "AUTO"
            _seek(container, self._path, min(self._wanted), closer=closer, stream=v_stream)
            last = max(self._wanted)
            for frame in _video_frames(container, self._path, v_stream):
                if stop.is_set():
                    return
                stamp = self._wanted.get(frame.pts)
                if stamp is not None and self._waiting(stamp):
                    self._replace(stamp, _frame_to_picture(frame, self._plan))
                if frame.pts is not None and frame.pts >= last:
                    return
        finally:
            closer.release()


class AVFileSource:
    """PyAV-backed demuxer with shared PTS."""

    # (offset, scale): the clock stamp of content time c is offset + c × scale.
    # The offset keeps a mid-stream retune of the scale continuous
    # (`_apply_pending_tempo`). One tuple, because `move_tempo` stores it off
    # the demux thread, and an offset read with another map's scale is off by
    # the whole position times the change.
    _tempo_map = (0.0, 1.0)
    # The retune the scene asked for, applied by the demux thread at its next
    # packet, and the atempo filter it retunes.
    _pending_tempo: float | None = None
    _pending_by_rate = False
    _tempo_frozen = False
    _atempo_filter: Any = None
    _tempo_pitch = 1.0
    # What `move_tempo` asked the sound to be compressed by, until the demux
    # thread builds it.
    _tempo_stage_due: _TempoStage | None = None
    _refresh: _BufferRefresh | None = None
    # The newest decoded picture before the pass's target, held until one at
    # or after it arrives; see `_admit_frame`.
    _pre_target: Any = None
    # Whether the pending seek is decoded up to its target (`request_seek`).
    _pending_exact = True
    # Content time of the held picture once it was queued ahead of a picture at
    # the target; a later one before the target must be newer to follow it.
    _released_s: float | None = None
    # Stream seconds of file position 0, None when neither stream says.
    _origin_s: float | None = None
    _audio_url: str | None = None
    _on_scan_progress: Callable[[float], None] | None = None
    # Stream seconds of the last sound the peak scan read, None unless it read
    # them all.
    _sound_end_s: float | None = None
    _read_watch: _SplitReadWatch | None = None
    # The wait before the next try at lost segments and where it starts reading.
    _lost_read_retry: tuple[float, float] | None = None
    # Content time up to which a new try at lost segments decodes pictures
    # already queued.
    _requeued_to_s: float | None = None

    def __init__(
        self,
        path: str,
        target_sample_rate: int,
        max_video_buffer: int = 240,
        source_noise_gate_enabled: bool = False,
        scan_audio_peak: bool = True,
        start_s: float = 0.0,
        decode_target: DecodeTarget | None = None,
        tempo_scale: float = 1.0,
        tempo_follow: bool = False,
        tempo_by_rate: bool = False,
        tempo_pitch: float = 1.0,
        audio_url: str | None = None,
        on_scan_progress: Callable[[float], None] | None = None,
    ):
        """``on_scan_progress`` is called through the peak scan with the
        fraction of the sound it has read, from 0 once the scan starts.

        ``audio_url`` is the HLS stream carrying the sound when ``path`` is
        one carrying only the picture (`open_split_streams`).

        ``tempo_follow`` builds the atempo graph even at ``tempo_scale``
        1.0, so `request_tempo_scale` can retune it: a scene following the
        drain may start a run from a followed 1.0. ``tempo_by_rate``
        compensates by resampling rather than through `atempo`, for a sink
        whose slowness lowers the pitch along with the tempo. Without it,
        ``tempo_pitch`` is the fraction such a sink lowers the pitch to
        whatever its speed: that much is resampled and `atempo` does the
        rest."""
        if not ensure_pyav():
            raise RuntimeError(
                "PyAV not installed; install with `uv tool install --force 'c64cast[all]'`"
            )

        self.path = path
        self._audio_url = audio_url
        self._on_scan_progress = on_scan_progress
        self.target_sr = target_sample_rate
        self.max_video_buffer = max_video_buffer
        # The display mode's frame_target_size (or None). When set, the demux
        # loop downscales each frame to a headroom multiple of it during the
        # yuv→bgr swscale pass instead of converting the full source frame; the
        # size is planned from each frame size the stream decodes to (_DecodePlan).
        self._decode_plan = _DecodePlan(decode_target)
        # PTS (rebased, seconds) of the frame current_frame() last returned —
        # the A/V-lag telemetry in VideoScene reads it as displayed_frame_pts.
        self.last_frame_pts: float = 0.0
        # Seconds into the source to begin playback (0 = from the start). The
        # container seeks to the keyframe at/just-before it, and the pictures
        # and sound before it are dropped, so VideoScene's from-0 playback
        # clock lines up with the file position start_s.
        self.start_s = max(0.0, start_s)
        # Stream seconds subtracted from a timestamp to put it on the content
        # timeline: the stream origin plus start_s, or after a transport seek
        # the stream origin, which makes the content time the file position.
        # Without a stream origin, None until the first decoded timestamp, which
        # then sets it so that timestamp lands on `_pts_anchor_target`.
        self._pts_offset: float | None = None
        # The content time this pass starts at: 0.0 for the initial pass, or a
        # landed transport seek's target_s. Pictures and sound before it are
        # dropped.
        self._pts_anchor_target: float = 0.0
        # Transport. Guarded by self._lock alongside _video_buf: a pending seek
        # is a target_s float or None, consumed by the demux thread between
        # passes (_demux_loop), never inside a live demux(). set_muted latches
        # audio off once a scene's transport is touched.
        self._pending_seek: float | None = None
        self._muted = False

        self.container = av_open(path) if audio_url is None else open_split_streams(path, audio_url)
        self.v_stream = self.container.streams.video[0]
        self.a_stream = self.container.streams.audio[0] if self.container.streams.audio else None

        self.video_fps = _nominal_fps(self.v_stream)
        self.video_time_base = float(self.v_stream.time_base or 0)
        # Source duration in seconds, for absolute-jog mapping and seek/loop
        # clamping. None when the container does not report one.
        self.duration_s: float | None = (
            self.container.duration / 1_000_000 if self.container.duration else None
        )

        self._origin_s = self._stream_origin()

        # Before any demux, so there is no decoder state to flush.
        # Whole-container seek in AV_TIME_BASE units (microseconds); backward
        # lands on the keyframe <= target; the pictures and sound it decodes
        # before start_s are dropped, so playback starts at start_s.
        if self.start_s > 0:
            # A stall raises out of here, leaving the container to the
            # abandoned seek (RemoteSeekStalled).
            _seek(self.container, path, self._seek_us(self.start_s))
            if self._origin_s is not None:
                self._pts_offset = self._origin_s + self.start_s
            log.info("av %s: seek to start_s=%.3fs", media_short_name(self.path), self.start_s)

        if self.a_stream is not None:
            self._resampler = av.AudioResampler(
                format="s16", layout="mono", rate=target_sample_rate
            )
        else:
            self._resampler = None

        # Bitmap + $D418-DAC tempo compensation. On the host-DMA 4-bit DAC path
        # over a bitmap display mode, the frame writes and REU copies stretch
        # playback to ~1/tempo_scale, so the content is pre-compressed by the
        # inverse factor: audio through an `atempo` graph at 1/tempo_scale (or
        # by resampling, `tempo_by_rate`), video PTS × tempo_scale. 1.0 is a
        # no-op. atempo spans 0.5..2.0 per stage, which is why
        # validate_dac_bitmap_tempo_cfg holds tempo_scale ≥ 0.5.
        #
        # See docs/architecture/video-color.md#bitmap--d418-dac-tempo-compensation-tempo_scale.
        # A file with no sound plays on the wall clock, which has no drain to
        # compensate for.
        if tempo_by_rate:
            tempo_scale = _RateScaler.nearest_scale(target_sample_rate, tempo_scale)
        self._tempo_map = (0.0, tempo_scale if self.a_stream is not None else 1.0)
        # av.filter.Graph when tempo compensation is active, else None. Typed Any
        # because `av` is a lazily-imported module-global (`av: Any`), so
        # `av.filter.Graph` is not usable as a static type here.
        self._atempo_graph: Any = None
        self._tempo_by_rate = tempo_by_rate
        self._tempo_pitch = _RateScaler.nearest_scale(target_sample_rate, tempo_pitch)
        if self.a_stream is not None and (tempo_scale < 1.0 or tempo_follow):
            self._atempo_graph, self._atempo_filter = self._new_tempo_stage(tempo_scale)
            log.info(
                "av %s: DAC tempo compensation ON (s=%.4f, by %s)",
                media_short_name(self.path),
                tempo_scale,
                "resampling" if tempo_by_rate else "atempo",
            )

        # PTS-sorted decoded video frames: (pts_seconds, BGR np.ndarray)
        self._video_buf: list[tuple[float, np.ndarray]] = []
        # (timestamp in the file, stamp in the buffer) of the newest frames
        # queued, enough for a full buffer at its most grown.
        self._queued_stamps: deque[tuple[int, float]] = deque(maxlen=2 * max_video_buffer)
        # Set by VideoScene; None skips the work. A change of display mode sets
        # another under a running demuxer, so read it once per use.
        self.shot_tracker: ShotTracker | PaletteShotTracker | None = None
        # Shot cuts among the buffered frames, by the cut frame's pts.
        self._shot_marks: dict[float, ShotFit | PaletteShot] = {}
        self._shot_due: ShotFit | PaletteShot | None = None
        self._shown_frame: np.ndarray | None = None
        self._lock = threading.Lock()
        # Wakes a demux thread parked at EOF (_await_seek_after_eof) when a
        # seek is requested or the source closes.
        self._wake = threading.Condition(self._lock)
        self._eof = False
        # Set when the demux thread has returned for good (closed or crashed),
        # so a seek requested after that cannot hold `finished` off forever.
        self._demux_exited = False
        # close() releases the container through this, so a transport seek
        # still inside FFmpeg closes it when it returns (RemoteSeekStalled).
        self._closer = _ContainerCloser(self.container)
        self._closed = False
        self._demux_poll: PollThread | None = None
        self._audio_push: Callable[..., object] | None = None
        self._audio_end: Callable[[], object] | None = None
        self._audio_epoch: Callable[[], int] | None = None
        # Where on the content timeline (rebased, unscaled seconds) the audio
        # this pass has fed toward the sink ends, sound and silence alike; None
        # until the pass feeds its first. Demux-thread state, reset by a seek.
        # See `_align_audio_frame`.
        self._audio_fed_s: float | None = None
        # Resampled samples still to drop from the front of the next audio:
        # the part of a packet that overlaps audio already fed.
        self._audio_trim = 0
        # Content time of the newest decoded picture this pass, and the
        # furthest behind it the file has written a packet of audio; both
        # reset by a seek. See `_fill_dry_stretch`.
        self._video_read_s: float | None = None
        self._audio_lag_s = 0.0
        # How far this pass's audio timestamps are shifted to follow on past
        # a discontinuity, and whether it has been warned of; reset by a seek.
        # See `_audio_frame_start`.
        self._audio_shift_s = 0.0
        self._audio_jump_warned = False
        # The stall lead the dry fill takes (`_watch_dry_pace`), judged over a
        # `_dry_window` (wall time, frames taken by then, the clock's last
        # read position by then) and kept
        # until audio comes again, a seek or a mute: the fill keeps its lead
        # over the sink's buffering for the rest of that stretch, instead of
        # stalling again each time a frame drains.
        self._dry_stall_level = 0
        self._dry_window: tuple[float, int, float | None] | None = None
        # What the consumer has done, for `_watch_dry_pace`: frames it took
        # off the buffer, and its last clock read (wall time, position).
        self._frames_taken = 0
        self._clock_read: tuple[float, float] | None = None
        # The clock the consumer last chose a frame by on this pass, for the
        # palette tracker to see how far ahead the decode runs.
        self._shown_pts: float | None = None

        # Unity gain when there is no audio stream or the scan fails.
        self.audio_gain: float = 1.0
        # Pre-gain noise gate threshold, for the dither-on path only, where the
        # dither would otherwise paint hiss across the amplified noise floor.
        # With dither off there is no jitter to suppress and the hard per-sample
        # gate slices every zero-crossing of a quiet tone, which is heard as
        # "many short segments stitched together" — so it is off by default and
        # callers pass source_noise_gate_enabled=True alongside dither. Zero =
        # no gate.
        self.audio_noise_gate: int = 0
        # The peak scan is a full end-to-end audio decode (~0.5 s on a 2.5-min
        # clip) whose only product is audio_gain, so a caller that will not push
        # audio passes scan_audio_peak=False and keeps gain at unity.
        if self.a_stream is not None and scan_audio_peak:
            peak = self._scan_audio_peak()
            self.audio_gain = _compute_normalization_gain(peak)
            if source_noise_gate_enabled and self.audio_gain > 1.0:
                self.audio_noise_gate = int(NEUTRAL_BAND_INT16 / self.audio_gain)
            gate_str = f"±{self.audio_noise_gate}" if self.audio_noise_gate else "off"
            log.info(
                "av %s: audio peak=%d → gain=%.2fx, noise gate %s",
                media_short_name(self.path),
                peak,
                self.audio_gain,
                gate_str,
            )
        if audio_url is not None:
            self._read_watch = self._watch_split_reads()

    def _watch_split_reads(self) -> _SplitReadWatch | None:
        """None for a live stream, which has no end to fall short of."""
        if self.duration_s is None:
            return None
        assert self.a_stream is not None  # open_split_streams refuses one without
        origin = self._origin_s or 0.0
        starts = {
            s.index: timestamp_s(s.start_time, s.time_base) or origin
            for s in (self.v_stream, self.a_stream)
        }
        # The container's length is that of the picture's playlist.
        ends = {self.v_stream.index: starts[self.v_stream.index] + self.duration_s}
        if self._sound_end_s is not None:
            ends[self.a_stream.index] = self._sound_end_s
        watch = _SplitReadWatch(starts, ends)
        watch.restart(origin + self.start_s)
        return watch

    def _report_scan(self, fraction: float) -> None:
        if self._on_scan_progress is not None:
            self._on_scan_progress(min(1.0, max(0.0, fraction)))

    def _scan_audio_peak(self) -> int:
        """Decode the audio stream end-to-end via a throwaway container +
        resampler (the main one is positioned for playback) and return the
        peak abs int16 value across all samples. Returns 0 if the stream is
        empty or decoding fails — caller treats 0 as "no normalization."

        Cost: one extra full-decode of audio packets per scene setup,
        typically <1 s for a 60 s video. The playlist's interstitial
        already gives us several seconds of cover before a video paints
        its first frame."""
        peak = 0
        path = self._audio_url or self.path
        self._report_scan(0.0)
        try:
            container = av_open(path)
            try:
                a_stream = container.streams.audio[0]
                # With a start_s seek, normalize over [start_s, end] only, so
                # the gain reflects what is actually heard.
                if self.start_s > 0:
                    try:
                        _seek(container, path, self._seek_us(self.start_s))
                    except RemoteSeekStalled:
                        container = None
                        raise
                resampler = av.AudioResampler(format="s16", layout="mono", rate=self.target_sr)
                bounded = not _is_local_file(path)
                length_s = _source_duration_s(container, a_stream)
                live = length_s is None
                first_s = timestamp_s(a_stream.start_time, a_stream.time_base) or 0.0
                opened = last_sound = time.monotonic()
                sound_end_s: float | None = None
                # Every stream, not just the audio: PyAV reads the packets of
                # the others inside its generator, where no bound is checked,
                # and a stream can carry no audio at all.
                for packet in container.demux():
                    if bounded:
                        now = time.monotonic()
                        if packet.stream is a_stream:
                            last_sound = now
                        stop = self._peak_scan_stop(now - opened, now - last_sound, live)
                        if stop is not None:
                            log.warning(
                                "av %s: audio peak scan stopped %s; the gain is set from the "
                                "part read",
                                media_short_name(self.path),
                                stop,
                            )
                            break
                    if packet.stream is not a_stream:
                        continue
                    at_s = timestamp_s(packet.pts, packet.time_base)
                    if at_s is not None:
                        sound_end_s = at_s
                    if length_s is None:
                        if bounded:
                            self._report_scan((now - opened) / _REMOTE_PEAK_SCAN_S)
                    elif at_s is not None and length_s > self.start_s:
                        read_s = at_s - first_s - self.start_s
                        self._report_scan(read_s / (length_s - self.start_s))
                    for frame in packet.decode():
                        for resampled in resampler.resample(frame):
                            arr = resampled.to_ndarray().reshape(-1)
                            if arr.size:
                                local_peak = int(np.abs(arr).max())
                                if local_peak > peak:
                                    peak = local_peak
                else:
                    self._sound_end_s = sound_end_s
            finally:
                if container is not None:
                    container.close()
        except RemoteSeekStalled as e:
            log.warning(
                "av %s: audio peak scan skipped (%s); using unity gain", media_log_name(path), e
            )
            return 0
        except (av.error.FFmpegError, RuntimeError) as e:
            log.warning(
                "av %s: audio peak scan failed (%s); using unity gain",
                media_log_name(path),
                media_error_text(e),
            )
            return 0
        except Exception:
            log.exception("av %s: audio peak scan failed; using unity gain", media_log_name(path))
            return 0
        return peak

    @staticmethod
    def _peak_scan_stop(elapsed_s: float, silent_s: float, live: bool) -> str | None:
        """Why the peak scan of a network input stops here, or None to read on:
        a live stream (no length) after `_REMOTE_PEAK_SCAN_S`, and any input
        once `_REMOTE_READ_TIMEOUT_S` passes without a packet of sound."""
        if live and elapsed_s > _REMOTE_PEAK_SCAN_S:
            return f"after {_REMOTE_PEAK_SCAN_S:g} s of a stream with no length"
        if silent_s > _REMOTE_READ_TIMEOUT_S:
            return f"after {_REMOTE_READ_TIMEOUT_S:g} s with no sound"
        return None

    def start(
        self,
        audio_push: Callable[..., object] | None,
        audio_end: Callable[[], object] | None = None,
        audio_epoch: Callable[[], int] | None = None,
    ):
        """Start the demuxer thread. ``audio_push=None`` skips audio decode
        entirely, for a scene that plays silent.

        ``audio_end`` is the sink's ``end_input``, called after the last push
        of every pass that reaches EOF with no seek pending, and when the
        demuxer crashes. Both sinks wait for a prebuffer before
        they play, and a clip whose audio is shorter than it never fills one.
        A seek after EOF starts pushing again, and the sink's next accepted
        push reopens its input, so the call is safe under an A/B loop.

        ``audio_epoch`` is the sink's ``current_flush_epoch``. Each push is
        tagged with the epoch read under the lock `request_seek` takes the
        sink's cut under, so a push decided before a seek is requested is
        dropped and one decided after it is applied is kept, however soon the
        demuxer gets there (see `request_seek`)."""
        self._audio_push = audio_push
        self._audio_end = audio_end
        self._audio_epoch = audio_epoch
        # The loop's stop signal is self._closed, read by the seek/emit paths
        # too, so the PollThread event goes unused; the poll supplies only the
        # daemon-thread start/join lifecycle.
        self._demux_poll = PollThread(
            lambda stop: self._demux_loop(), name="av-demux", manual=True, join_timeout=1.0
        )
        self._demux_poll.start()

    def request_seek[T](
        self,
        target_s: float,
        *,
        unmute: bool = False,
        on_request: Callable[[], T] | None = None,
        exact: bool = True,
    ) -> T | None:
        """Ask the demux thread to seek to `target_s` (absolute seconds from
        file start) at its next opportunity. Coalescing is natural: rapid
        repeated calls (RW/FF ticking, jog) just overwrite the single pending
        slot — the demux thread performs however many real seeks it has
        cycles for. Clears the buffered (stale, pre-seek) frames immediately
        so a caller reading `current_frame` right after doesn't get one.

        ``exact=False`` is for a seek that a newer one will replace within a
        tick (a held FF/RW, a jog): the pass shows the keyframe it lands on
        as the target, with no decode up to the target first, which on a long
        GOP would not finish before the next seek interrupts it. The last
        such seek is followed by an exact one.

        ``on_request`` runs under the same lock, with the seek pending, and
        its result is returned: the splice takes the audio sink's cut there
        (`FlushCut`). Every push the demuxer decides on reads the sink's epoch
        under that lock (`_emit_audio`), so none can straddle the cut: one
        decided before it carries the retired epoch, and the demuxer can
        apply the seek and push the target's audio only after it. Taken
        after this returned, the cut retired that audio too whenever the
        demuxer got there first. ``unmute`` lifts `set_muted` in the same
        critical section, for a resume, so no packet of the old position
        reaches the sink between the two."""
        target_s = max(0.0, target_s)
        with self._lock:
            self._pending_seek = target_s
            self._pending_exact = exact
            # The caller converted target_s with the map in force; a retune
            # applied after the seek would stamp the target off it.
            self._pending_tempo = None
            self._video_buf.clear()
            if self._refresh is not None:
                self._refresh.cancel()
            self._shot_marks.clear()
            self._shot_due = None
            if unmute:
                self._muted = False
            try:
                return on_request() if on_request is not None else None
            finally:
                # The seek stands whether or not the cut raised (the splice
                # falls back to a fresh anchor), so a demuxer parked at EOF
                # still has to be woken to apply it.
                self._wake.notify_all()

    def set_muted(self, muted: bool) -> None:
        """Latch (or unlatch) audio output. While muted, `_emit_audio` drops
        every packet before it reaches the consumer — nothing already queued
        downstream (AudioStreamer / UltimateAudioSampler) is retracted."""
        self._muted = muted

    @property
    def seek_pending(self) -> bool:
        """True while a requested transport seek has not yet been applied by the
        demux thread. VideoScene's resync loop-wrap uses this to avoid re-firing
        transport_seek(A) every frame (each re-fire would flush the first fresh
        post-A audio) until the demuxer clears the pending slot."""
        with self._lock:
            return self._pending_seek is not None

    @property
    def accepts_seeks(self) -> bool:
        """False once the demux thread has returned for good (closed or
        crashed): a seek requested after that is never applied, so an A/B loop
        wrap at EOF cannot restart playback."""
        with self._lock:
            return not self._demux_exited

    def _emit_audio(self, arr: np.ndarray) -> None:
        """Apply the noise gate + normalization gain to a mono int16 sample
        array and hand it to the audio consumer. Shared by the direct path and
        the atempo-compensated path."""
        # Drop audio decoded from the stale pre-seek read position while a seek
        # is pending, or it plays after the splice's flush. A chunk that passes
        # this check just before a seek is requested carries the epoch read
        # with it, which the cut taken in request_seek retires, and the sink
        # drops it. A closed source pushes nothing: a demux thread that
        # outlived close()'s bounded join would otherwise feed a reused
        # sampler that the scene's next setup() has re-armed.
        with self._lock:
            push = self._audio_push
            if self._closed or push is None or self._muted or self._pending_seek is not None:
                return
            epoch = self._audio_epoch() if self._audio_epoch is not None else None
        if self.audio_noise_gate > 0:
            # Zero source-noise-floor samples before gain, or the encoder jitters
            # between NEUTRAL and ±1 at amplified noise levels.
            arr = np.where(np.abs(arr) < self.audio_noise_gate, np.int16(0), arr)
        if self.audio_gain != 1.0:
            arr = np.clip(arr.astype(np.float32) * self.audio_gain, INT16_MIN, INT16_MAX).astype(
                np.int16
            )
        if epoch is None:
            push(arr.astype(np.int16, copy=False))
        else:
            push(arr.astype(np.int16, copy=False), epoch=epoch)

    def _new_tempo_stage(self, scale: float) -> tuple[Any, Any]:
        if self._tempo_by_rate:
            scaler = _RateScaler(self.target_sr, scale)
            return scaler, scaler
        if self._tempo_pitch == 1.0:
            return _build_atempo(self.target_sr, scale)
        graph, atempo = _build_atempo(self.target_sr, scale / self._tempo_pitch)
        return _RaisedAtempo(self.target_sr, self._tempo_pitch, graph), atempo

    def _drain_atempo(self) -> None:
        """Pull every time-compressed frame the atempo graph can currently
        produce and emit it. BlockingIOError = "no frame ready yet" (need more
        input); EOFError = graph fully drained after the EOS push."""
        assert self._atempo_graph is not None
        while True:
            try:
                out = self._atempo_graph.pull()
            except (av.error.BlockingIOError, av.error.EOFError):
                return
            self._emit_audio(out.to_ndarray().reshape(-1))

    def _flush_atempo(self) -> None:
        """At EOF, signal end-of-stream to the atempo graph and drain the
        compressed tail still buffered in the filter (otherwise the last
        fraction of a second is lost). No-op when tempo compensation is off, the
        consumer has gone away, or the scene was torn down mid-stream."""
        if self._atempo_graph is None or self._audio_push is None or self._closed:
            return
        try:
            self._atempo_graph.push(None)
            self._drain_atempo()
        except (av.error.EOFError, av.error.BlockingIOError):
            pass

    def _apply_pending_seek(self) -> bool:
        """Demux-thread-only: if a transport seek is pending, perform it —
        re-seek the container, rebuild per-seek decoder state (resampler,
        atempo graph), and put the content timeline on the file position (design
        decision 2 of the transport plan: the clock IS file position once
        transport is touched — no separate file_offset_s bookkeeping). The
        container lands on the keyframe before the target, and what it decodes
        before the target is dropped (`_admit_frame`, `place_audio_frame`);
        an approximate seek (``exact=False``) has no origin to place that
        against, so the first timestamp read, the keyframe's, becomes the
        target. Returns True if a seek was applied."""
        with self._lock:
            target = self._pending_seek
            exact = self._pending_exact
            self._pending_seek = None
            if target is None:
                return False
            shown = self._shown_frame
            # In the same critical section that retires the request, or
            # `finished` could see neither a pending seek nor a live pass.
            self._eof = False
            # Here too: `move_tempo` pivots on these once no seek is pending.
            self._pts_anchor_target = target
            self._audio_fed_s = None
            self._video_read_s = None
        _seek(self.container, self.path, self._seek_us(target), closer=self._closer)
        if self.a_stream is not None:
            self._resampler = av.AudioResampler(format="s16", layout="mono", rate=self.target_sr)
        if self._atempo_graph is not None:
            self._atempo_graph, self._atempo_filter = self._new_tempo_stage(self._tempo_scale)
        self._pts_offset = self._origin_s if exact else None
        self._pre_target = None
        self._released_s = None
        self._requeued_to_s = None
        if self._read_watch is not None:
            self._read_watch.restart((self._origin_s or 0.0) + target)
        self._audio_trim = 0
        self._shown_pts = None
        self._audio_lag_s = 0.0
        self._dry_stall_level, self._dry_window = 0, None
        self._audio_shift_s = 0.0
        self._audio_jump_warned = False
        tracker = self.shot_tracker
        if tracker is not None:
            tracker.restart(shown)
        log.info("av %s: transport seek to %.3fs", media_short_name(self.path), target)
        return True

    @property
    def _decode_size(self) -> tuple[int, int] | None:
        """The decode size for the current frame size; None = source already
        small enough (or no target) → plain full-res convert."""
        return self._decode_plan.size

    def _frame_to_bgr(self, frame: Any) -> np.ndarray:
        """Decoded frame → BGR ndarray, at the planned decode size when one
        applies (yuv→bgr + downscale in one swscale pass — cheap, vs a
        full-res bgr buffer + a separate cv2.resize)."""
        plan = self._decode_plan
        if plan.update(frame) and plan.size is not None and plan.target is not None:
            log.info(
                "av %s: decoding %dx%d→%dx%d (display target %dx%d)",
                media_short_name(self.path),
                frame.width,
                frame.height,
                *plan.size,
                plan.target.width,
                plan.target.height,
            )
        return _frame_to_picture(frame, plan)

    def _rebase_pts(self, frame: Any) -> float:
        """Stamp a frame on the playback clock: its content time (`_content_time`,
        0 at the scene's start_s, the file position after a transport seek —
        see _apply_pending_seek). With a start_s seek the raw PTS are ~start_s;
        the playback clock (audio samples / wall-clock) starts at 0, so without
        the offset current_frame() would find no frame <= 0 for start_s
        seconds. Then the bitmap+DAC tempo compensation: compress the
        video timeline by tempo_scale so it stays in lock-step with the
        1/tempo_scale-compressed audio (both then net to real time under the
        ~tempo_scale drain-clock slowdown), plus the offset a retune leaves
        (`_apply_pending_tempo`)."""
        offset, scale = self._tempo_map
        return offset + self._content_time(self._frame_pts_s(frame)) * scale

    def _frame_pts_s(self, frame: Any) -> float:
        return timestamp_s(frame.pts, self.video_time_base) or 0.0

    def _admit_frame(self, frame: Any) -> bool:
        """Queue a decoded picture, or hold it back while the pass has not
        reached its target (a seek lands on the keyframe before it): only the
        newest picture before the target is kept, and none of the pictures it
        replaces is converted. The held picture is queued ahead of the first
        one after the target, which it stands in for until then, and dropped
        if a picture lands on the target itself (or `_release_held_picture`
        queues it sooner). Returns False only when the source closed mid-wait
        (stop demuxing)."""
        pts_s = timestamp_s(frame.pts, self.video_time_base)
        content = None if pts_s is None else self._content_time(pts_s)
        if (
            content is not None
            and self._requeued_to_s is not None
            and content <= self._requeued_to_s + _ON_TARGET_S
        ):
            return True
        if content is not None and content < self._pts_anchor_target - _ON_TARGET_S:
            if self._released_s is None:
                self._pre_target = frame
                return True
            if content <= self._released_s:
                return True
            self._released_s = content
            return self._enqueue_decoded(frame)
        held, self._pre_target = self._pre_target, None
        lands_on_target = content is not None and content <= self._pts_anchor_target + _ON_TARGET_S
        if held is not None and not lands_on_target and not self._enqueue_decoded(held):
            return False
        return self._enqueue_decoded(frame)

    def _release_held_picture(self, packet: Any) -> bool:
        """Queue the held picture once a packet of any stream has been read
        `PRE_TARGET_RELEASE_S` past the target. Returns False only when the
        source closed mid-wait (stop demuxing)."""
        if self._pre_target is None or self._pts_offset is None:
            return True
        stamp = timestamp_s(packet.pts, packet.time_base)
        if stamp is None:
            return True
        read_s = stamp - self._pts_offset
        if read_s < self._pts_anchor_target + PRE_TARGET_RELEASE_S:
            return True
        held, self._pre_target = self._pre_target, None
        self._released_s = self._content_time(self._frame_pts_s(held))
        return self._enqueue_decoded(held)

    def _enqueue_decoded(self, frame: Any) -> bool:
        plan = self._decode_plan
        stamp, img = self._rebase_pts(frame), self._frame_to_bgr(frame)
        if frame.pts is not None:
            with self._lock:
                self._queued_stamps.append((frame.pts, stamp))
        return self._enqueue_frame(stamp, img, decoded=(frame, plan))

    def retarget(self, decode_target: DecodeTarget | None) -> None:
        """Decode for ``decode_target`` from here on, and again whatever waits
        in the buffer with fewer lines than it now takes. The coarse pictures
        play until the finer ones replace them. A live stream has nothing to
        read again, so its buffer plays out as it is."""
        with self._lock:
            plan = self._decode_plan.retargeted(decode_target)
            self._decode_plan = plan
            lines = plan.picture_lines()
            coarse = {stamp for stamp, img in self._video_buf if img.shape[0] < lines}
            wanted = {pts: stamp for pts, stamp in self._queued_stamps if stamp in coarse}
            replaced, self._refresh = self._refresh, None
        if replaced is not None:
            replaced.cancel()
        if not wanted or self.duration_s is None:
            return

        def waiting(stamp: float) -> bool:
            with self._lock:
                return any(queued == stamp for queued, _ in self._video_buf)

        def replace(stamp: float, img: np.ndarray) -> None:
            with self._lock:
                if self._decode_plan is not plan:
                    return
                for i, (queued, coarse_img) in enumerate(self._video_buf):
                    if queued == stamp:
                        self._video_buf[i] = (stamp, img)
                        if self._shown_frame is coarse_img:
                            self._shown_frame = img
                        return

        self._refresh = _BufferRefresh(self.path, decode_target, wanted, waiting, replace)
        self._refresh.start()

    @property
    def _tempo_scale(self) -> float:
        return self._tempo_map[1]

    def _clock_to_content(self, clock_s: float) -> float:
        """A clock stamp back on the content timeline (rebased, unscaled)."""
        offset, scale = self._tempo_map
        return (clock_s - offset) / (scale or 1.0)

    @property
    def tempo_scale(self) -> float:
        """The tempo compensation in force: 1.0 for none."""
        return self._tempo_scale

    def content_to_clock(self, content_s: float) -> float:
        """Content seconds on this pass's rebased timeline → clock stamp."""
        offset, scale = self._tempo_map
        return offset + content_s * scale

    def clock_to_content(self, clock_s: float) -> float:
        """Inverse of `content_to_clock`."""
        return self._clock_to_content(clock_s)

    def _turn_tempo_map(self, scale: float, pivot: float) -> None:
        """Under `_lock`: compress by ``scale`` from content time ``pivot`` on,
        whose own clock stamp stays put."""
        offset, old = self._tempo_map
        self._tempo_map = (offset + (old - scale) * pivot, scale)

    def _tempo_pivot(self) -> float:
        """Under `_lock`: the content time the audio fed so far reaches."""
        if self._audio_fed_s is not None:
            return self._audio_fed_s
        return self._video_read_s if self._video_read_s is not None else self._pts_anchor_target

    def move_tempo(
        self,
        tempo_scale: float,
        *,
        by_rate: bool = False,
        pitch: float = 1.0,
        follow: bool = False,
        pivot: float | None = None,
    ) -> None:
        """Change the tempo compensation to what a new display mode needs:
        `__init__`'s ``tempo_scale``, ``tempo_by_rate``, ``tempo_pitch`` and
        ``tempo_follow``. Unlike `request_tempo_scale` it starts or ends the
        compensation as well, and `freeze_tempo` does not refuse it, because
        the map has changed by the time it returns: a position converted
        before it is stale, one converted after it is not.

        ``pivot`` is the content time whose clock stamp must not move, for a
        clock held there; None is where the sound fed so far ends, or the
        target of a seek not yet applied. A no-op with no sound, whose clock
        has no drain."""
        if self.a_stream is None:
            return
        if by_rate:
            tempo_scale = _RateScaler.nearest_scale(self.target_sr, tempo_scale)
        stage = _TempoStage(by_rate, _RateScaler.nearest_scale(self.target_sr, pitch), follow)
        with self._lock:
            if pivot is None:
                pivot = self._pending_seek
            if pivot is None:
                pivot = self._tempo_pivot()
            old = self._tempo_scale
            self._turn_tempo_map(tempo_scale, pivot)
            self._pending_tempo = None
            self._tempo_stage_due = stage
        log.info(
            "av %s: tempo compensation moved s=%.4f → %.4f at %.2fs",
            media_short_name(self.path),
            old,
            tempo_scale,
            pivot,
        )

    def _build_due_tempo_stage(self) -> None:
        """Demux-thread-only: compress the sound fed from here on the way
        `move_tempo` last asked for."""
        if self._tempo_stage_due is None:
            return
        with self._lock:
            stage, self._tempo_stage_due = self._tempo_stage_due, None
            scale = self._tempo_scale
        self._flush_atempo()
        self._tempo_by_rate, self._tempo_pitch = stage.by_rate, stage.pitch
        self._atempo_graph = self._atempo_filter = None
        if scale < 1.0 or stage.follow:
            self._atempo_graph, self._atempo_filter = self._new_tempo_stage(scale)

    def request_tempo_scale(self, tempo_scale: float, *, by_rate: bool | None = None) -> None:
        """Retune the tempo compensation to ``tempo_scale``, which the demux
        thread applies at its next packet. A no-op without an atempo graph:
        compensation that was off at the start stays off, since nothing
        compresses the audio there to retune. A no-op too once
        `freeze_tempo` has run. ``by_rate`` changes how it compensates from
        there on (see ``tempo_by_rate`` in `__init__`); None keeps it."""
        if not TEMPO_SCALE_MIN <= tempo_scale <= 1.0:
            raise ValueError(f"tempo_scale must be in {TEMPO_SCALE_MIN}..1.0, got {tempo_scale!r}")
        if by_rate is None:
            by_rate = self._tempo_by_rate
        if by_rate:
            tempo_scale = _RateScaler.nearest_scale(self.target_sr, tempo_scale)
        with self._lock:
            if self._atempo_graph is not None and not self._tempo_frozen:
                self._pending_tempo = tempo_scale
                self._pending_by_rate = by_rate

    def freeze_tempo(self) -> None:
        """Fix the tempo map for the rest of this source's life: drop a
        retune not yet applied and refuse later ones. The transport calls it
        before it converts its first position through the map, since a seek
        target converted with one map and stamped with another puts the
        picture `target × change` seconds off the sound. A retune the demux
        thread is applying finishes under the lock first, so every
        conversion after this returns reads the final map."""
        with self._lock:
            self._tempo_frozen = True
            self._pending_tempo = None

    def _apply_pending_tempo(self) -> None:
        """Demux-thread-only: apply a retune `request_tempo_scale` asked for.

        The pivot is the content time the audio fed so far reaches, the point
        from which the atempo filter compresses at the new ratio, and the
        offset moves so the clock stamp of that point stays put: the picture
        stamped from here on follows the new ratio without a jump. Pictures
        already stamped keep their stamps; one decoded ahead of the audio by
        a fraction of a second is off by that fraction times the change."""
        self._build_due_tempo_stage()
        with self._lock:
            new = self._pending_tempo
            by_rate = self._pending_by_rate
            self._pending_tempo = None
            if new is None or new == self._tempo_scale or self._atempo_filter is None:
                return
            pivot = self._tempo_pivot()
            old = self._tempo_scale
            self._turn_tempo_map(new, pivot)
        if by_rate != self._tempo_by_rate:
            self._flush_atempo()
            self._tempo_by_rate = by_rate
            self._atempo_graph, self._atempo_filter = self._new_tempo_stage(new)
        elif self._tempo_by_rate:
            self._atempo_filter.set_scale(new)
            self._drain_atempo()
        else:
            self._atempo_filter.process_command("tempo", f"{self._tempo_pitch / new:.6f}")
        log.info(
            "av %s: tempo compensation retuned s=%.4f → %.4f at %.2fs",
            media_short_name(self.path),
            old,
            new,
            pivot,
        )

    def _stream_origin(self) -> float | None:
        """The earliest start either stream reports, in stream seconds: file
        position 0. None when neither reports one."""
        starts = [
            start
            for s in (self.v_stream, self.a_stream)
            if s is not None and (start := timestamp_s(s.start_time, s.time_base)) is not None
        ]
        return min(starts) if starts else None

    def _seek_us(self, position_s: float) -> int:
        """A file position as the container's seek target: AV_TIME_BASE
        microseconds on the stream timestamps, which a file whose streams
        start after 0 offsets from the position."""
        return int(((self._origin_s or 0.0) + position_s) * 1_000_000)

    def _content_time(self, pts_s: float) -> float:
        """A stream timestamp (seconds) on the content timeline: rebased,
        unscaled. Where the stream origin is known the offset is fixed by it
        (`_pts_offset`); otherwise the pass's first timestamp from either
        stream sets it, so audio and picture share one origin, and a sound
        that starts after its picture keeps that distance instead of being
        pulled to the front."""
        if self._pts_offset is None:
            self._pts_offset = pts_s - self._pts_anchor_target
        return pts_s - self._pts_offset

    def _enqueue_frame(
        self, pts: float, img: np.ndarray, decoded: tuple[Any, _DecodePlan] | None = None
    ) -> bool:
        """Append (pts, img) to the video buffer, blocking while it is full.
        Returns False only when the source closed mid-wait (stop demuxing).
        ``decoded`` is the frame and plan ``img`` was made from, to make it
        again if `retarget` changes the plan during the wait.

        Dropping the oldest frames instead was rejected: with no audio push to
        throttle it (a scene that plays silent), the demuxer
        would race ahead, fill the buffer, and start dropping the EARLIEST
        frames — leaving current_frame() with no frames at PTS ≤ the audio
        clock for several seconds. User-visible symptom: video freezes early
        in playback for a long time, then "catches up" near the end."""
        self._video_read_s = self._clock_to_content(pts)
        cut = self._observe_shot(pts, img)
        while True:
            if self._closed:
                return False
            if decoded is not None and decoded[1] is not self._decode_plan:
                decoded = (decoded[0], self._decode_plan)
                img = self._frame_to_bgr(decoded[0])
            with self._lock:
                if decoded is not None and decoded[1] is not self._decode_plan:
                    continue
                if self._pending_seek is not None:
                    # A seek landed while blocked on a full buffer, so this
                    # frame predates it. The pass ends at its next packet
                    # and _demux_loop applies the seek between passes.
                    return True
                if len(self._video_buf) < self.max_video_buffer + self._dry_extra_frames():
                    self._video_buf.append((pts, img))
                    if cut is not None:
                        self._mark_shot(*cut)
                    return True
                oldest, newest = self._video_buf[0][0], self._video_buf[-1][0]
                # The stamp the clock must reach for the picture to move:
                # the frame after the one shown, or the oldest itself while
                # the clock is short of it, which on a file whose stamps step
                # back can be the later of the two.
                due_pts = max(oldest, self._video_buf[1][0]) if len(self._video_buf) > 1 else None
                taken, clock_read = self._frames_taken, self._clock_read
            self._watch_dry_pace(time.monotonic(), due_pts, taken, clock_read)
            self._fill_dry_stretch(oldest, newest)
            time.sleep(0.005)

    def _mark_shot(self, pts: float, shot: ShotFit | PaletteShot) -> None:
        """Under `_lock`. A stretch whose start the tracker moved keeps one
        mark, at its new start."""
        for marked in [p for p, s in self._shot_marks.items() if s is shot]:
            del self._shot_marks[marked]
        self._shot_marks[pts] = shot

    def _observe_shot(
        self, pts: float, img: np.ndarray
    ) -> tuple[float, ShotFit] | tuple[float, PaletteShot] | None:
        tracker = self.shot_tracker
        if isinstance(tracker, PaletteShotTracker):
            return tracker.observe(pts, img, self._shown_pts)
        if tracker is not None:
            return tracker.observe(pts, img)
        return None

    def _end_shot_input(self) -> None:
        tracker = self.shot_tracker
        if isinstance(tracker, PaletteShotTracker):
            tracker.input_ended()

    def _watch_dry_pace(
        self,
        now: float,
        due_pts: float | None,
        taken: int,
        clock_read: tuple[float, float] | None,
    ) -> None:
        """Judge the pace of a picture blocked on a full buffer with no audio
        coming, each `DRY_FILL_STALL_S`, by the frames the consumer took
        (`taken`, a running count). Under `DRY_FILL_STALL_PACE` of the
        file's frame rate, `_dry_stall_level` goes to 1, the lead within the
        frames read; taking none at all after that, with the clock not
        moving either, it goes up a step past the newest frame of a full
        buffer (`_dry_extra_frames`, `_fill_dry_stretch`), up to the
        ceiling. Measured
        over frames rather than per frame: a fill that keeps the clock just
        short of what the sink holds back drains a frame now and then, and
        the picture crawls without any one frame waiting long. Past the
        newest only while the picture is held outright, because once the
        clock moves the step is enough, and each more one holds more frames
        and, past the buffer's bound, trims a returning sound further. A clock that moves without reaching a frame is a
        low frame rate or a sparse stretch of a variable one, not a hold,
        and a consumer that stalls mid-window leaves a clock read that moved.

        Only the sink's stall is judged: the consumer read the clock during
        the window (`clock_read`, wall time and position) and it was still
        short of `due_pts`. A consumer that stopped asking (a stalled
        render) or a clock already past the next frame is not the sink
        holding audio back, and a lead taken for it would only trim the next
        sound. Counted in frames rather than read off the stamps, which
        tempo compensation scales and a file can step back. The window spans
        calls, and audio coming again, a seek or a mute closes it. Nothing to
        judge without an audio sink to fill (`_dry_fill_applies`), and a
        level kept into a mute holds the grown buffer for as long as the
        stretch stays dry: on the wall-clock path, which never unmutes."""
        if not self._dry_fill_applies():
            self._dry_stall_level, self._dry_window = 0, None
            return
        clock_at = clock_read[1] if clock_read is not None else None
        if self._dry_window is None:
            self._dry_window = (now, taken, clock_at)
            return
        since, taken_from, clock_from = self._dry_window
        if now - since < DRY_FILL_STALL_S:
            return
        self._dry_window = (now, taken, clock_at)
        if (
            clock_read is None
            or clock_read[0] < since
            or due_pts is None
            or clock_read[1] >= due_pts
        ):
            return
        took = taken - taken_from
        if self._dry_stall_level == 0:
            if took < DRY_FILL_STALL_PACE * (now - since) * self.video_fps:
                self._dry_stall_level = 1
        elif (
            took == 0
            and clock_from is not None
            and clock_read[1] <= clock_from
            and self._past_newest_s() < DRY_FILL_MAX_PAST_NEWEST_S
        ):
            self._dry_stall_level += 1

    def _dry_fill_applies(self) -> bool:
        """Whether a dry stretch is the sink's to fill: an audio stream with
        a sink, and a source not muted. Muted (a pause, or transport's mute
        path) every push is dropped and the clock is a pause's frozen anchor
        or the wall, not the sink holding audio back, so a held picture there
        raised the stall level and grew the buffer for nothing."""
        return self._resampler is not None and self._audio_push is not None and not self._muted

    def _past_newest_s(self) -> float:
        """How far past the newest frame of a full buffer the stall level
        reaches."""
        steps = max(0, self._dry_stall_level - 1)
        return min(steps * DRY_FILL_PAST_NEWEST_STEP_S, DRY_FILL_MAX_PAST_NEWEST_S)

    def _frame_spacing_s(self) -> float:
        """Content seconds between the frames buffered, measured over their
        stamps: a variable-frame-rate file runs at no one rate, and the
        nominal one would size the reach past the newest frame wrong. The
        nominal interval stands in while fewer than two frames, or none that
        advance, are buffered."""
        buf = self._video_buf
        try:
            first, last, n = buf[0][0], buf[-1][0], len(buf)
        except IndexError:
            return 1.0 / self.video_fps
        span = self._clock_to_content(last) - self._clock_to_content(first)
        if n < 2 or span <= 0:
            return 1.0 / self.video_fps
        return span / (n - 1)

    def _extra_reach_s(self, extra: int) -> float:
        """Content seconds the frames past `max_video_buffer` reach beyond the
        newest frame of a full buffer: read off their stamps once they are
        buffered, and ``extra`` frames at the measured spacing before."""
        buf = self._video_buf
        try:
            full_newest, newest = buf[self.max_video_buffer - 1][0], buf[-1][0]
        except IndexError:
            return extra * self._frame_spacing_s()
        if len(buf) <= self.max_video_buffer:
            return extra * self._frame_spacing_s()
        return max(0.0, self._clock_to_content(newest) - self._clock_to_content(full_newest))

    def _dry_extra_frames(self) -> int:
        """Frames the video buffer takes past `max_video_buffer` so the stall
        level's reach past the newest frame is frames read rather than
        silence: silence there covers sound not yet read, and a sound coming
        back was trimmed by as much. The count is the reach over the spacing
        of the stamps buffered (`_frame_spacing_s`), up to as many again,
        which bounds the memory; past that the fill goes past the newest
        frame. Zero while the fill does not apply: a level kept until the
        next full wait resets it would let a muted demuxer refill the grown
        buffer first."""
        if self._dry_stall_level < 2 or not self._dry_fill_applies():
            return 0
        wanted = math.ceil(self._past_newest_s() / self._frame_spacing_s() - 1e-9)
        return min(self.max_video_buffer, max(0, wanted))

    def _fill_dry_stretch(self, oldest_pts: float, newest_pts: float) -> None:
        """The video buffer is full, and the sink's clock is what drains it.
        With no audio coming for the buffered stretch (a sound that ended, or
        starts late, or has a gap longer than the buffer), that clock stops
        and the demuxer waits on it for good. Feed silence up to
        `DRY_FILL_INTERLEAVE_S` short of the newest buffered frame (or as far
        short as this file has written audio behind its picture); once the
        picture has stalled (`_dry_stall_level`, until audio comes again), at
        least `DRY_FILL_MIN_LEAD_S` past the oldest but not past the newest,
        and from the second level `DRY_FILL_PAST_NEWEST_STEP_S` per level
        past the newest frame of a full buffer: up to the newest frame of
        the grown one (`_dry_extra_frames`), and past it only by what the
        extra frames do not cover.
        The clock then runs on through the buffer. Audio that does come
        is aligned as usual: later than the fill, it follows it; inside it,
        the covered part is trimmed. A no-op without an audio sink, while
        the source is muted, or while the audio fed already reaches that far."""
        if not self._dry_fill_applies():
            return
        self._build_due_tempo_stage()
        oldest, newest = self._clock_to_content(oldest_pts), self._clock_to_content(newest_pts)
        margin = max(DRY_FILL_INTERLEAVE_S, self._audio_lag_s + AUDIO_ALIGN_TOLERANCE_S)
        target = newest - margin
        if self._dry_stall_level:
            target = max(target, min(oldest + DRY_FILL_MIN_LEAD_S, newest))
        if self._dry_stall_level > 1:
            covered = self._extra_reach_s(self._dry_extra_frames())
            target = max(target, newest + max(0.0, self._past_newest_s() - covered))
        fed = self._audio_fed_s if self._audio_fed_s is not None else self._pts_anchor_target
        silence, _, self._audio_fed_s = place_audio_frame(target, 0.0, fed, self.target_sr)
        self._feed_silence(silence)

    def _decode_audio_packet(self, packet: Any) -> None:
        """Resample an audio packet and emit it — through the atempo graph
        when tempo compensation is on (time-compress, pitch-preserving; the
        graph buffers, so one input frame yields 0..N output frames)."""
        assert self._resampler is not None  # caller checks (audio-branch gate)
        for frame in packet.decode():
            self._align_audio_frame(frame)
            for resampled in self._resampler.resample(frame):
                self._emit_resampled(resampled)

    def _align_audio_frame(self, frame: Any) -> None:
        """Place a decoded audio frame on the picture's timeline before it is
        fed. The sink's clock counts the samples it plays, and the picture
        follows that clock, so audio fed back to back drifts from the picture
        by every stretch the file leaves silent: a sound that starts late, or
        comes back after a gap, played as soon as it was read, up to a whole
        video buffer early. A frame that starts after the audio fed so far is
        preceded by silence up to its start, and one that starts before it
        (audio a dry-stretch fill already covered, or a muxer's overlap) loses
        that overlap. A frame with no timestamp follows on."""
        self._build_due_tempo_stage()
        self._dry_stall_level, self._dry_window = 0, None
        duration = audio_frame_duration_s(frame, self.target_sr)
        fed = self._audio_fed_s if self._audio_fed_s is not None else self._pts_anchor_target
        pts_s = timestamp_s(frame.pts, frame.time_base)
        if pts_s is None:
            start = fed
        else:
            start = self._audio_frame_start(pts_s, fed)
            if self._video_read_s is not None and start >= self._pts_anchor_target:
                self._audio_lag_s = max(self._audio_lag_s, self._video_read_s - start)
        silence, trim, self._audio_fed_s = place_audio_frame(start, duration, fed, self.target_sr)
        self._audio_trim += trim
        self._feed_silence(silence)

    def _audio_frame_start(self, pts_s: float, fed_s: float) -> float:
        """Where on the content timeline an audio frame stamped ``pts_s``
        (stream seconds) starts, given the audio fed so far ends at
        ``fed_s``. A stamp past `AUDIO_DISCONTINUITY_S` beyond the newest
        picture read (or the pass's anchor, before one is read), or that far
        behind the audio fed, is a jump in the file's timestamps: the frame
        follows on, and the pass's later frames are shifted by the same jump."""
        start = self._content_time(pts_s) - self._audio_shift_s
        horizon = self._video_read_s if self._video_read_s is not None else self._pts_anchor_target
        if not is_audio_discontinuity(start, fed_s, horizon, floor_s=self._pts_anchor_target):
            return start
        jump = start - fed_s
        self._audio_shift_s += jump
        if not self._audio_jump_warned:
            self._audio_jump_warned = True
            log.warning(
                "av %s: audio timestamps jump %+.1fs at %.1fs; following on from the audio "
                "before them (further jumps this pass are not logged)",
                media_short_name(self.path),
                jump,
                fed_s,
            )
        return fed_s

    def _feed_silence(self, samples: int) -> None:
        """Feed ``samples`` (at ``target_sr``) of content-timeline silence the
        way audio goes, through the atempo graph when tempo compensation is
        on, in pieces a sink's backpressure takes one at a time. Stops early
        on a seek or a close, which retire it anyway."""
        remaining = samples
        while remaining > 0 and not self._closed and not self.seek_pending:
            n = min(remaining, SILENCE_PIECE_SAMPLES)
            remaining -= n
            zeros = np.zeros(n, dtype=np.int16)
            if self._atempo_graph is not None:
                frame = av.AudioFrame.from_ndarray(
                    zeros.reshape(1, -1), format="s16", layout="mono"
                )
                frame.sample_rate = self.target_sr
                self._atempo_graph.push(frame)
                self._drain_atempo()
            else:
                self._emit_audio(zeros)

    def _emit_resampled(self, resampled: Any) -> None:
        if self._audio_trim:
            arr = resampled.to_ndarray().reshape(-1)
            cut = min(self._audio_trim, arr.size)
            self._audio_trim -= cut
            arr = arr[cut:]
            if not arr.size:
                return
            if self._atempo_graph is None:
                self._emit_audio(arr)
                return
            resampled = av.AudioFrame.from_ndarray(arr.reshape(1, -1), format="s16", layout="mono")
            resampled.sample_rate = self.target_sr
        if self._atempo_graph is not None:
            self._atempo_graph.push(resampled)
            self._drain_atempo()
        else:
            self._emit_audio(resampled.to_ndarray().reshape(-1))

    def _flush_resampler(self) -> None:
        """At EOF, emit the filter tail the resampler holds back until it is
        flushed (a few milliseconds per track), ahead of `_flush_atempo` so the
        tail is time-compressed with the rest. A transport seek rebuilds the
        resampler, so flushing this one does not strand a later loop pass."""
        if self._resampler is None or self._audio_push is None or self._closed:
            return
        try:
            for resampled in self._resampler.resample(None):
                self._emit_resampled(resampled)
        except (av.error.FFmpegError, ValueError) as e:
            log.debug("demux: resampler flush failed: %s", e)

    def _demux_loop(self):
        """One demux pass per seek target: a pass that reaches EOF parks the
        thread until a seek or close() arrives, and a seek starts the next
        pass from the target. The demuxer reads ahead of playback, so it
        reaches EOF while the scene still has seconds to show — and a seek
        made in that window (a resume, an A/B loop wrap, a jog back) would be
        lost with nothing left to apply it."""
        # "Container hit EOF" is expected and logs debug; a mid-stream decode
        # failure logs a full traceback and ends the thread.
        self._closer.enter()
        try:
            while (end := self._demux_pass()) != "closed":
                if end == "eof":
                    # Ahead of the flushes, which can block on a full audio sink.
                    self._end_shot_input()
                    self._flush_resampler()
                    self._fill_to_last_picture()
                    self._flush_atempo()
                    self._end_audio_input()
                    log.debug("demux %s: EOF", media_log_name(self.path))
                    if not self._await_seek_after_eof():
                        return
                elif end == "lost":
                    self._retry_lost_read()
                self._apply_pending_seek()
        except RemoteSeekStalled as e:
            log.error("demux %s: %s; ending playback", media_log_name(self.path), e)
        except Exception as e:
            if self._closed:
                # A read the close outlived, ended by the read bound or a dropped connection.
                log.debug(
                    "demux %s: read after close ended (%s)",
                    media_log_name(self.path),
                    type(e).__name__,
                )
                return
            log_media_failure(log, "demux %s crashed", self.path, e)
            self._end_shot_input()
            # The crash is this input's end too: a clip that pushed less than
            # the sink's prebuffer before it would otherwise never be played.
            self._end_audio_input()
        finally:
            with self._lock:
                self._eof = True
                self._demux_exited = True
            self._closer.leave()

    def _plan_lost_read_retry(self) -> bool:
        """Set up the next try at lost segments. False after the last one:
        playback goes on with whatever the server still sends, starting with
        the packet in hand, which can be the keyframe the rest needs."""
        assert self._read_watch is not None
        self._lost_read_retry = self._read_watch.next_try()
        if self._lost_read_retry is None:
            self._read_watch = None
            log.error(
                "av %s: the media server stopped serving part of this stream; playing what "
                "it still sends. %s",
                media_short_name(self.path),
                _EXPIRED_SIGNATURE_ADVICE,
            )
            return False
        return True

    def _retry_lost_read(self) -> None:
        """Wait, then put the container back where segments went missing, on
        the same timeline: what was already fed is read again and dropped. A
        seek or a close ends the wait."""
        assert self._lost_read_retry is not None
        wait_s, at_s = self._lost_read_retry
        log.warning(
            "av %s: segments missing at %.1fs; asking for them again in %g s",
            media_short_name(self.path),
            at_s - (self._origin_s or 0.0),
            wait_s,
        )
        with self._lock:
            if self._wake.wait_for(lambda: self._closed or self._pending_seek is not None, wait_s):
                return
        _seek(self.container, self.path, int(at_s * 1_000_000), closer=self._closer)
        self._requeued_to_s = self._video_read_s

    def _fill_to_last_picture(self) -> None:
        """At EOF, feed silence up to the end of the newest picture still
        buffered. The sink's clock is the sound played, so a soundtrack that
        ends before its picture stopped the clock short of the last pictures,
        and the source never finished. Exact, not within
        `AUDIO_ALIGN_TOLERANCE_S`: a frame interval is shorter than it above
        33 fps."""
        if not self._dry_fill_applies() or self._closed:
            return
        self._build_due_tempo_stage()
        with self._lock:
            if not self._video_buf:
                return
            newest = max(pts for pts, _ in self._video_buf)
        end = self._clock_to_content(newest) + 1.0 / self.video_fps
        fed = self._audio_fed_s if self._audio_fed_s is not None else self._pts_anchor_target
        silence = math.ceil((end - fed) * self.target_sr)
        if silence > 0:
            self._audio_fed_s = fed + silence / self.target_sr
            self._feed_silence(silence)

    def _end_audio_input(self) -> None:
        """Tell the sink this pass pushed its last sample (see `start`). Not
        when a seek is already pending: that pass is superseded and the next
        one ends the input at its own EOF, while a call here can land after
        the splice's cut and mark the post-seek input ended. The check and
        the call share `_lock` with `request_seek`, because a seek landing
        between them is that same late call: the cut that reopens the input
        is taken under that lock, so a call that wins the lock lands before
        it, and a post-seek pass's end, after it, is kept."""
        with self._lock:
            self._end_audio_input_locked()

    def _end_audio_input_locked(self) -> None:
        if (
            self._audio_end is None
            or self._audio_push is None
            or self._closed
            or self._pending_seek is not None
        ):
            return
        self._audio_end()

    def _demux_pass(self) -> Literal["eof", "seek", "lost", "closed"]:
        """Demux from the container's current position until EOF, a pending
        seek, segments a split stream lost, or close. A seek ends the pass, and `_demux_loop` applies it
        between passes, with no `demux()` generator live: once a generator
        has read EOF it yields only flush packets, which would drain the
        decoders the seek just reset, and a seek inside one is timed against
        its last read (see `_seek`). The packet in flight when the seek
        arrived was read from the old position and is dropped."""
        if self._closed:
            # close() may have landed during the seek that ended the last pass.
            return "closed"
        packets = self.container.demux()
        if self._audio_url is not None:
            packets = _packets_until_stall(packets)
        try:
            for packet in packets:
                if self._closed:
                    return "closed"
                if self.seek_pending:
                    return "seek"
                if (
                    self._read_watch is not None
                    and self._read_watch.lost_before(packet)
                    and self._plan_lost_read_retry()
                ):
                    return "lost"
                if self._pending_tempo is not None:
                    self._apply_pending_tempo()
                if not self._release_held_picture(packet):
                    return "closed"
                tracker = self.shot_tracker
                if isinstance(tracker, PaletteShotTracker):
                    tracker.hand_over_if_due(self._shown_pts)
                if packet.stream.type == "video":
                    for frame in packet.decode():
                        if not self._admit_frame(frame):
                            return "closed"
                elif (
                    packet.stream.type == "audio"
                    and self._resampler is not None
                    and self._audio_push is not None
                ):
                    self._decode_audio_packet(packet)
        except (EOFError, StopIteration):
            pass
        finally:
            close = getattr(packets, "close", None)
            if close is not None:
                close()
        # A seek requested after the last packet would otherwise park with it.
        if self.seek_pending:
            return "seek"
        if (
            self._read_watch is not None
            and self._read_watch.lost_at_eof()
            and self._plan_lost_read_retry()
        ):
            return "lost"
        # A target past the last picture still shows that picture.
        held, self._pre_target = self._pre_target, None
        if held is not None and not self._enqueue_decoded(held):
            return "closed"
        return "eof"

    def _await_seek_after_eof(self) -> bool:
        """Mark EOF and park until a seek is requested (True; `_demux_loop`
        applies it) or the source closes (False)."""
        with self._lock:
            self._eof = True
            while self._pending_seek is None and not self._closed:
                self._wake.wait()
            return not self._closed

    def current_frame(self, audio_position_s: float) -> np.ndarray | None:
        """Return the latest video frame whose PTS ≤ audio_position_s.

        Returns None if no frame is ready yet (still pre-rolling).
        Frames at or behind the chosen one are dropped from the buffer.
        """
        with self._lock:
            if not self._video_buf:
                return None
            chosen_img: np.ndarray | None = None
            chosen_pts = 0.0
            consumed_through = -1
            for i, (pts, img) in enumerate(self._video_buf):
                if pts <= audio_position_s:
                    chosen_img = img
                    chosen_pts = pts
                    consumed_through = i
                else:
                    break
            self._clock_read = (time.monotonic(), audio_position_s)
            self._shown_pts = audio_position_s
            if chosen_img is None:
                return None
            # Telemetry: VideoScene logs audio_position_s - last_frame_pts as
            # the A/V lag. Up to one frame interval is healthy; a growing lag
            # means the decoder is falling behind the audio-master clock.
            self.last_frame_pts = chosen_pts
            self._shown_frame = chosen_img
            for mark_pts in [p for p in self._shot_marks if p <= chosen_pts]:
                self._shot_due = self._shot_marks.pop(mark_pts)
            # The chosen frame normally stays in the buffer so a clock stall
            # cannot black-frame the display. After demux EOF that would trap
            # the buffer at size 1 forever, so `finished` never fires and the
            # audio worker pads NEUTRAL indefinitely — hence draining it once
            # EOF is observed and the last buffered frame has been consumed.
            if self._eof and consumed_through == len(self._video_buf) - 1:
                self._frames_taken += len(self._video_buf)
                self._video_buf.clear()
            elif consumed_through > 0:
                self._frames_taken += consumed_through
                del self._video_buf[:consumed_through]
            return chosen_img

    def shown_picture(self) -> np.ndarray | None:
        """The frame `current_frame` last returned, or the finer decode of it
        that `retarget` asked for once that is in."""
        with self._lock:
            return self._shown_frame

    def take_shot(self) -> ShotFit | PaletteShot | None:
        """What the shot tracker marked at a shot whose first frame
        `current_frame` has returned or passed since the last call, or None.
        With several, the latest."""
        with self._lock:
            shot, self._shot_due = self._shot_due, None
            return shot

    @property
    def next_frame_pts(self) -> float | None:
        """The oldest buffered frame's PTS, None with nothing decoded yet."""
        with self._lock:
            return self._video_buf[0][0] if self._video_buf else None

    @property
    def video_buffer_depth(self) -> int:
        """Number of decoded frames waiting ahead of the consumer. Read by the
        A/V-lag telemetry: a depth that stays near 0 while the lag grows is the
        decoder-can't-keep-up signature."""
        with self._lock:
            return len(self._video_buf)

    @property
    def demux_ended(self) -> bool:
        """The demuxer has stopped reading, at the end of the file or on a
        crash; frames already decoded may still be waiting to be shown."""
        with self._lock:
            return self._eof

    @property
    def finished(self) -> bool:
        """EOF with nothing left to show — unless a seek is still waiting
        for a live demux thread to restart it."""
        with self._lock:
            seek_outstanding = self._pending_seek is not None and not self._demux_exited
            return self._eof and not self._video_buf and not seek_outstanding

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._wake.notify_all()
        if self._refresh is not None:
            self._refresh.close()
            self._refresh = None
        if self._demux_poll is not None:
            self._demux_poll.stop()
            self._demux_poll = None
        self._closer.release()
