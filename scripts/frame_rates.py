#!/usr/bin/env python3
"""Render docs/reference/data/frame-rates.toml into the reference guide.

    python scripts/frame_rates.py           # rewrite the chart and the table
    python scripts/frame_rates.py --check   # exit 1 if either has drifted

Two outputs, both committed: the chart, `img/fig-5-2-frame-rates.svg`, and the
table under it in 06-under-the-hood.md. The PDF sets the chart as a static
figure; the site inlines the same SVG, so `docs/shared/chart.js` can give each
bar a tooltip and the chart its filters from the `data-*` attributes drawn here.

`make frame-rates` runs it in the project environment, so it can check a mode
against the config's own list. build_site.py and build_book.py never import
it: the SVG and the table are committed for them.
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from c64cast.app.config import _DISPLAY_CHOICES  # noqa: E402

DATA = REPO_ROOT / "docs" / "reference" / "data" / "frame-rates.toml"
CHART = REPO_ROOT / "docs" / "reference" / "img" / "fig-5-2-frame-rates.svg"
CHAPTER = REPO_ROOT / "docs" / "reference" / "06-under-the-hood.md"
FIGURE_LINE = "![Figure 5-2."

PLATFORMS = ("Ultimate 64", "Ultimate II+", "TeensyROM+")
MACHINES = ("Ultimate 64", "C64", "C64 (Kawari)", "C128")
LINKS = ("Ethernet", "USB")
STANDARDS = ("NTSC", "PAL")
# A run measures one mode: "random" picks one and "blank" draws no picture.
MODES = tuple(m for m in _DISPLAY_CHOICES if m not in ("random", "blank"))
AUDIO = {"none": "No audio", "dac": "4-bit DAC", "sampler": "Ultimate Audio sampler"}
_REQUIRED = ("platform", "machine", "link", "standard", "mode", "audio", "recorded", "note")
_OPTIONAL = ("variant", "format", "fps", "firmware", "source")

# The dataviz reference palette's first three categorical slots, which pass
# its color-vision checks together on the site's light and dark surfaces.
# docs/shared/site.css repeats them and carries the dark-mode steps.
SERIES = {"none": "#257de0", "dac": "#f47230", "sampler": "#00b894"}
INK = "#111111"
MUTED = "#56606a"
RULE = "#e2e8ef"


@dataclass(frozen=True)
class Run:
    platform: str
    machine: str
    link: str
    standard: str
    mode: str
    audio: str
    recorded: str
    note: str
    variant: str | None = None
    format: str | None = None
    fps: tuple[float, float] | None = None
    firmware: str | None = None
    source: str | None = None

    @property
    def works(self) -> bool:
        return self.fps is not None

    @property
    def audio_label(self) -> str:
        if self.audio == "none":
            return "no audio"
        kind = "DAC" if self.audio == "dac" else "sampler"
        return f"{kind} {self.format}" if self.format else kind

    @property
    def fps_label(self) -> str:
        if self.fps is None:
            return "does not work"
        low, high = (_number(v) for v in self.fps)
        return low if low == high else f"{low}–{high}"

    @property
    def variant_suffix(self) -> str:
        return f", {self.variant}" if self.variant else ""

    @property
    def label(self) -> str:
        return f"{self.mode}{self.variant_suffix} · {self.audio_label} · {self.standard}"


def _number(value: float) -> str:
    return f"{value:g}"


def load(path: Path = DATA) -> list[Run]:
    """Every run in the file, or ValueError naming the first one that is wrong."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    if set(raw) != {"run"} or not raw["run"]:
        raise ValueError(f"{path.name}: expected only [[run]] tables")
    return [_run(i, entry) for i, entry in enumerate(raw["run"], start=1)]


