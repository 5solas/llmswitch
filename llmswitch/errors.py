"""Exception types shared by all modules."""

from __future__ import annotations


class LlmSwitchError(Exception):
    """Base class. The CLI prints the message and exits with code 2."""


class ConfigError(LlmSwitchError):
    """config.toml is missing, unreadable or invalid. ``problems`` holds one Korean line per problem."""

    def __init__(self, problems: str | list[str]) -> None:
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


class InstallError(LlmSwitchError):
    """Installing, backing up or restoring tool settings failed."""
