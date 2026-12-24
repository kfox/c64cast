"""scripts/diags/render_offline.py drives the app's own render path with a
stand-in scene, so it breaks when that path reads something new from a scene."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import cv2
import numpy as np

from scripts.diags import render_offline


class RenderOfflineTest(unittest.TestCase):
    def _render(self, *args: str) -> np.ndarray:
        out = os.path.join(tempfile.mkdtemp(), "frame.png")
        argv = ["render_offline", "--display", "mhires", "--frames", "3", "--out", out, *args]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as printed:
            render_offline.main()
        self.assertIn(f"wrote {out}", printed.getvalue())
        img = cv2.imread(out)
        assert img is not None
        return img

    def test_renders_a_source(self):
        self.assertGreater(len(np.unique(self._render("--source", "plasma"))), 1)

    def test_the_effect_changes_the_picture(self):
        plain = self._render("--source", "plasma")
        inverted = self._render("--source", "plasma", "--effect", "invert")
        self.assertFalse(np.array_equal(plain, inverted))

    def test_paints_the_menu(self):
        plain = self._render("--source", "plasma")
        with_menu = self._render("--source", "plasma", "--menu")
        self.assertFalse(np.array_equal(plain, with_menu))


if __name__ == "__main__":
    unittest.main()
