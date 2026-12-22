"""Repo-wide guards on what the documentation points at.

A dead link is invisible in review and invisible in CI unless something looks
for it, and the one that keeps coming back is a link to a document that was
folded into a book: the prose it replaced reads fine, so nobody notices the
destination is gone.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _child_process import run_bounded
from _fakes import no_inherited_git_env

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Directories with nothing to check and a great deal to read: build output,
# virtual environments, and the media tree, where a stray .md in a downloaded
# SID collection is not ours to police.
_SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "_site",  # `make site` output: generated HTML, not prose anyone edits
    "assets",
    "build",
    "dist",
    "htmlcov",
    "node_modules",
    "site-packages",
}

_TEXT_SUFFIXES = {".cfg", ".md", ".py", ".sh", ".toml", ".txt", ".yaml", ".yml"}


def _nested_checkout(path: Path) -> bool:
    """Whether `path` is a checkout of its own — worktree, clone or submodule —
    whose prose belongs to whatever it has checked out rather than to this tree.
    """
    return (path / ".git").exists()


def _git_ignored(root: Path) -> set[Path]:
    """What git has been told is not this checkout's, directly under `root` or
    anywhere below it.

    One listing rather than a check per directory. `--directory` collapses an
    ignored tree into its top entry, so a walk pruning on this set stops at
    `scripts/diags/out` instead of reading its way through it, and an ignored
    *file* is dropped by the same set.

    A `root` that is no checkout has nothing ignored, and git saying so is not
    a failure here — the walk below is exercised over a temp tree.
    """
    listing = run_bounded(
        [
            "git",
            "-C",
            str(root),
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "-z",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode != 0:
        return set()
    return {root / name.rstrip("/") for name in listing.stdout.split("\0") if name}


def _text_files() -> list[Path]:
    """Every file in this tree whose prose these guards police.

    "In this tree" rather than "tracked by git", which is what
    `_linkable_files` asks: a document written and not yet added is still this
    checkout's, and a retired path quoted in it is still a mistake to catch.
    The exception is what git *ignores* — a diagnostic dump, a cache, a
    downloaded media tree, another tool's output — because that is not ours to
    police and a guard failing for a file the repo does not carry names
    nothing the reader can fix.
    """
    ignored = _git_ignored(_REPO_ROOT)
    found = []
    stack = [_REPO_ROOT]
    while stack:
        for entry in stack.pop().iterdir():
            if entry in ignored:
                continue
            if entry.is_dir():
                if entry.name not in _SKIP_DIRS and not _nested_checkout(entry):
                    stack.append(entry)
            elif entry.suffix in _TEXT_SUFFIXES or entry.name == "Makefile":
                found.append(entry)
    return found


# A target is only checked when it looks like a path into the repo: it carries a
# separator, or an extension we ship. Without this, `[Ctx](ctx)` and
# `REGISTRY[name](seed=seed)` read as links.
_PATH_SUFFIXES = {
    ".cfg",
    ".css",
    ".html",
    ".js",
    ".json",
    ".md",
    ".png",
    ".prg",
    ".py",
    ".sh",
    ".svg",
    ".toml",
    ".typ",
    ".txt",
    ".yml",
}

# Link text may wrap across lines; the prose here is hard-wrapped at 80 columns,
# so a per-line pattern would skip the links it splits.
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")

# Prose that quotes the *shape* of a link rather than making one: the guide's
# authoring instructions, the renderers' docstrings describing what they accept,
# and the book builder's own fixtures.
_LINK_SHAPE_EXEMPT = {
    "CHANGELOG.md",  # a record; it quotes links as they were when removed
    "docs/guide/README.md",
    "scripts/bookdoc.py",
    "scripts/build_book.py",
    "scripts/build_site.py",
    "scripts/make_guide_figures.py",
    "scripts/make_reference_diagrams.py",
    "tests/test_book_build.py",
}


def _is_changelog_record(path: Path) -> bool:
    """The changelog and its fragments, which quote links and paths as they were."""
    return path == _REPO_ROOT / "CHANGELOG.md" or path.parent == _REPO_ROOT / "changelog.d"


def _linked_paths(text: str) -> list[tuple[int, str]]:
    found = []
    for match in _MARKDOWN_LINK.finditer(text):
        target = match.group(1)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        if any(ch in target for ch in "${}"):  # a shell or f-string template
            continue
        path = target.split("#", 1)[0]
        if not path:
            continue
        if "/" not in path and Path(path).suffix not in _PATH_SUFFIXES:
            continue
        found.append((text.count("\n", 0, match.start()) + 1, path))
    return found


def _linkable_files() -> list[Path]:
    """Every tracked Markdown file and every tracked Python file.

    `git ls-files` rather than a walk: it reaches `assets/`, which `_SKIP_DIRS`
    excludes, while still ignoring build output and anything untracked.
    """
    listing = run_bounded(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    files = []
    for name in listing.split("\0"):
        if not name:
            continue
        path = _REPO_ROOT / name
        if name.startswith("c64cast/web/dist/"):
            continue
        if path.suffix in {".md", ".py"}:
            files.append(path)
    return files


class RelativeLinkTest(unittest.TestCase):
    """Every relative link in prose and in Python source resolves to a file.

    Not redundant with its neighbors: `test_architecture_index` resolves the
    module table's rows but not the links inside the sections those rows point
    at, and the site build skips `docs/architecture/` entirely.
    """

    def test_every_relative_link_resolves(self) -> None:
        offenders = []
        for path in _linkable_files():
            rel = path.relative_to(_REPO_ROOT).as_posix()
            if rel in _LINK_SHAPE_EXEMPT or _is_changelog_record(path):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for lineno, target in _linked_paths(text):
                if not (path.parent / target).resolve().exists():
                    offenders.append(f"{rel}:{lineno} -> {target}")
        self.assertEqual(offenders, [], "these links resolve to nothing")


def _load_bookdoc():
    path = _REPO_ROOT / "scripts" / "bookdoc.py"
    spec = importlib.util.spec_from_file_location("bookdoc", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bookdoc"] = module
    spec.loader.exec_module(module)
    return module


_bookdoc = _load_bookdoc()

_SITE_LINK = re.compile(r"https://kfox\.github\.io/c64cast/([\w./-]+)(?:#([\w-]+))?")


def _published_page_problem(page: str, anchor: str | None) -> str | None:
    """What is wrong with a link to `page` on the documentation site, whose
    generator writes `docs/<book>/<chapter>.md` to `<book>/<chapter>.html`."""
    source = _REPO_ROOT / "docs" / Path(page).with_suffix(".md")
    if not page.endswith(".html") or not source.is_file():
        return "no such page"
    if anchor and anchor not in _bookdoc.file_section_slugs(source.read_text(encoding="utf-8")):
        return "no such section"
    return None


class PublishedSiteLinkTest(unittest.TestCase):
    """The program's own links into the documentation site land on a page."""

    def test_every_site_link_in_the_program_resolves(self) -> None:
        sources = [
            path
            for root, suffixes in (("web/src", {".svelte", ".ts"}), ("c64cast", {".py"}))
            for path in sorted((_REPO_ROOT / root).rglob("*"))
            if path.suffix in suffixes
        ]
        links = [
            (path.relative_to(_REPO_ROOT).as_posix(), *match.groups())
            for path in sources
            for match in _SITE_LINK.finditer(path.read_text(encoding="utf-8"))
        ]
        self.assertTrue(links, "found no site link to check")
        offenders = [
            f"{rel} -> {page}#{anchor or ''}: {problem}"
            for rel, page, anchor in links
            if (problem := _published_page_problem(page, anchor))
        ]
        self.assertEqual(offenders, [], "these links are dead on the published site")