def _run(index: int, entry: dict[str, object]) -> Run:
    def bad(message: str) -> ValueError:
        return ValueError(f"run {index}: {message}")

    unknown = set(entry) - set(_REQUIRED) - set(_OPTIONAL)
    if unknown:
        raise bad(f"unknown keys {sorted(unknown)}")
    missing = [key for key in _REQUIRED if key not in entry]
    if missing:
        raise bad(f"missing {missing}")
    for key, value in entry.items():
        if key != "fps" and not isinstance(value, str):
            raise bad(f"{key} must be a string")
    fields = {key: str(value) for key, value in entry.items() if key != "fps"}
    for key, allowed in (
        ("platform", PLATFORMS),
        ("machine", MACHINES),
        ("link", LINKS),
        ("standard", STANDARDS),
        ("mode", MODES),
        ("audio", tuple(AUDIO)),
    ):
        if fields[key] not in allowed:
            raise bad(f"{key} {fields[key]!r} is not one of {list(allowed)}")
    try:
        datetime.date.fromisoformat(fields["recorded"])
    except ValueError:
        raise bad(f"recorded {fields['recorded']!r} is not YYYY-MM-DD") from None
    if fields["audio"] == "none" and "format" in fields:
        raise bad("a run with no audio has no format")
    source = fields.get("source")
    if source is not None and not (REPO_ROOT / source.partition("#")[0]).is_file():
        raise bad(f"source {source!r} is not a file in the repository")
    return Run(**fields, fps=_fps(entry.get("fps"), bad))  # type: ignore[arg-type]


def _fps(value: object, bad: Callable[[str], ValueError]) -> tuple[float, float] | None:
    if value is None:
        return None
    pair = value if isinstance(value, list) else [value, value]
    numbers = [float(v) for v in pair if isinstance(v, int | float) and not isinstance(v, bool)]
    if len(pair) != 2 or len(numbers) != 2 or not 0 < numbers[0] <= numbers[1] <= AXIS_MAX:
        raise bad(f"fps {value!r} must be a number or [low, high] within 0-{AXIS_MAX}")
    return numbers[0], numbers[1]


# -- the table -----------------------------------------------------------------


def table_markdown(runs: list[Run]) -> str:
    header = [
        "| Platform | Mode | Audio | fps | Recorded |",
        "|---|---|---|---|---|",
    ]
    rows = [
        f"| {r.platform} | `{r.mode}` {r.standard}{r.variant_suffix} | {r.audio_label} | "
        f"{r.fps_label} | {r.recorded} |"
        for r in runs
    ]
    return "\n".join(header + rows) + "\n"


def replace_table(chapter: str, table: str) -> str:
    """The chapter with the table under the chart swapped for `table`."""
    start = chapter.index(FIGURE_LINE)
    m = re.compile(r"\n\n(\|.*\n)+").match(chapter, chapter.index("\n", start))
    if m is None:
        raise ValueError(f"{CHAPTER.name}: no table follows {FIGURE_LINE!r}")
    return chapter[: m.start()] + "\n\n" + table + chapter[m.end() :]


# -- the chart -----------------------------------------------------------------

WIDTH = 760
LABEL_W = 400
PLOT_X = LABEL_W + 10
PLOT_W = WIDTH - PLOT_X - 70
AXIS_MAX = 60
ROW_H = 28
BAR_H = 12
RANGE_GAP = 2
GROUP_GAP = 34
TOP = 56
FONT = "Jost, sans-serif"


def _x(fps: float) -> float:
    return PLOT_X + fps / AXIS_MAX * PLOT_W


def chart_svg(runs: list[Run]) -> str:
    groups: dict[str, list[Run]] = {}
    for run in runs:
        groups.setdefault(run.platform, []).append(run)
    height = TOP + len(groups) * GROUP_GAP + len(runs) * ROW_H + 48
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" '
        f'width="{WIDTH}" height="{height}" font-family="{FONT}" font-size="16" '
        f'data-chart="frame-rates" role="img" '
        f'aria-label="Measured video frame rates by platform, display mode and audio">',
        f'<rect class="c-paper" width="{WIDTH}" height="{height}" fill="#ffffff"/>',
    ]
    out += _legend()
    plot_top = TOP
    plot_bottom = height - 48
    for tick in range(0, AXIS_MAX + 1, 10):
        x = _x(tick)
        out.append(
            f'<line class="c-rule" x1="{x:.1f}" y1="{plot_top}" x2="{x:.1f}" '
            f'y2="{plot_bottom}" stroke="{RULE}" stroke-width="1"/>'
        )
        out.append(
            f'<text class="c-muted" x="{x:.1f}" y="{plot_bottom + 16}" '
            f'text-anchor="middle" fill="{MUTED}">{tick}</text>'
        )
    out.append(
        f'<text class="c-muted" x="{_x(AXIS_MAX / 2):.1f}" y="{plot_bottom + 42}" '
        f'text-anchor="middle" fill="{MUTED}">frames a second</text>'
    )
    y = TOP
    for platform, members in groups.items():
        y += GROUP_GAP
        out.append(
            f'<text class="c-ink" x="0" y="{y - 10}" font-weight="600" '
            f'fill="{INK}">{escape(platform)}</text>'
        )
        for run in members:
            out += _row(run, y)
            y += ROW_H
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _legend() -> list[str]:
    out = []
    x = 0.0
    for audio, label in AUDIO.items():
        out.append(
            f'<rect class="c-{audio}" x="{x:.0f}" y="12" width="12" height="12" '
            f'rx="2" fill="{SERIES[audio]}"/>'
        )
        out.append(f'<text class="c-ink" x="{x + 18:.0f}" y="22" fill="{INK}">{label}</text>')
        x += 18 + len(label) * 8.6 + 28
    return out


