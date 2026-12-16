"""Builders shared by the unit tests."""

from __future__ import annotations

from typing import Any

from llmswitch.config import ModelSpec, Provider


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
