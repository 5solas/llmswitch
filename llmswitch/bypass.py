"""Finds requests that could go around the relay: in the settings of every tool and in environment variables."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from llmswitch.config import HOST, PORT, TOOLS, Config, home_dir
from llmswitch.errors import LlmSwitchError
from llmswitch.winenv import Variables

VARIABLES = ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL")  # programs send their requests to the address in them
ENVIRONMENT = "환경 변수"  # stands in the place of the tool for these
UNREADABLE = "설정 파일 (읽을 수 없음)"

Routes = list[tuple[str, bool]]


def list_routes(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    stored: Callable[[str], str] | None = None,
    routes: Callable[[Config, str], Routes | None] | None = None,
) -> list[tuple[str, str, bool]]:
    """Tool, setting, and whether it leads to the relay. A tool without any settings is not listed.

    ``env`` and ``stored`` work as in ``ModelSpec.api_key``. Never raises for what is in the user's files.
    """
    found: list[tuple[str, str, bool]] = []
    for tool, answer in ask_tools(cfg, routes or installed_routes).items():
        listed = answer if isinstance(answer, list) else [(UNREADABLE, False)]
        found += [(tool, item, relayed) for item, relayed in listed]
    variables = Variables(env, stored)
    return found + [(ENVIRONMENT, name, variable_is_fine(variables, name)) for name in VARIABLES]


def installed_routes(cfg: Config, tool: str) -> Routes | None:
    """Every model and address in the installed settings of ``tool``, and whether it uses the relay."""
    name = "llmswitch.tools.%s" % tool
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None
    return module.routes(cfg, home_dir())


def ask_tools(cfg: Config, routes: Callable[[Config, str], Routes | None]) -> dict[str, Routes | str | None]:
    """Per tool its routes, a Korean sentence about what is wrong with its settings, or None when they stay unknown."""
    answers: dict[str, Routes | str | None] = {}
    for tool in TOOLS:
        try:
            answers[tool] = routes(cfg, tool)
        except LlmSwitchError as exc:
            answers[tool] = str(exc)
        except Exception:  # the other tools still count; the text may quote the user's file, so it is not shown
            answers[tool] = None
    return answers


def variable_is_fine(variables: Variables, name: str) -> bool:
    """Whether the variable is unset or holds the address of the relay."""
    value = variables.here(name) or variables.saved(name)
    return not value or _is_relay(value)


def _is_relay(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.hostname in (HOST, "localhost") and parts.port == PORT
    except ValueError:
        return False
