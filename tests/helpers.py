"""Builders shared by the unit tests."""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest import mock

from llmswitch.config import HOME_ENV, Config, ModelSpec, Provider, load_config


def make_spec(
    base_url: str = "http://127.0.0.1:9/v1",
    *,
    name: str = "gemma",
    model_id: str = "gemma-4-26b",
    api_key_env: str = "",
    anthropic: str = "auto",
    anthropic_url: str = "",
    **fields: Any,
) -> ModelSpec:
    """A model on its own provider; ``fields`` are further ``ModelSpec`` fields. The default address never answers."""
    provider = Provider(
        "test", base_url=base_url, api_key_env=api_key_env, anthropic=anthropic, anthropic_url=anthropic_url
    )
    return ModelSpec(name=name, provider=provider, model_id=model_id, **fields)


@contextlib.contextmanager
def temporary_home(**env: str) -> Generator[Path]:
    """A throwaway folder that stands for "~"; ``env`` is set on top of it."""
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder).resolve()
        with mock.patch.dict(os.environ, {HOME_ENV: str(home), **env}):
            yield home


def example_config() -> Config:
    return load_config(Path(__file__).resolve().parent.parent / "config.example.toml")
