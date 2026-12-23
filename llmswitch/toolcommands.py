"""How `llm test` asks each agent tool one question without a screen, as measured in docs/verified/*.md."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from llmswitch.config import COMPACT, ROLES
from llmswitch.tools.modelrefs import role_model

ASKED = tuple(role for role in ROLES if role != COMPACT)  # nobody asks "compact": a tool uses it for itself


@dataclass(frozen=True)
class ToolCommand:
    """The question goes to stdin: a .cmd file would cut it at a line break, and an open stdin blocks some tools."""

    argv: Callable[[str], list[str]]  # for a role
    answer: Callable[[str], bool]  # whether this output holds an answer of the model
    roles: tuple[str, ...] = ASKED  # those a question can be given to
    side_requests: int = 0  # how many requests with the question in them the tool may send to "quick" by itself
    starts: str = ""  # the program behind a launcher, which can be missing although the launcher is there

    @property
    def program(self) -> str:
        """What has to be on the PC for the tool to be installed; a launcher comes from `llm install`."""
        return self.starts or self.argv("lead")[0]


def _hermes(role: str) -> list[str]:
    # "lead" is the configured main model. With another model Hermes would guess a provider from its name.
    named = [] if role == "lead" else ["--provider", "custom", "--model", role]
    return ["hermes", "chat", "-Q", "--query-file", "-", *named]


def _omo(role: str) -> list[str]:
    return ["omo", "-p", "--model", role_model(role)]


# opencode has no option for a role, but each of these agents has one; see tools/opencode.py.
_AGENTS = {"lead": "plan", "build": "build", "quick": "explore", "review": "reviewer"}


def _opencode(role: str) -> list[str]:
    return ["opencode", "run", "--agent", _AGENTS[role], "--format", "json", "--auto"]


def _omp(role: str) -> list[str]:
    return ["omp", "-p", "--mode", "json", "--auto-approve", "--model", role_model(role)]


def _claude(role: str) -> list[str]:
    return ["claude-local", "-p", "--model", role, "--output-format", "json", "--permission-mode", "acceptEdits"]


def _any_text(stdout: str) -> bool:
    return bool(stdout.strip())


def _opencode_text(stdout: str) -> bool:
    return any(event.get("type") == "text" and _part(event, "part").get("text") for event in _events(stdout))


def _omp_text(stdout: str) -> bool:
    messages = [_part(event, "message") for event in _events(stdout) if event.get("type") == "message_end"]
    return any(message.get("role") == "assistant" and message.get("stopReason") == "stop" for message in messages)


def _claude_text(stdout: str) -> bool:
    return any(event.get("is_error") is False and event.get("result") for event in _events(stdout))


def _events(stdout: str) -> Iterator[dict[str, Any]]:
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _part(event: dict[str, Any], name: str) -> dict[str, Any]:
    part = event.get(name)
    return part if isinstance(part, dict) else {}


COMMANDS = {
    # A title. The installed source skips it for a single question, but that was not measured. A record tells it
    # from the question only by `tools` (the question offers tools, a title does not); without that, one request to
    # "quick" does not count as proof.
    "hermes": ToolCommand(_hermes, _any_text, side_requests=1),
    "omo": ToolCommand(_omo, _any_text),
    "opencode": ToolCommand(_opencode, _opencode_text, side_requests=1),  # a title, without tools
    "omp": ToolCommand(_omp, _omp_text),
    "claude": ToolCommand(_claude, _claude_text, ("lead", "build", "quick"), starts="claude"),
}
