"""`make web-bump` leaves its rebuilt bundle on the remote, or says what is left."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _child_process import run_bounded

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rebuild_bundle_for_bump.sh"

DEPENDABOT_BRANCH = "dependabot/npm"
BUMP_BRANCH = "build/web-bundle-pr7"
LOCK = "web/package-lock.json"
MANIFEST = "web/package.json"
APP_JS = "c64cast/web/dist/assets/app.js"

FAKE_GH = """#!/bin/sh
case "$*" in
  *files*) printf '%s\\n' web/package-lock.json web/package.json ;;
  *) printf '%s\\t%s\\t%s\\n' "$FAKE_HEAD_REF" "$FAKE_HEAD_SHA" main ;;
esac
"""
FAKE_MAKE = f"#!/bin/sh\ncp {LOCK} {APP_JS}\n"
FAKE_TOOL = "#!/bin/sh\n"


@unittest.skipIf(sys.platform == "win32", "the script is a bash script for a POSIX checkout")
class RebuildBundleForBumpTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.remote = root / "remote.git"
        self.checkout = root / "checkout"
        tools = root / "bin"
        tools.mkdir()
        for name, body in {
            "gh": FAKE_GH,
            "make": FAKE_MAKE,
            "npm": FAKE_TOOL,
            "node": FAKE_TOOL,
        }.items():
            self._write_executable(tools / name, body)

        inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env = inherited | {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self._make_checkout()

    @staticmethod
    def _write_executable(path: Path, body: str) -> None:
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        done = run_bounded(
            ["git", *args],
            cwd=cwd or self.checkout,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def _write(self, name: str, text: str) -> None:
        path = self.checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _make_checkout(self) -> None:
        self.checkout.mkdir()
        self._git("init", "-q", "--bare", str(self.remote))
        self._git("init", "-q", "-b", "main")
        self._git("remote", "add", "origin", str(self.remote))
        for name in (LOCK, MANIFEST, APP_JS):
            self._write(name, "old\n")
        (self.checkout / "scripts").mkdir()
        shutil.copy(SCRIPT, self.checkout / "scripts")
        self._git("add", ".")
        self._git("commit", "-qm", "base")
        self._git("checkout", "-qb", DEPENDABOT_BRANCH)
        self._write(LOCK, "new\n")
        self._write(MANIFEST, "new\n")
        self._git("commit", "-qam", "bump")
        self.env["FAKE_HEAD_REF"] = DEPENDABOT_BRANCH
        self.env["FAKE_HEAD_SHA"] = self._git("rev-parse", "HEAD")
        self._git("push", "-q", "origin", "main", DEPENDABOT_BRANCH)
        self._git("checkout", "-q", "main")

    def _bump(self):
        return run_bounded(
            ["bash", "scripts/rebuild_bundle_for_bump.sh", "7"],
            cwd=self.checkout,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_pushes_the_bump_and_its_bundle_as_one_commit(self) -> None:
        done = self._bump()

        self.assertEqual(done.returncode, 0, done.stderr)
        pushed = self._git("diff", "--name-only", "main", BUMP_BRANCH, cwd=self.remote)
        self.assertEqual(pushed.splitlines(), [APP_JS, LOCK, MANIFEST])
        self.assertEqual(
            self._git("rev-list", "--count", f"main..{BUMP_BRANCH}", cwd=self.remote), "1"
        )
        self.assertEqual(
            self._git("rev-parse", "--abbrev-ref", "@{upstream}"), f"origin/{BUMP_BRANCH}"
        )

    def test_a_refused_commit_keeps_the_rebuild_staged_and_pushes_nothing(self) -> None:
        self._write_executable(self.checkout / ".git/hooks/pre-commit", "#!/bin/sh\nexit 1\n")

        done = self._bump()

        self.assertEqual(done.returncode, 1)
        self.assertIn("The commit failed", done.stderr)
        self.assertEqual(self._git("symbolic-ref", "--short", "HEAD"), BUMP_BRANCH)
        self.assertEqual(
            self._git("diff", "--cached", "--name-only").splitlines(), [APP_JS, LOCK, MANIFEST]
        )
        self.assertEqual(self._git("branch", "--list", BUMP_BRANCH, cwd=self.remote), "")

    def test_a_refused_push_keeps_the_commit(self) -> None:
        self._write_executable(self.remote / "hooks/pre-receive", "#!/bin/sh\nexit 1\n")

        done = self._bump()

        self.assertEqual(done.returncode, 1)
        self.assertIn("The push failed", done.stderr)
        self.assertEqual(self._git("rev-list", "--count", f"main..{BUMP_BRANCH}"), "1")


if __name__ == "__main__":
    unittest.main()
