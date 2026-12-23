"""A temporary home folder with settings copied from ``tests/fixtures``, shared by the tests of the tool modules."""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

from llmswitch.config import Config
from llmswitch.errors import InstallError
from llmswitch.install.apply import Change
from tests.routing_helpers import make_config

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLES = Path(__file__).resolve().parent.parent / "docs" / "verified" / "samples"
Build = Callable[[Config, Path], list[Change]]
LONG, SHORT = 980582, 108953  # (1048576 - 16384) * 95 % and (131072 - 16384) * 95 %
LENGTHS = {
    name: SHORT if name in ("quick", "gemma") else LONG
    for name in ("lead", "build", "quick", "review", "compact", "nemotron", "gemma", "inkling")
}


class ToolSettingsCase(unittest.TestCase):
    """The current folder is inside the temporary home, so no search through parent folders leaves it."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve() / "home"
        self.project = self.home / "work" / "project"
        self.project.mkdir(parents=True)
        self.enterContext(contextlib.chdir(self.project))
        self.cfg = make_config()

    def put(self, name: str, text: str) -> Path:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def put_fixture(self, name: str, fixture: str) -> Path:
        return self.put(name, (FIXTURES / fixture).read_text("utf-8"))

    def install(self, build: Build) -> dict[str, Change]:
        """Writes what ``build`` returns, as applying it would; keyed by file name."""
        changes = build(self.cfg, self.home)
        for change in changes:
            assert change.content is not None
            change.path.parent.mkdir(parents=True, exist_ok=True)
            change.path.write_bytes(change.content)
        return {change.path.name: change for change in changes}

    def assert_idempotent(self, build: Build) -> None:
        first = [(change.path, change.content) for change in self.install(build).values()]
        again = build(self.cfg, self.home)
        self.assertEqual([(change.path, change.content) for change in again], first)
        self.assertEqual([change.keys for change in again], [[] for _ in again])
        self.assertFalse([note for change in again for note in change.notes if "지웁니다" in note or "사라" in note])

    def assert_refuses(self, build: Build, name: str, content: bytes) -> None:
        """The broken file is named in Korean, its content is not repeated, and it stays as it was."""
        path = self.put(name, "")
        path.write_bytes(content)
        with self.assertRaises(InstallError) as caught:
            build(self.cfg, self.home)
        self.assertIn(str(path), str(caught.exception))
        self.assertRegex(str(caught.exception), "[가-힣]")
        self.assertNotIn("FAKE-KEY", str(caught.exception))
        self.assertEqual(path.read_bytes(), content)
