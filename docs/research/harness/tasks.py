"""Twelve past fixes of this repository as tasks: the old source, graded by the tests that came with the fix."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
WORK = Path(tempfile.gettempdir()) / "llmswitch-harness"  # sources, runs and results; can be deleted
TASKS = "f62d9da ffe0938 1d3e5c6 844c31d dca8497 fdfce06 dab9989 dd92d1d dde15e4 621d078 1b41951 fec5447".split()
SOURCES = "# Source files you may change (complete)\n"
TESTS = "\n\n# Change of the tests (already applied, must not be changed)\n"
KEPT_OUT = shutil.ignore_patterns("home", "__pycache__", "old.txt")
AT_ONCE = threading.BoundedSemaphore(8)  # programs that run at the same time, so that the PC stays usable


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=True).stdout


def unpack(commit: str, where: Path, *paths: str) -> None:
    where.mkdir(parents=True, exist_ok=True)
    data = git("archive", "--format=tar", commit, *paths)
    subprocess.run(["tar", "-xf", "-", "-C", str(where)], input=data, check=True)


def clean_env(where: Path, home: Path | None = None) -> dict[str, str]:
    """No keys, and a home folder of its own, for code that a model wrote or changed."""
    env = {k: v for k, v in os.environ.items() if not re.search("KEY|TOKEN|SECRET|PASSWORD|LLMSWITCH", k, re.I)}
    home = home or where / "home"
    folders = {"USERPROFILE": "", "HOME": "", "APPDATA": "AppData/Roaming", "LOCALAPPDATA": "AppData/Local"}
    for name, sub in folders.items():
        (home / sub).mkdir(parents=True, exist_ok=True)
        env[name] = str(home / sub)
    return env | {"PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(where), "PYTHONHASHSEED": "0"}


def python(where: Path, args: list[str], limit_s: float) -> tuple[int | None, str]:
    """(exit code, output); the code is None when the time was up."""
    try:
        with AT_ONCE:
            done = subprocess.run(
                [sys.executable, *args], cwd=where, env=clean_env(where), capture_output=True, timeout=limit_s
            )
    except subprocess.TimeoutExpired:
        return None, "This did not end within %g seconds." % limit_s
    text = (done.stdout + done.stderr).decode("utf-8", "replace").replace("\r\n", "\n")
    return done.returncode, text.replace(str(where), ".")


def run_tests(where: Path, names: list[str]) -> tuple[bool, str]:
    code, out = python(where, ["-m", "unittest", *names], 150)
    return code == 0, out


def shorten(out: str, limit: int) -> str:
    at = out.find("=" * 70)
    out = out[at:] if at >= 0 else out
    return out if len(out) <= limit else out[: limit * 2 // 3] + "\n... (shortened) ...\n" + out[-limit // 3 :]


class Task:
    """``text`` is everything the planner sees; ``request`` and ``sources`` are parts of it."""

    def __init__(self, commit: str) -> None:
        self.id = commit
        self.old, self.new = WORK / "tasks" / commit / "old", WORK / "tasks" / commit / "new"
        if not self.new.exists():
            unpack(commit + "^", self.old)
            shutil.rmtree(self.old / "tests")
            unpack(commit, self.old, "tests")
            unpack(commit, self.new)
        files = git("show", "--name-only", "--format=", commit).decode().split()
        self.src = [f for f in files if re.match(r"llmswitch/.*\.py$", f) and (self.old / f).exists()]
        self.tests = ["tests." + Path(f).stem for f in files if re.fullmatch(r"tests/test_\w+\.py", f)]
        self.request = re.sub(r"\n*Co-Authored-By:.*", "", git("log", "-1", "--format=%B", commit).decode()).strip()
        self.sources = "\n\n".join(
            '<file path="%s">\n%s</file>' % (f, (self.old / f).read_text(encoding="utf-8")) for f in self.src
        )
        failing = self.old / "old.txt"
        if not failing.exists():
            failing.write_text(run_tests(self.old, self.tests)[1], encoding="utf-8")
        self.text = (
            "You work in a Python 3.14 repository: a local relay between coding tools and LLM servers. Its messages for "
            "users are Korean.\n\n# Task\n%s\n\n%s%s%s```diff\n%s```\n\n# Result of `python -m unittest %s` now\n```\n%s\n```"
        ) % (
            self.request,
            SOURCES,
            self.sources,
            TESTS,
            git("show", "--format=", commit, "--", "tests").decode(),
            " ".join(self.tests),
            shorten(failing.read_text(encoding="utf-8"), 7000),
        )


def copy_of(source: Path, name: str, *left_out: str) -> Path:
    where = WORK / "runs" / name
    shutil.rmtree(where, ignore_errors=True)
    skip = shutil.ignore_patterns(*left_out)
    shutil.copytree(source, where, ignore=lambda d, names: KEPT_OUT(d, names) | skip(d, names))
    return where
