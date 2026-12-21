"""The diag tools that measure pitch from a captured WAV read its sample rate
through PyAV without tripping a deprecated stream proxy."""

from __future__ import annotations

import os
import tempfile
import unittest
import warnings
import wave
from pathlib import Path

import numpy as np

from c64cast.video.video import ensure_pyav
from tests.test_diag_tools_find_devices_first import _load_tool

RATE = 8000
SECONDS = 12  # sampler_clock_calib wants several 2 s windows past its 2 s trims


def _write_tone(path: str) -> None:
    t = np.arange(RATE * SECONDS) / RATE
    samples = (np.sin(2 * np.pi * 440 * t) * 20000).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())


@unittest.skipUnless(ensure_pyav(), "PyAV (video extra) not installed")
class DecodeWavTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "tone.wav")
        _write_tone(self.path)

    def test_decode_mono_reads_the_rate_from_the_codec_context(self):
        for name in ("nmi_pitch_ab", "capture_fidelity_probe"):
            with self.subTest(name), warnings.catch_warnings():
                warnings.simplefilter("error", DeprecationWarning)
                _, sr = _load_tool(name)._decode_mono(self.path)
                self.assertEqual(sr, RATE)

    def test_measure_pitch_reads_the_rate_from_the_codec_context(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            result = _load_tool("sampler_clock_calib").measure_pitch(Path(self.path), 440.0)
        assert result is not None
        self.assertAlmostEqual(result[0], 440.0, delta=5.0)


if __name__ == "__main__":
    unittest.main()
