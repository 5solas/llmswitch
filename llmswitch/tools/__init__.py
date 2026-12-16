"""Builds the settings of each agent tool."""

from __future__ import annotations

from llmswitch.config import HOST, PORT


def relay_url(tool: str) -> str:
    """The base address a tool is given. Claude Code appends /v1 itself."""
    base = "http://%s:%d/%s" % (HOST, PORT, tool)
    return base if tool == "claude" else base + "/v1"
