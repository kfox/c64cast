"""Tests for the measured-frame-rate chart and table in the reference guide
(scripts/frame_rates.py, from docs/reference/data/frame-rates.toml)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    path = _REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rates = _load_script("frame_rates")

_SVG = "{http://www.w3.org/2000/svg}"

#: The line the table is found under; any image will do.
_FIGURE = f"![{rates.FIGURE_LINE[2:]} Chart.](img/chart.svg)"

_GOOD = """
[[run]]
platform = "TeensyROM+"
machine = "C64"
link = "USB"
standard = "NTSC"
mode = "mhires"
audio = "dac"
format = "10 kHz"
fps = 20
recorded = "2026-10-24"
note = "a note"
"""


def _load_text(text: str) -> list:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "frame-rates.toml"
        path.write_text(text, encoding="utf-8")
        return rates.load(path)


class DriftTest(unittest.TestCase):
    def test_the_committed_chart_and_table_match_the_data(self) -> None:
        chapter = rates.CHAPTER.read_text(encoding="utf-8")
        for path, text in rates.outputs(rates.load(), chapter).items():
            with self.subTest(path=path.name):
                self.assertEqual(text, path.read_text(encoding="utf-8"), "run `make frame-rates`")


class LoadTest(unittest.TestCase):
    def test_a_well_formed_run_loads(self) -> None:
        (run,) = _load_text(_GOOD)
        self.assertEqual((20.0, 20.0), run.fps)
        self.assertEqual("DAC 10 kHz", run.audio_label)

    def test_a_range_keeps_both_ends(self) -> None:
        (run,) = _load_text(_GOOD.replace("fps = 20", "fps = [14, 20]"))
        self.assertEqual("14–20", run.fps_label)

    def test_a_variant_sets_two_runs_in_one_mode_apart(self) -> None:
        variant = _GOOD.replace('audio = "dac"', 'variant = "co-processor"\naudio = "dac"')
        plain, other = _load_text(_GOOD + variant)
        self.assertEqual("mhires · DAC 10 kHz · NTSC", plain.label)
        self.assertEqual("mhires, co-processor · DAC 10 kHz · NTSC", other.label)
        self.assertIn("| `mhires` NTSC, co-processor | DAC", rates.table_markdown([other]))

    def test_a_run_without_a_rate_does_not_work(self) -> None:
        (run,) = _load_text(_GOOD.replace("fps = 20\n", ""))
        self.assertFalse(run.works)
        self.assertEqual("does not work", run.fps_label)

    def test_a_wrong_entry_is_refused_by_name(self) -> None:
        cases = {
            "an unknown platform": ('platform = "TeensyROM+"', 'platform = "C64 Direct"'),
            "an unknown mode": ('mode = "mhires"', 'mode = "fli"'),
            "a missing note": ('note = "a note"\n', ""),
            "an unknown key": ('note = "a note"', 'note = "a note"\nclip = "x"'),
            "a date that is not one": ('recorded = "2026-10-24"', 'recorded = "October"'),
            "a backwards range": ("fps = 20", "fps = [20, 14]"),
            "a rate past the axis": ("fps = 20", "fps = 61"),
            "a rate of zero": ("fps = 20", "fps = 0"),
            "a boolean rate": ("fps = 20", "fps = true"),
            "a format on a silent run": ('audio = "dac"', 'audio = "none"'),
            "a source that is not a file": (
                'note = "a note"',
                'note = "a note"\nsource = "docs/no-such-file.md"',
            ),
        }
        for what, (old, new) in cases.items():
            with self.subTest(what), self.assertRaisesRegex(ValueError, "^run 1: "):
                _load_text(_GOOD.replace(old, new))

    def test_a_file_of_anything_but_runs_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "only \\[\\[run\\]\\]"):
            _load_text('title = "x"\n' + _GOOD)


class TableTest(unittest.TestCase):
    def test_the_table_replaces_only_the_one_under_the_chart(self) -> None:
        chapter = f"Intro\n\n| a |\n|---|\n| 1 |\n\n{_FIGURE}\n\n| old |\n|---|\n| 2 |\n\nAfter.\n"
        out = rates.replace_table(chapter, "| new |\n|---|\n")
        self.assertEqual(
            f"Intro\n\n| a |\n|---|\n| 1 |\n\n{_FIGURE}\n\n| new |\n|---|\n\nAfter.\n",
            out,
        )

    def test_a_chart_with_no_table_under_it_is_an_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "no table follows"):
            rates.replace_table(f"{_FIGURE}\n\nProse.\n", "")


class ChartTest(unittest.TestCase):
    """What chart.js reads off the SVG, and what the PDF needs from it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.runs = rates.load()
        cls.root = ET.fromstring(rates.chart_svg(cls.runs))
        cls.marks = cls.root.findall(f"{_SVG}g[@class='run']")

    def test_every_run_is_one_mark_with_its_facets(self) -> None:
        self.assertEqual(len(self.runs), len(self.marks))
        for run, mark in zip(self.runs, self.marks, strict=True):
            with self.subTest(run=run.label):
                self.assertEqual(run.platform, mark.get("data-platform"))
                self.assertEqual(run.audio, mark.get("data-audio"))
                self.assertEqual(rates.AUDIO[run.audio], mark.get("data-audio-label"))
                self.assertIn(run.note, mark.get("data-tip", ""))

    def test_a_bar_is_as_long_as_its_rate(self) -> None:
        (run,) = _load_text(_GOOD)
        mark = ET.fromstring(rates.chart_svg([run])).find(f"{_SVG}g[@class='run']")
        assert mark is not None
        bar = mark.find(f"{_SVG}rect[@class='c-dac']")
        assert bar is not None
        self.assertAlmostEqual(
            20 / rates.AXIS_MAX * rates.PLOT_W, float(bar.get("width", "")), places=1
        )

    def test_a_narrow_range_draws_no_negative_bar(self) -> None:
        (run,) = _load_text(_GOOD.replace("fps = 20\n", "fps = [19.7, 20]\n"))
        mark = ET.fromstring(rates.chart_svg([run])).find(f"{_SVG}g[@class='run']")
        assert mark is not None
        bars = mark.findall(f"{_SVG}rect[@class='c-dac']")
        self.assertTrue(bars)
        for bar in bars:
            self.assertGreater(float(bar.get("width", "")), 0)

    def test_a_run_that_does_not_work_draws_no_bar(self) -> None:
        (run,) = _load_text(_GOOD.replace("fps = 20\n", ""))
        mark = ET.fromstring(rates.chart_svg([run])).find(f"{_SVG}g[@class='run']")
        assert mark is not None
        self.assertIsNone(mark.find(f"{_SVG}rect[@class='c-dac']"))

    def test_every_painted_element_has_a_literal_color_for_the_pdf(self) -> None:
        """The site recolors by class; the PDF has only the attribute."""
        for element in self.root.iter():
            cls = element.get("class", "")
            if cls.startswith("c-"):
                with self.subTest(element=cls):
                    self.assertTrue(element.get("fill") or element.get("stroke"))


if __name__ == "__main__":
    unittest.main()
