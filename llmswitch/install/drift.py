"""Compares the installed settings of the tools with config.toml. Reads files only; starts and changes nothing."""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from llmswitch import winenv
from llmswitch.advice import some
from llmswitch.bypass import installed_routes
from llmswitch.config import HOST, PORT, TOOLS, Config, home_dir
from llmswitch.errors import LlmSwitchError
from llmswitch.install import files
from llmswitch.install.apply import KIND_FILE, TOOL_TITLES
from llmswitch.install.originals import Originals

ADDRESS_VARIABLES = ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL")
NOT_INSTALLED = "도구들이 아직 중계기를 쓰지 않습니다. 명령 창에서 llm install을 실행하세요."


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
    installed = _installed_tools()
    if installed is not None and not installed:
        warnings.append(NOT_INSTALLED)
    elif installed:
        text = "%s 설정에 중계기를 거치지 않는 항목이 있습니다: %s. 명령 창에서 llm install을 다시 실행하세요."
        warnings += [text % (TOOL_TITLES[tool], some(items, 3)) for tool, items in direct.items() if items]
        old = [TOOL_TITLES[tool] for tool in TOOLS if tool in installed and not direct[tool] and _is_old(cfg, tool)]
        if old:
            text = "도구 설정이 지금 config.toml과 다릅니다: %s. 명령 창에서 llm install을 실행하세요."
            warnings.append(text % ", ".join(old))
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


def _installed_tools() -> set[str] | None:
    """The tools `llm install` has set up, or None when its record cannot be read."""
    try:
        return {entry.tool for entry in Originals.load().entries.values()}
    except LlmSwitchError:
        return None


def _is_old(cfg: Config, tool: str) -> bool:
    """Whether an install would change a file of ``tool``.

    Hermes is left out because its build starts a program. The context it is told is written for Claude Code too.
    The `llm` commands are left out because they name the Python they were installed with.
    """
    if tool == "hermes":
        return False
    try:
        changes = importlib.import_module("llmswitch.tools." + tool).build(cfg, home_dir())
        return any(
            change.tool == tool
            and change.kind == KIND_FILE
            and change.keys  # none when a tool only wrote its file in another layout
            and files.read(change.path) != change.content
            for change in changes
        )
    except LlmSwitchError, OSError:
        return False


def _is_relay(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.hostname in (HOST, "localhost") and parts.port == PORT
    except ValueError:
        return False
