"""Reads config.toml, the one file a person edits."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROLES = ("lead", "build", "quick", "review")
THINKING_LEVELS = ("off", "low", "medium", "high", "default")
THINKING_STYLES = ("effort", "template")
ANTHROPIC_MODES = ("auto", "native", "convert")
TOOLS = ("hermes", "omo", "opencode", "omp", "claude")
HOST = "127.0.0.1"
PORT = 8791
HOME_ENV = "LLMSWITCH_HOME"  # stands in for "~" (tests)
CONFIG_ENV = "LLMSWITCH_CONFIG"  # path of config.toml


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str  # ends in /v1 or similar, never with a trailing slash
    api_key_env: str = ""
    anthropic: str = "auto"
    anthropic_url: str = ""  # falls back to base_url


@dataclass(frozen=True)
class ModelSpec:
    name: str
    provider: Provider
    model_id: str
    context: int = 262144
    output: int = 16384
    thinking: str = "default"
    thinking_style: str = "effort"
    translate: bool = False
    parallel: int = 24
    sampling: dict[str, Any] = field(default_factory=dict)

    @property
    def base_url(self) -> str:
        return self.provider.base_url

    def api_key(self, env: Mapping[str, str] | None = None) -> str:
        """The provider key, or "" when none is configured or found. Never log the result."""
        raise NotImplementedError


@dataclass(frozen=True)
class TranslationConfig:
    translator: str = "gemma"
    answer_korean: bool = True


@dataclass(frozen=True)
class Config:
    path: Path
    models: dict[str, ModelSpec]
    presets: dict[str, dict[str, str]]
    default_preset: str
    fallback: list[str]
    first_output_timeout_s: float = 75
    total_wait_s: float = 240
    parallel: int = 24
    lead_extra: int = 2
    translation: TranslationConfig = field(default_factory=TranslationConfig)


def home_dir(env: Mapping[str, str] | None = None) -> Path:
    """The directory "~" stands for. ``LLMSWITCH_HOME`` overrides the real home."""
    override = (os.environ if env is None else env).get(HOME_ENV)
    return Path(override) if override else Path.home()


def data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Holds state.json, logs, the translation cache, the pid file and backups."""
    return home_dir(env) / ".llmswitch"


def default_config_path(env: Mapping[str, str] | None = None) -> Path:
    override = (os.environ if env is None else env).get(CONFIG_ENV)
    return Path(override) if override else Path(__file__).resolve().parent.parent / "config.toml"


def load_config(path: Path) -> Config:
    """Parse and validate. Raises ``ConfigError`` listing every problem at once, in Korean."""
    raise NotImplementedError


def advertised_context(cfg: Config) -> int:
    """Context length told to every tool: safe whichever model a role is switched to."""
    raise NotImplementedError
