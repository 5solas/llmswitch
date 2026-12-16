"""Config objects for the routing tests, built directly so they need no config.toml."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from llmswitch.config import Config, ModelSpec, Provider

PROVIDER = Provider(name="fake", base_url="http://127.0.0.1:9/v1")


def make_spec(name: str = "nemotron", **fields: Any) -> ModelSpec:
    return replace(ModelSpec(name=name, provider=PROVIDER, model_id="org/" + name), **fields)


def make_config(**fields: Any) -> Config:
    """The three models and presets of the example config."""
    cfg = Config(
        path=Path("config.toml"),
        models={
            "nemotron": make_spec("nemotron", translate=True),
            "gemma": make_spec("gemma"),
            "inkling": make_spec("inkling"),
        },
        presets={
            "inkling": {"lead": "inkling", "build": "nemotron", "quick": "gemma", "review": "inkling"},
            "nemotron": {"lead": "nemotron", "build": "nemotron", "quick": "gemma", "review": "inkling"},
            "no-inkling": {"lead": "nemotron", "build": "nemotron", "quick": "gemma", "review": "nemotron"},
        },
        default_preset="nemotron",
        fallback=["nemotron", "inkling", "gemma"],
    )
    return replace(cfg, **fields)


def without_inkling(cfg: Config) -> Config:
    """What config.toml looks like after Inkling was deleted from it."""
    return replace(
        cfg,
        models={name: spec for name, spec in cfg.models.items() if name != "inkling"},
        presets={"nemotron": cfg.presets["no-inkling"]},
        fallback=["nemotron", "gemma"],
    )