def _row(run: Run, y: float) -> list[str]:
    tip = "; ".join(
        part
        for part in (
            f"{run.platform} in a {run.machine} over {run.link}"
            if run.machine != run.platform
            else f"{run.platform} over {run.link}",
            f"{run.mode}{run.variant_suffix}, {run.audio_label}, {run.standard}",
            f"{run.fps_label} fps" if run.works else run.fps_label,
            run.note,
            f"firmware {run.firmware}" if run.firmware else "",
            f"recorded {run.recorded}",
        )
        if part
    )
    out = [
        f'<g class="run" data-platform="{escape(run.platform)}" data-audio="{run.audio}" '
        f'data-audio-label="{AUDIO[run.audio]}" '
        f'data-tip="{escape(tip)}">',
        f"<title>{escape(tip)}</title>",
        f'<rect class="hit" x="0" y="{y - ROW_H / 2:.1f}" width="{WIDTH}" height="{ROW_H}" '
        f'fill="transparent"/>',
        f'<text class="c-ink" x="{LABEL_W}" y="{y + 4:.1f}" text-anchor="end" '
        f'fill="{INK}">{escape(run.label)}</text>',
    ]
    color = SERIES[run.audio]
    top = y - BAR_H / 2
    if run.fps is None:
        out.append(
            f'<text class="c-muted" x="{PLOT_X}" y="{y + 4:.1f}" font-style="italic" '
            f'fill="{MUTED}">{run.fps_label}</text>'
        )
    else:
        low, high = run.fps
        out.append(
            f'<rect class="c-{run.audio}" x="{PLOT_X}" y="{top:.1f}" '
            f'width="{_x(low) - PLOT_X:.1f}" height="{BAR_H}" rx="2" fill="{color}"/>'
        )
        if _x(high) - _x(low) > RANGE_GAP:
            out.append(
                f'<rect class="c-{run.audio}" x="{_x(low) + RANGE_GAP:.1f}" y="{top:.1f}" '
                f'width="{_x(high) - _x(low) - RANGE_GAP:.1f}" height="{BAR_H}" rx="2" '
                f'fill="{color}" fill-opacity="0.4"/>'
            )
        out.append(
            f'<text class="c-ink" x="{_x(high) + 6:.1f}" y="{y + 4:.1f}" '
            f'fill="{INK}">{run.fps_label}</text>'
        )
    out.append("</g>")
    return out


# -- entry point ---------------------------------------------------------------


def outputs(runs: list[Run], chapter: str) -> dict[Path, str]:
    return {CHART: chart_svg(runs), CHAPTER: replace_table(chapter, table_markdown(runs))}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Render the measured frame rates into the reference guide."
    )
    ap.add_argument("--check", action="store_true", help="fail if an output has drifted")
    args = ap.parse_args(argv)
    try:
        runs = load()
    except ValueError as e:
        print(f"{DATA.relative_to(REPO_ROOT)}: {e}", file=sys.stderr)
        return 1
    stale = []
    for path, text in outputs(runs, CHAPTER.read_text(encoding="utf-8")).items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        stale.append(path.relative_to(REPO_ROOT))
        if not args.check:
            path.write_text(text, encoding="utf-8")
    if args.check and stale:
        print("out of date, run `make frame-rates`: " + ", ".join(map(str, stale)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
