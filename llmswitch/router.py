"""Turns the model name a tool asked for into the models to try, in order."""

from __future__ import annotations

from dataclasses import dataclass

from llmswitch.config import ROLES, Config, model_context, role_context
from llmswitch.errors import LlmSwitchError
from llmswitch.health import Health
from llmswitch.state import State


class UnknownModel(LlmSwitchError):
    """The requested name is neither a role nor a configured model."""


@dataclass(frozen=True)
class Route:
    requested: str  # exactly as the tool sent it
    role: str | None  # None when a model was named directly
    candidates: list[str]  # model names, first choice first


def NAMES(cfg: Config) -> list[str]:
    """Every name a tool may use: the roles, then the models."""
    return [*ROLES, *cfg.models]


def told_context(cfg: Config, name: str) -> int:
    """Context length told to the tools for one of ``NAMES``."""
    return role_context(cfg, name) if name in ROLES else model_context(cfg, name)


def _claude_role(name: str) -> str:
    if "haiku" in name:
        return "quick"
    return "lead" if "opus" in name or "fable" in name else "build"


def resolve(requested: str, cfg: Config, state: State, health: Health, now: float) -> Route:
    """A role gets fallbacks, except "review": a stand-in overlooks too much, so a slow reviewer is waited for.

    A model named directly is never swapped for another one.
    """
    if requested in cfg.models:
        return Route(requested, None, [requested])
    if requested in ROLES:
        role = requested
    elif requested.startswith("claude-"):
        role = _claude_role(requested)
    else:
        raise UnknownModel("'%s'은(는) 없는 모델 이름입니다. 쓸 수 있는 이름: %s" % (requested, ", ".join(NAMES(cfg))))
    others = [] if role == "review" else [name for name in cfg.fallback if cfg.models[name].may_have(role)]
    in_order = dict.fromkeys([state.roles[role], *others])
    return Route(requested, role, sorted(in_order, key=lambda model: health.cooling(model, now)))
