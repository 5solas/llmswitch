"""Data types shared between modules that must not import each other."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass
class ProcResult:
    """Outcome of one external command."""

    argv: list[str] | str
    returncode: int | None  # None when it timed out or could not start
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    error: str = ""  # non-empty when the process could not be started

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.error


class RunCommand(Protocol):
    """Signature of ``llmswitch.install.proc.run``."""

    def __call__(
        self,
        cmd: Sequence[str] | str,
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
        shell: bool = False,
        input_text: str | None = None,
    ) -> ProcResult: ...


@dataclass
class HermesSetting:
    """One `hermes config set <key> <value>` call."""

    key: str  # dotted key, e.g. "auxiliary.compression.model"
    value: Any  # str, int, float, bool or list
    verified: bool = True  # False: key name not confirmed from docs
    note: str = ""


@dataclass(frozen=True)
class Finding:
    """One line of `llm check` / `llm test`. ``fix`` is a command to run or a line to edit."""

    status: str  # "정상" | "주의" | "실패" | "확인 못 함" | "설치 안 됨 (건너뜀)"
    title: str
    detail: str = ""
    fix: str = ""
