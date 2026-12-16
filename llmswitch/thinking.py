"""Writes the configured thinking level into a request body. The input body is never changed."""

from __future__ import annotations

from typing import Any

from llmswitch.config import ModelSpec


def _changed_part(body: dict[str, Any], key: str, remove: tuple[str, ...], add: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``body`` whose dict at ``key`` lost and gained entries; an empty result drops the key."""
    old = body.get(key)
    part = {name: value for name, value in old.items() if name not in remove} if isinstance(old, dict) else {}
    part.update(add)
    out = {name: value for name, value in body.items() if name != key}
    if part:
        out[key] = part
    return out


def apply_openai(body: dict[str, Any], spec: ModelSpec, level: str | None = None) -> dict[str, Any]:
    """Body for /chat/completions. ``level`` None means the model's own setting."""
    level = spec.thinking if level is None else level
    if level == "default":
        return dict(body)
    # Servers may read both switches, so whatever the tool sent for the other style has to go too.
    switch: dict[str, Any] = {}
    if spec.thinking_style == "template":
        switch["enable_thinking"] = level != "off"
        if level == "medium":
            switch["medium_effort"] = True
    out = _changed_part(body, "chat_template_kwargs", ("enable_thinking", "medium_effort"), switch)
    out.pop("reasoning_effort", None)
    if spec.thinking_style == "effort":
        out["reasoning_effort"] = "none" if level == "off" else level
    return out


def apply_anthropic(body: dict[str, Any], spec: ModelSpec, level: str | None = None) -> dict[str, Any]:
    """Body for /messages. ``level`` None means the model's own setting."""
    level = spec.thinking if level is None else level
    if level == "default":
        return dict(body)
    if level == "off":
        out = _changed_part(body, "output_config", ("effort",), {})
        out["thinking"] = {"type": "disabled"}
        return out
    # The tool's own ``thinking`` form stays: Claude Code retries with another form when a server rejects one.
    return _changed_part(body, "output_config", (), {"effort": level})
