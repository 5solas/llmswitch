"""Plans, applies and restores the settings of every tool."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from llmswitch.contracts import HermesSetting

KIND_FILE = "file"
KIND_HERMES = "hermes"


@dataclass(frozen=True)
class Change:
    """One settings file to write, or one ordered batch of `hermes config` calls."""

    tool: str  # one of config.TOOLS or "llm"
    path: Path
    kind: str  # KIND_FILE (content = full new bytes) | KIND_HERMES (settings/unset)
    keys: list[str]  # dotted key names shown by --dry-run, never values
    content: bytes | None = None
    settings: list[HermesSetting] = field(default_factory=list)
    unset: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # Korean, shown before applying