class TextFileWalkTest(unittest.TestCase):
    """What the walk reads, driven over temp trees.

    `no_inherited_git_env` around every case: the walk shells out to `git -C`
    now, and the suite runs inside the pre-commit hook, whose exported
    `GIT_DIR` outranks that `-C` and would answer for the real checkout
    instead of the fixture.
    """

    def test_a_checkout_under_the_root_is_not_walked(self) -> None:
        """A second checkout of this repo below its own root would otherwise be
        read as this checkout's own prose, and fail these guards for whatever
        some other branch says. This repo's agent tooling adds worktrees under
        `.claude/worktrees/`, but the prune is by marker rather than by path:
        a linked worktree marks itself with a `.git` file and a clone with a
        `.git` directory, so both shapes are built here.
        """
        root = Path(tempfile.mkdtemp())
        (root / "ours.md").write_text("ours", encoding="utf-8")

        worktree = root / ".claude" / "worktrees" / "wt"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        (worktree / "theirs.md").write_text("theirs", encoding="utf-8")

        clone = root / "vendor" / "clone"
        (clone / ".git").mkdir(parents=True)
        (clone / "vendored.md").write_text("vendored", encoding="utf-8")

        with no_inherited_git_env(), mock.patch(f"{__name__}._REPO_ROOT", root):
            found = {p.name for p in _text_files()}

        self.assertEqual(found, {"ours.md"})

    def test_an_ignored_tree_is_not_walked(self) -> None:
        """Gitignored output sitting in the checkout is somebody else's file:
        `scripts/diags/out/` is there on the maintainer's machine and holds
        `.md` dumps, and one that quoted a retired doc path would fail
        `RetiredDocsTest` for a file the repo does not carry. An ignored
        *file* goes the same way — a local `c64cast.toml` is ignored by
        `/*.toml`.

        The prune is git's own answer rather than a name added to
        `_SKIP_DIRS`, which would have to be extended once per machine.
        """
        root = Path(tempfile.mkdtemp())
        (root / ".gitignore").write_text("out/\nscratch.md\n", encoding="utf-8")
        (root / "ours.md").write_text("ours", encoding="utf-8")
        (root / "scratch.md").write_text("mine alone", encoding="utf-8")
        dump = root / "out"
        dump.mkdir()
        (dump / "dump.md").write_text("quoting docs/usage.md", encoding="utf-8")

        with no_inherited_git_env(isolate_config=True):
            run_bounded(["git", "-C", str(root), "init", "-q"], capture_output=True, check=True)
            with mock.patch(f"{__name__}._REPO_ROOT", root):
                found = {p.name for p in _text_files()}

        self.assertEqual(found, {"ours.md"})

    def test_a_file_git_does_not_know_about_yet_is_walked(self) -> None:
        """The other half of the contract: untracked is not ignored. A document
        written and not yet added is this checkout's own, so re-seeding the
        walk from `git ls-files` would have stopped reading exactly the file
        whose links nobody has reviewed yet.
        """
        root = Path(tempfile.mkdtemp())
        (root / "brand-new.md").write_text("added in a moment", encoding="utf-8")

        with no_inherited_git_env(isolate_config=True):
            run_bounded(["git", "-C", str(root), "init", "-q"], capture_output=True, check=True)
            with mock.patch(f"{__name__}._REPO_ROOT", root):
                found = {p.name for p in _text_files()}

        self.assertEqual(found, {"brand-new.md"})


class RetiredDocsTest(unittest.TestCase):
    def test_nothing_points_at_the_retired_usage_document(self) -> None:
        """`docs/usage.md` was promoted into the Programmer's Reference Guide.

        It was linked from fourteen places, so the failure mode this guards
        against is a reflex: a new cross-reference written the way every
        surrounding one used to be. Point it at `docs/reference/` instead.
        """
        needle = "usage.md"
        # Two places have to say the name: this file, and the changelog and its
        # fragments, which record the removal and would be useless if they could
        # not name what was removed.
        offenders = [
            str(path.relative_to(_REPO_ROOT))
            for path in _text_files()
            if path != Path(__file__).resolve()
            and not _is_changelog_record(path)
            and needle in path.read_text(encoding="utf-8", errors="ignore")
        ]
        self.assertEqual(offenders, [], "these still point at the retired usage document")


if __name__ == "__main__":
    unittest.main()
