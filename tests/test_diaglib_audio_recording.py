"""The diag tools' audio recorder keeps a WAV on the wall clock: dropped
capture buffers become silence, and the report says how much."""

from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from _child_process import run_bounded

from tests.test_diag_tools_find_devices_first import _load_tool

d = _load_tool("_diaglib")

BUFFER = 512
SECONDS = 6
#: 1 kHz for the first 100 ms of every second, silence between.
CLICK_TRACK = rf"aevalsrc=0.5*sin(2*PI*1000*t)*lt(mod(t\,1)\,0.1):s=48000:n={BUFFER}:d={SECONDS}"


def _without_buffers(*dropped: range) -> str:
    """The click track with those capture buffers missing and the timestamps
    of the rest unchanged, as a device that drops them delivers it."""
    lost = "+".join(rf"between(n\,{r.start}\,{r.stop - 1})" for r in dropped)
    return f"{CLICK_TRACK},aselect=not({lost})"


def _samples(wav: Path) -> np.ndarray:
    with wave.open(str(wav)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


@unittest.skipUnless(shutil.which("ffmpeg"), "needs the ffmpeg command")
class GapFillTest(unittest.TestCase):
    """The recorder's own command, reading a synthetic input."""

    def record(self, source: str) -> tuple[np.ndarray, float]:
        wav = Path(tempfile.mkdtemp()) / "out.wav"
        argv = d.gap_filling_recorder_argv(["-f", "lavfi", "-i", source], SECONDS, wav)
        proc = run_bounded(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return _samples(wav), d.filled_silence_s(proc.stderr)

    def test_an_input_with_no_gap_is_recorded_unchanged_and_reports_no_fill(self) -> None:
        audio, filled = self.record(CLICK_TRACK)
        self.assertEqual(len(audio), SECONDS * d.WAV_RATE)
        self.assertEqual(filled, 0.0)

    def test_dropped_buffers_become_silence_in_their_own_place(self) -> None:
        whole, _ = self.record(CLICK_TRACK)
        # A lone buffer, two equal gaps in a row, and one of over a second.
        dropped = (range(96, 97), range(190, 193), range(200, 203), range(300, 400))
        audio, filled = self.record(_without_buffers(*dropped))
        self.assertAlmostEqual(filled, sum(map(len, dropped)) * BUFFER / d.WAV_RATE)
        for gap in dropped:
            whole[gap.start * BUFFER : gap.stop * BUFFER] = 0
        np.testing.assert_array_equal(audio, whole)

    def test_the_fill_is_counted_in_wav_time_when_the_input_has_another_rate(self) -> None:
        source = f"sine=r=44100:samples_per_frame={BUFFER}:d={SECONDS}"
        _, filled = self.record(rf"{source},aselect=not(between(n\,100\,149))")
        self.assertAlmostEqual(filled, 50 * BUFFER / 44100, places=4)


class ReportTest(unittest.TestCase):
    def test_a_short_wav_is_warned_about(self) -> None:
        report = d.describe_recording("a.wav", 46.6, 53.0, 0.0)
        self.assertIn("WARNING: the WAV is 6.40 s short", report)

    def test_a_full_wav_reports_its_fill_without_a_warning(self) -> None:
        report = d.describe_recording("a.wav", 50.0, 50.0, 5.0)
        self.assertIn("dropped 5.00 s (10.0% of the WAV)", report)
        self.assertNotIn("WARNING", report)


class _FakeRecorder:
    """An ffmpeg that has written its log and exits ``returncode``, or never
    exits when that is None."""

    def __init__(self, returncode: int | None) -> None:
        self.returncode = returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.0)
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


class FinishTest(unittest.TestCase):
    argv: list[str]

    def finish(self, returncode: int | None, *, log: str, wav_s: float = 0.0) -> tuple[bool, str]:
        wav = Path(tempfile.mkdtemp()) / "out.wav"

        def popen(argv: list[str], **kwargs) -> _FakeRecorder:
            self.argv = argv
            kwargs["stderr"].write(log.encode())
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(d.WAV_RATE)
                w.writeframes(bytes(2 * int(wav_s * d.WAV_RATE)))
            return _FakeRecorder(returncode)

        printed = io.StringIO()
        with (
            patch.object(subprocess, "Popen", popen),
            contextlib.redirect_stdout(printed),
        ):
            usable = d.AudioRecording(":7", 4.0, wav).finish()
        return usable, printed.getvalue()

    def test_it_records_the_named_device_and_reports_the_logged_fill(self) -> None:
        added = "[SWR @ 0x1] [verbose] adding 24000 audio samples of silence\n"
        usable, printed = self.finish(0, log=added * 2, wav_s=4.0)
        self.assertTrue(usable)
        self.assertIn("dropped 1.00 s (25.0% of the WAV)", printed)
        source = self.argv.index("-i")
        self.assertEqual(self.argv[source - 2 : source + 2], ["-f", "avfoundation", "-i", ":7"])

    def test_a_failed_recording_shows_ffmpegs_errors_and_is_not_usable(self) -> None:
        usable, printed = self.finish(1, log="[verbose] chatter\n[error] no such device\n")
        self.assertFalse(usable)
        self.assertIn("no such device", printed)
        self.assertNotIn("chatter", printed)

    def test_a_recorder_that_never_ends_is_killed_and_not_usable(self) -> None:
        usable, printed = self.finish(None, log="")
        self.assertFalse(usable)
        self.assertIn("FAILED", printed)


if __name__ == "__main__":
    unittest.main()
