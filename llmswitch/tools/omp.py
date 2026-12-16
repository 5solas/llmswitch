"""Settings of omp: ~/.omp/agent/models.yml and ~/.omp/agent/config.yml."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from llmswitch.config import Config
from llmswitch.install.apply import Change
from llmswitch.tools import miniyaml, relay_url
from llmswitch.tools.modelrefs import (
    LOCAL_KEY,
    PROVIDER,
    Keys,
    Relay,
    Route,
    find,
    project_files,
    provider_routes,
    relay_for,
    relay_models,
    removed_note,
    role_model,
    without_bypass,
)
from llmswitch.tools.settingsfile import Source, file_change, installed_data, read_yaml, section

TOOL = "omp"

MODEL_ROLES = {
    "default": "build",
    "task": "build",
    "vision": "build",
    "slow": "lead",
    "plan": "lead",
    "smol": "quick",
    "commit": "quick",
    "tiny": "quick",
    "memory": "quick",
    "widget": "quick",
    "advisor": "review",
}
# Built-in providers that omp 19.7.0 looks up at start without any key. Keep the list whole: leaving out a single
# catalogue provider brings the outside requests back. "deepinfra" is here because its key may be in the environment.
DISABLED_PROVIDERS = (
    "deepinfra alibaba-coding-plan amazon-bedrock anthropic azure cerebras charm-hyper cline-pass "
    "cloudflare-ai-gateway commandcode coreweave deepseek factory-droid github-copilot google google-vertex groq "
    "huggingface kilo llama.cpp lm-studio minimax minimax-cn minimax-code minimax-code-cn mistral modular moonshot "
    "nanogpt nvidia ollama ollama-cloud openai opencode-go opencode-zen qwen-portal synthetic together umans venice "
    "xai xiaomi xiaomi-token-plan-ams xiaomi-token-plan-cn xiaomi-token-plan-sgp zai zenmux zhipu-coding-plan"
).split()
# The wildcard stays at the end: one in the middle would also block harmless commands.
BLOCKED_COMMANDS = ("git push*", "git reset --hard*", "git reset HEAD --hard*", "rm -rf /*", "sudo *")
# Saved sets of roles, and the set a new session starts with: they would replace modelRoles.
PRESETS = ("modelPresets", "modelPreset")

KEYS = Keys(
    models=frozenset(
        (
            "model",
            "modelRoles",
            "agentModelOverrides",
            "compactionModel",
            "enabledModels",
            "fallbackChains",
            "llmModel",
            "modelPresets",
        )
    ),
    addresses=frozenset(("baseUrl", "llmBaseUrl", "embeddingApiUrl", "remoteEndpoint", "endpoint")),
    skip=frozenset(("mcp", "mcpServers", "images")),
)


def build(cfg: Config, home: Path) -> list[Change]:
    """Both files; settings that have nothing to do with models are kept."""
    folder = home / ".omp" / "agent"
    return [_models_yml(cfg, read_yaml(folder / "models.yml")), _config_yml(cfg, read_yaml(folder / "config.yml"))]


def _models_yml(cfg: Config, source: Source) -> Change:
    gone = ["providers.%s" % name for name in section(source, "providers", dict) if name != PROVIDER]
    data = {**source.data, "providers": {PROVIDER: _provider(cfg)}}
    return file_change(TOOL, source, data, miniyaml.dumps, removed_note(source.path, gone))


def _provider(cfg: Config) -> dict[str, Any]:
    return {
        "baseUrl": relay_url(TOOL),
        "apiKey": LOCAL_KEY,
        "api": "openai-completions",
        "type": "litellm",  # any explicit type stops the requests that guess the kind of server
        "compat": {
            "maxTokensField": "max_tokens",
            "supportsDeveloperRole": False,
            "supportsReasoningEffort": False,
            "supportsStore": False,
        },
        "models": [
            {
                "id": model.name,
                "name": model.name,
                "reasoning": False,  # stops the test questions about thinking at start
                "input": ["text", "image"],
                "contextWindow": model.context,
                "maxTokens": model.output,
                "compactionModel": role_model("quick"),
            }
            for model in relay_models(cfg)
        ],
    }


def _config_yml(cfg: Config, source: Source) -> Change:
    old = copy.deepcopy(source.data)
    gone = [name for name in PRESETS if old.pop(name, None) is not None]
    disabled = section(source, "disabledProviders", list)
    patterns = section(source, "bash", dict).get("patterns")
    ours = [{"match": command, "approval": "deny"} for command in BLOCKED_COMMANDS]
    own = [rule for rule in patterns if rule not in ours] if isinstance(patterns, list) else []
    managed = {
        "modelRoles": {name: role_model(role) for name, role in MODEL_ROLES.items()},
        "enabledModels": [PROVIDER + "/*"],
        "disabledProviders": DISABLED_PROVIDERS
        + [name for name in disabled if name not in (*DISABLED_PROVIDERS, PROVIDER)],
        "models": {**section(source, "models", dict), "offline": True},
        "task": {
            **section(source, "task", dict),
            # The bundled reviewer follows the slow role (lead) without this line.
            "agentModelOverrides": {"reviewer": role_model("review")},
        },
        "startup": {**section(source, "startup", dict), "checkUpdate": False, "setupWizard": False},
        "marketplace": {**section(source, "marketplace", dict), "autoUpdate": "off"},
        "bash": {**section(source, "bash", dict), "patterns": ours + own},  # the first rule that matches wins
    }
    data, bypass = without_bypass(old | managed, KEYS, relay_for(cfg, TOOL))
    return file_change(TOOL, source, data, miniyaml.dumps, removed_note(source.path, gone + bypass))


def routes(cfg: Config, home: Path) -> list[Route]:
    """Every model and address in both files, and in project files that would override them."""
    folder = home / ".omp" / "agent"
    paths = (folder / "models.yml", folder / "config.yml")
    if not any(path.exists() for path in paths):
        return []
    found: list[Route] = []
    models, config = (installed_data(path, read_yaml, path.name, found) for path in paths)
    providers = models.get("providers", {})
    relay = relay_for(cfg, TOOL, [providers.get(PROVIDER)] if isinstance(providers, dict) else [], KEYS)
    found += provider_routes(providers, "providers", KEYS, relay)
    if isinstance(providers, dict):
        # A model may hand the shortening of long conversations to another one ("compactionModel").
        ours = find(providers.get(PROVIDER), KEYS, "providers.%s." % PROVIDER)
        found += [(item.name, relay.takes(item)) for item in ours if item.is_model]
    roles = config.get("modelRoles")
    if not isinstance(roles, dict) or "default" not in roles:
        found.append(("modelRoles.default", False))  # omp would pick a model by itself
    found += _model_routes(config, relay)
    for path in project_files(home, (".omp/config.yml",)):
        data = installed_data(path, read_yaml, str(path), found)
        found += [("%s (%s)" % (item, path), ok) for item, ok in _model_routes(data, relay)]
    return found


def _model_routes(data: dict[str, Any], relay: Relay) -> list[Route]:
    return [(item.name, relay.takes(item)) for item in find(data, KEYS)]
