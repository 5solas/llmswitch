"""Compares the installed settings of the tools with config.toml. Reads files only; starts and changes nothing."""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from llmswitch import winenv
from llmswitch.advice import some
from llmswitch.bypass import installed_routes
from llmswitch.config import HOST, PORT, TOOLS, Config, home_dir
from llmswitch.install import files
from llmswitch.install.apply import KIND_FILE, TOOL_TITLES
from llmswitch.install.originals import Originals, UnreadableRecord

ADDRESS_VARIABLES = ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL")
NOT_INSTALLED = "도구들이 아직 중계기를 쓰지 않습니다. 명령 창에서 llm install을 실행하세요."
NO_RECORD = (
    "설치 기록을 읽지 못해 도구 설정이 지금 config.toml과 같은지 확인할 수 없습니다. 이대로는 llm install과 llm restore도 "
    "멈춥니다. %s"
)


@dataclass(frozen=True)
class Drift:
    """``routes`` and the part of ``warnings`` in the status that is about the tools on this computer."""

    routes: list[dict[str, Any]]
    warnings: list[str]


def look(cfg: Config) -> Drift:
    """Takes a moment, so call it seldom and not on the event loop."""
    found = {tool: _routes(cfg, tool) for tool in TOOLS}
    routes = [{"tool": tool, "item": item, "ok": ok} for tool, items in found.items() for item, ok in items]
    direct = {tool: [item for item, ok in items if not ok] for tool, items in found.items()}
    warnings: list[str] = []
    problem, installed = "", set[str]()
    try:
        installed = {entry.tool for entry in Originals.load().entries.values()}
    except UnreadableRecord as exc:
        problem = NO_RECORD % exc.step
    if not installed and not problem:
        warnings.append(NOT_INSTALLED)
    else:
        step = "아래의 설치 기록부터 고치세요." if problem else "명령 창에서 llm install을 다시 실행하세요."
        text = "%s 설정에 중계기를 거치지 않는 항목이 있습니다: %s. " + step
        warnings += [text % (TOOL_TITLES[tool], some(items, 3)) for tool, items in direct.items() if items]
    if problem:
        warnings.append(problem)
    else:
        compared = [tool for tool in TOOLS if tool in installed and not direct[tool]]
        warnings += _comparison_warnings({TOOL_TITLES[tool]: is_old(cfg, tool) for tool in compared})
    for name in ADDRESS_VARIABLES:
        value = _for_new_programs(name).strip()
        if not value:
            continue
        ok = _is_relay(value)
        routes.append({"tool": "환경 변수", "item": name, "ok": ok})
        if not ok:
            text = (
                "환경 변수 %s에 다른 주소가 있어 도구가 중계기를 거치지 않을 수 있습니다. "
                "새 터미널에서 llm check를 실행하면 고치는 법이 나옵니다."
            )
            warnings.append(text % name)
    return Drift(routes, warnings)


def outdated(cfg: Config, tools: Iterable[str]) -> dict[str, bool | None]:
    """For each of ``tools`` that the install record lists: whether an install would change its files (None: unknown).

    Raises ``UnreadableRecord``. This is the comparison of ``look``, for `llm check`.
    """
    installed = {entry.tool for entry in Originals.load().entries.values()}
    return {tool: is_old(cfg, tool) for tool in tools if tool in installed}


def _comparison_warnings(old: dict[str, bool | None]) -> list[str]:
    """``old`` tells for each title whether an install would change its files, or None when that is unknown."""
    texts = (
        (
            None,
            "도구 설정이 지금 config.toml과 같은지 확인하지 못했습니다: %s. "
            "명령 창에서 llm install --dry-run을 실행하면 이유를 볼 수 있습니다.",
        ),
        (True, "도구 설정이 지금 config.toml과 다릅니다: %s. 명령 창에서 llm install을 실행하세요."),
    )
    found = ((text, [title for title, answer in old.items() if answer is wanted]) for wanted, text in texts)
    return [text % ", ".join(titles) for text, titles in found if titles]


def _for_new_programs(name: str) -> str:
    """The value a tool gets that is started now.

    This runs in the relay, whose own environment stays as it was when the relay was started: it may hold a value
    the user has deleted since, or hide one saved later. So it counts only where no saved values can be read.
    """
    return winenv.stored_env(name) if sys.platform == "win32" else os.environ.get(name, "")


def _routes(cfg: Config, tool: str) -> list[tuple[str, bool]]:
    try:
        return installed_routes(cfg, tool) or []
    except Exception:  # whatever is wrong with the files of one tool, the others are still shown
        return [("설정 파일 (읽을 수 없음)", False)]


def is_old(cfg: Config, tool: str) -> bool | None:
    """Whether an install would change a file of ``tool``, or None when that cannot be found out.

    Of Hermes only the numbers that follow config.toml are compared, because its build starts a program.
    The `llm` commands are left out because they name the Python they were installed with.
    """
    try:
        module = importlib.import_module("llmswitch.tools." + tool)
        if tool == "hermes":
            return module.has_other_numbers(cfg, home_dir())
        changes = module.build(cfg, home_dir())
        return any(
            change.tool == tool
            and change.kind == KIND_FILE
            and change.keys  # none when a tool only wrote its file in another layout
            and files.read(change.path) != change.content
            for change in changes
        )
    except Exception:  # whatever is wrong with one tool, the others are still compared
        return None


def _is_relay(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.hostname in (HOST, "localhost") and parts.port == PORT
    except ValueError:
        return False
