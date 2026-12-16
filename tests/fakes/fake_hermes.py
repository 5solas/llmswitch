"""A stand-in for the `hermes` and `opencode` commands; works on a folder the test owns and starts nothing."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from llmswitch.contracts import ProcResult


class FakeCommands:
    """A ``RunCommand``. ``folder`` is the Hermes folder it reports and writes to."""

    def __init__(self, folder: Path, *, settings: dict[str, Any] | None = None) -> None:
        self.folder = folder
        self.settings = settings if settings is not None else {}
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.hermes_missing = False
        self.refuse: set[str] = set()  # `config set` of these keys exits 1
        self.ignore: set[str] = set()  # `config set` of these keys says yes and changes nothing
        self.interrupt: set[str] = set()  # Ctrl+C while these keys are being set
        self.writes_env: bytes | None = None  # what `config set` leaves in .env, as Hermes does with a key
        self.get_answers: dict[str, list[ProcResult]] = {}  # what the next `config get` calls of a section return
        self.opencode_status: str | None = None  # printed by `opencode service status`; None: not installed

    @property
    def config(self) -> Path:
        return self.folder / "config.yaml"

    def __call__(
        self,
        cmd: Sequence[str] | str,
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        shell: bool = False,
        input_text: str | None = None,
    ) -> ProcResult:
        argv = [cmd] if isinstance(cmd, str) else list(cmd)
        self.calls.append(argv)
        self.envs.append(env)
        if argv[0] == "opencode":
            return self._opencode(argv)
        if argv[0] != "hermes" or self.hermes_missing:
            return ProcResult(argv, None, "", "", 0.0, error="command not found: %s" % argv[0])
        if argv[1:] == ["config", "path"]:
            return ProcResult(argv, 0, "%s\n" % self.config, "", 0.0)
        if argv[1:3] == ["config", "set"]:
            return self._set(argv)
        if argv[1:3] == ["config", "unset"]:
            return self._unset(argv)
        if argv[1:3] == ["config", "get"] and argv[4:] == ["--json"]:
            if self.get_answers.get(argv[3]):
                return self.get_answers[argv[3]].pop(0)
            found = self.settings.get(argv[3])
            if found is None:
                return ProcResult(argv, 1, "", "Config key not set: %s" % argv[3], 0.0)
            return ProcResult(argv, 0, json.dumps(found) + "\n", "", 0.0)
        raise AssertionError("unexpected command: %s" % argv)

    def _opencode(self, argv: list[str]) -> ProcResult:
        if self.opencode_status is None:
            return ProcResult(argv, None, "", "", 0.0, error="command not found: opencode")
        return ProcResult(argv, 0, self.opencode_status if argv[2] == "status" else "", "", 0.0)

    def _set(self, argv: list[str]) -> ProcResult:
        key, value = argv[3], argv[4]
        if key in self.interrupt:
            raise KeyboardInterrupt
        if key in self.refuse:
            return ProcResult(argv, 1, "", "cannot read line 3: api_key: sk-secret-in-file", 0.0)
        if key not in self.ignore:
            node = self.settings
            *parents, last = key.split(".")
            for parent in parents:
                node = node.setdefault(parent, {})
            node[last] = int(value) if value.isdigit() else value
            self._write()
            if self.writes_env is not None:
                (self.folder / ".env").write_bytes(self.writes_env)
        return ProcResult(argv, 0, "Set %s = %s" % (key, value), "", 0.0)

    def _unset(self, argv: list[str]) -> ProcResult:
        node = self.settings
        *parents, last = argv[3].split(".")
        for parent in parents:
            node = node.get(parent, {})
        if last not in node:
            return ProcResult(argv, 1, "", "Config key not set: %s" % argv[3], 0.0)
        del node[last]
        self._write()
        return ProcResult(argv, 0, "", "", 0.0)

    def _write(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.config.write_text(_yaml(self.settings), encoding="utf-8", newline="\n")


def _yaml(node: dict[str, Any], depth: int = 0) -> str:
    out = ""
    for key, value in node.items():
        pad = "  " * depth
        out += "%s%s:\n%s" % (pad, key, _yaml(value, depth + 1)) if isinstance(value, dict) else ""
        out += "" if isinstance(value, dict) else "%s%s: %s\n" % (pad, key, value)
    return out
