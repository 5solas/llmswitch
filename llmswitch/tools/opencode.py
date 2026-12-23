"""Settings of opencode 2: opencode.json and opencode.jsonc in ~/.config/opencode.

opencode reads both files and adds them up, so old names have to leave both. Both get the policies: with a broken or
missing file opencode would otherwise send prompts to its own hosted models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from llmswitch.config import COMPACT, Config
from llmswitch.install import jsonc
from llmswitch.install.apply import Change
from llmswitch.tools import relay_url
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
from llmswitch.tools.settingsfile import Source, file_change, installed_data, read_json, section

TOOL = "opencode"
SCHEMA = "https://opencode.ai/config.json"
# Restart only when the status is not "stopped": the restart command would start a service that was not running.
SERVICE_STATUS = ("opencode", "service", "status")
SERVICE_RESTART = ("opencode", "service", "restart")

AGENTS: dict[str, dict[str, Any]] = {
    "build": {"model": role_model("build")},
    "general": {"model": role_model("build")},
    "plan": {"model": role_model("lead")},
    "explore": {"model": role_model("quick")},
    "title": {"model": role_model("quick")},
    "compaction": {"model": role_model(COMPACT)},
    "summary": {"model": role_model("quick")},
    "reviewer": {
        "model": role_model("review"),
        "mode": "subagent",
        "description": "Reviews code changes for defects. Does not edit files.",
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "subagent", "resource": "*", "effect": "deny"},
        ],
    },
}
BLOCKED_COMMANDS = (
    "git push *",
    "git reset --hard *",
    "git reset * --hard *",
    "rm -rf /",
    "rm -rf /*",
    "sudo *",
)
# The last policy that matches wins.
POLICIES: list[dict[str, str]] = [
    {"action": "provider.use", "resource": "*", "effect": "deny"},
    {"action": "provider.use", "resource": PROVIDER, "effect": "allow"},
    *({"action": "tool.use", "resource": "shell:" + command, "effect": "deny"} for command in BLOCKED_COMMANDS),
]
# Keys of opencode 1 that choose providers; opencode 2 still obeys them.
OLD_KEYS = ("provider", "small_model", "enabled_providers")

KEYS = Keys(
    models=frozenset(("model", "small_model")),
    addresses=frozenset(("baseURL", "api", "endpoint")),
    skip=frozenset(("mcp", "plugin", "plugins", "provider", "providers")),
)


def build(cfg: Config, home: Path) -> list[Change]:
    """opencode.json first: it already keeps other providers out while the main file is being replaced."""
    folder = home / ".config" / "opencode"
    extra, main = read_json(folder / "opencode.json"), read_json(folder / "opencode.jsonc")
    note = "opencode가 뒤에서 실행 중이면(`%s` 결과가 stopped가 아니면) 설치한 뒤 다시 시작해야 합니다: %s" % (
        " ".join(SERVICE_STATUS),
        " ".join(SERVICE_RESTART),
    )
    return [_change(cfg, extra, {}), _change(cfg, main, _managed(cfg, main), [note])]


def _managed(cfg: Config, main: Source) -> dict[str, Any]:
    agents = dict(section(main, "agents", dict))
    for name, wanted in AGENTS.items():
        old = agents.get(name)
        kept = {key: value for key, value in old.items() if key != "variant"} if isinstance(old, dict) else {}
        agents[name] = {**kept, **wanted}
    return {"model": role_model("build"), "providers": {PROVIDER: _provider(cfg)}, "agents": agents}


def _change(cfg: Config, source: Source, managed: dict[str, Any], notes: list[str] | None = None) -> Change:
    data = {"$schema": SCHEMA} | source.data
    gone = [name for name in (*OLD_KEYS, "model") if name in data and name not in managed]
    gone += ["providers.%s" % name for name in section(source, "providers", dict) if name != PROVIDER]
    for name in (*OLD_KEYS, "model", "providers"):
        if name not in managed:
            data.pop(name, None)
    data["policies"] = _policies(section(source, "policies", list))
    data, bypass = without_bypass(data | managed, KEYS, relay_for(cfg, TOOL))
    return file_change(TOOL, source, data, jsonc.dumps, removed_note(source.path, gone + bypass) + (notes or []))


def _policies(old: list[Any]) -> list[Any]:
    """Own rules of the user stay, except those about providers, and ours come last so that they win."""
    kept = [
        rule
        for rule in old
        if rule not in POLICIES and not (isinstance(rule, dict) and rule.get("action") == "provider.use")
    ]
    return kept + POLICIES


def _provider(cfg: Config) -> dict[str, Any]:
    return {
        "name": PROVIDER,
        "package": "@ai-sdk/openai-compatible",
        "settings": {"baseURL": relay_url(TOOL), "apiKey": LOCAL_KEY},
        "compatibility": {"maxTokensField": "max_tokens"},
        "models": {
            model.name: {
                "name": model.name,
                "capabilities": {
                    "tools": True,
                    "input": ["text", "image"],
                    "output": ["text"],
                    "reasoning": {"supported": False},
                },
                "limit": {"context": model.context, "output": model.output},
            }
            for model in relay_models(cfg)
        },
    }


def routes(cfg: Config, home: Path) -> list[Route]:
    """Every model and address in both installed files, leftovers of opencode 1 and project files included."""
    folder = home / ".config" / "opencode"
    paths = [path for path in (folder / "opencode.jsonc", folder / "opencode.json") if path.exists()]
    if not paths:
        return []
    labels = {path: "" if path.suffix == ".jsonc" else path.name for path in paths}
    names = ("opencode.jsonc", "opencode.json")
    variants = [(folder_name + name,) for folder_name in ("", ".opencode/") for name in names]
    for path in project_files(home, *variants, with_home=True):
        labels.setdefault(path, str(path))

    found: list[Route] = []
    files: dict[Path, dict[str, Any]] = {}
    for path, label in labels.items():
        files[path] = installed_data(path, read_json, label or path.name, found)
    sections = [data[key] for data in files.values() for key in ("provider", "providers") if key in data]
    ours = [entry[PROVIDER] for entry in sections if isinstance(entry, dict) and PROVIDER in entry]
    relay = relay_for(cfg, TOOL, ours, KEYS)
    for path, data in files.items():
        for item, ok in _file_routes(data, relay, installed=path in paths):
            found.append(("%s (%s)" % (item, labels[path]) if labels[path] else item, ok))
    return found


def _file_routes(data: dict[str, Any], relay: Relay, *, installed: bool) -> list[Route]:
    found: list[Route] = []
    for name in ("provider", "providers"):
        if name in data:
            found += provider_routes(data[name], name, KEYS, relay)
    if installed:
        found.append(("policies.provider.use", _only_relay(data.get("policies"))))
    return found + [(item.name, relay.takes(item)) for item in find(data, KEYS)]


def _only_relay(policies: Any) -> bool:
    """Whether the policies shut out every provider but the relay. A project file cannot undo them."""
    rules = [rule for rule in policies if isinstance(rule, dict)] if isinstance(policies, list) else []
    rules = [(rule.get("resource"), rule.get("effect")) for rule in rules if rule.get("action") == "provider.use"]
    if ("*", "deny") not in rules:
        return False
    after = rules[len(rules) - rules[::-1].index(("*", "deny")) :]
    return (PROVIDER, "allow") in after and all(rule == (PROVIDER, "allow") for rule in after)
