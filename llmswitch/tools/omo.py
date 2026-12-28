"""Settings of omo: ~/.omo/agent/models.json, ~/.omo/agent/settings.json and ~/.omo/omo.jsonc."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from llmswitch.config import COMPACT, Config, role_context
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
    is_clear_key,
    project_files,
    project_folders,
    provider_routes,
    relay_for,
    relay_models,
    removed_note,
    role_model,
    without_bypass,
)
from llmswitch.tools.settingsfile import Source, file_change, installed_data, read_json, section

TOOL = "omo"
CONCURRENCY = 24
SCHEMA = "https://raw.githubusercontent.com/code-yeongyu/oh-my-openagent/dev/assets/omo.schema.json"
# Changes that omo makes to the file itself unless they are listed. All are about the sections replaced here.
MIGRATIONS = (
    "2026-08-reasoning-unification",
    "2026-09-opencode-routing-notice",
    "2026-12-category-deep-merge",
    "2026-12-deepinfra-catalog-refresh",
)

# An agent or category without a usable model fails, so every built-in one is listed.
AGENTS = {
    "explore": "quick",
    "librarian": "quick",
    "plan-consultant": "lead",
    "plan-reviewer": "review",
    "omo-native-code-reviewer": "review",
    "omo-native-gate-reviewer": "review",
    "omo-native-qa-executor": "build",
}
CATEGORIES = {
    "architect": "lead",
    "ultrabrain": "lead",
    "deep": "lead",
    "deep-high": "lead",  # this and "deep-low" became "deep" in omo 5.1; older versions need them
    "artistry": "lead",
    "quick": "quick",
    "writing": "quick",
    "git": "quick",
    "deep-low": "build",
    "unspecified-low": "build",
    "unspecified-high": "build",
    "visual-engineering": "build",
}
# Replaced as a whole. The same names inside "[native]", "profiles.x" and so on would win over them.
SECTIONS = ("model_profile", "model_profiles", "models", "agents", "categories", "task")
# omo hands at most 60 % of the compaction model's length to it and silently drops what is older. The newest 20,000
# tokens are kept out of that, so nothing is lost by starting a little less than that above the 60 %.
COMPACTION_SHARE = 60
KEPT_BACK = 19_500
# omo does not start with a model that leaves no room for one answer and this much before the shortening: its own
# instructions and tools, those of the project, and a margin.
ROOM_TO_START = 64_000
SUMMARY_WAIT_MS = 1_800_000  # the longest omo ever waits; usually 2 ms for each token, too short for a busy server
# In settings.json; the model is a bare name there.
DEFAULTS = ("defaultProvider", "defaultModel")

KEYS = Keys(
    models=frozenset(
        ("model", "models", "fallback_models", "favoriteModels", "enabledModels", "recommendedModels", "fallbackChains")
    ),
    addresses=frozenset(("baseUrl",)),
    skip=frozenset(("mcp", "mcpServers")),
)


def build(cfg: Config, home: Path) -> list[Change]:
    """The three files with the managed parts replaced and everything else kept."""
    return [
        _models_json(cfg, read_json(home / ".omo" / "agent" / "models.json")),
        _settings_json(cfg, read_json(_settings_path(home))),
        _omo_jsonc(cfg, home),
    ]


def _models_json(cfg: Config, source: Source) -> Change:
    old = section(source, "providers", dict)
    providers: dict[str, Any] = {}
    secrets: list[str] = []
    for name, entry in old.items():
        if name != PROVIDER:
            kept = entry if isinstance(entry, dict) else {}
            providers[name] = {**_without_secrets(kept, "providers.%s." % name, secrets), "disabled": True}
    # omo knows DeepInfra by itself and would offer it as soon as its key is in the environment.
    providers.setdefault("deepinfra", {"disabled": True})
    providers = {PROVIDER: _provider(cfg), **providers}
    notes = []
    if secrets:
        notes.append("%s: 파일에 그대로 적혀 있던 키를 지웁니다: %s" % (source.path.name, ", ".join(secrets)))
    return file_change(TOOL, source, {**source.data, "providers": providers}, jsonc.dumps, notes)


def _without_secrets(entry: Any, prefix: str, removed: list[str]) -> Any:
    """A disabled provider needs neither its key nor its headers, which may hold one."""
    if isinstance(entry, list):
        return [_without_secrets(item, "%s%d." % (prefix, index), removed) for index, item in enumerate(entry)]
    if not isinstance(entry, dict):
        return entry
    kept = {}
    for key, value in entry.items():
        if key == "headers" or is_clear_key(key, value):
            removed.append(prefix + str(key))
        else:
            kept[key] = _without_secrets(value, "%s%s." % (prefix, key), removed)
    return kept


def _provider(cfg: Config) -> dict[str, Any]:
    return {
        "name": PROVIDER,
        "baseUrl": relay_url(TOOL),
        "api": "openai-completions",
        "apiKey": LOCAL_KEY,
        "compat": {"supportsDeveloperRole": False, "supportsReasoningEffort": False, "maxTokensField": "max_tokens"},
        "models": [
            {
                "id": model.name,
                "reasoning": False,
                "input": ["text", "image"],
                "contextWindow": model.context,
                "maxTokens": model.output,
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            }
            for model in relay_models(cfg)
        ],
    }


def _settings_json(cfg: Config, source: Source) -> Change:
    managed = {"compaction": _compaction(cfg, section(source, "compaction", dict))}
    data, removed = without_bypass(source.data | managed, KEYS, relay_for(cfg, TOOL))
    # omo wants the bare id here; "llmswitch/build" would silently select the first model of the list.
    data |= {"defaultProvider": PROVIDER, "defaultModel": "build", "defaultThinkingLevel": "off"}
    return file_change(TOOL, source, data, jsonc.dumps, removed_note(source.path, removed))


def _compaction(cfg: Config, old: dict[str, Any]) -> dict[str, Any]:
    """Shortening of long conversations: by ``compact``, and early enough for what it is sent."""
    overrides = {name: value for name, value in _dict(old.get("modelOverrides")).items() if not _is_ours(name)}
    lossless = role_context(cfg, COMPACT) * COMPACTION_SHARE // 100 + KEPT_BACK
    for model in relay_models(cfg):
        start = max(lossless, model.output + ROOM_TO_START)
        usual = model.context * (80 if model.context > 512_000 else 70) // 100
        if start < usual:
            overrides[role_model(model.name)] = {"reserveTokens": model.context - start}
    ours = {"model": role_model(COMPACT), "summarizationMaxDurationMs": SUMMARY_WAIT_MS}
    return {**old, **ours, "modelOverrides": overrides}


def _is_ours(name: str) -> bool:
    return name.startswith(PROVIDER + "/")


def _omo_jsonc(cfg: Config, home: Path) -> Change:
    path = home / ".omo" / "omo.jsonc"
    source = read_json(_user_path(home))
    categories: dict[str, dict[str, Any]] = {name: {"models": [role_model(role)]} for name, role in CATEGORIES.items()}
    categories["git"]["description"] = "Git commit messages and PR summaries"  # not built in, so it needs one
    managed: dict[str, Any] = {
        "model_profile": PROVIDER,
        "model_profiles": {PROVIDER: {"models": [role_model("build")]}},
        "agents": {name: {"models": [role_model(role)]} for name, role in AGENTS.items()},
        "categories": categories,
        "task": {
            "default_concurrency": CONCURRENCY,
            "global_concurrency": CONCURRENCY,
            "provider_concurrency": {PROVIDER: CONCURRENCY},
        },
    }

    old = copy.deepcopy(source.data)
    replaced = [name for name in SECTIONS if name in old and old[name] != managed.get(name)]
    old.pop("models", None)  # aliases of the old models; nothing refers to them any more
    removed: list[str] = []
    for name, scope in _scopes(old):
        for key in SECTIONS:
            if key in scope:
                del scope[key]
                removed.append(name + key)
    opencode = old.get("[opencode]")
    if isinstance(opencode, dict) and "background_task" in opencode:
        opencode["background_task"] = {
            "defaultConcurrency": CONCURRENCY,
            "providerConcurrency": {PROVIDER: CONCURRENCY},
        }
    # The managed keys stand in for the old ones before the search, so only what is kept gets examined.
    data, bypass = without_bypass(old | managed, KEYS, relay_for(cfg, TOOL))
    data.setdefault("$schema", SCHEMA)
    done = section(source, "_migrations", list)
    data["_migrations"] = done + [name for name in MIGRATIONS if name not in done]

    notes = removed_note(path, removed + bypass)
    if replaced:
        notes.append(
            "%s: %s 항목을 통째로 바꿉니다. 직접 적은 세부 설정도 사라지며 원본은 백업에 남습니다."
            % (path.name, ", ".join(replaced))
        )
    if source.path != path:
        notes.append("omo.json의 내용을 이어받아 omo.jsonc를 새로 만듭니다. omo는 이제 omo.jsonc만 읽습니다.")
        source = replace(source, path=path)
    return file_change(TOOL, source, data, jsonc.dumps, notes)


def _scopes(data: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """The parts that may repeat every root key: "[native]" and the like, and the entries of "profiles"."""
    for key, value in data.items():
        if key.startswith("[") and isinstance(value, dict):
            yield key + ".", value
    profiles = data.get("profiles")
    for key, value in profiles.items() if isinstance(profiles, dict) else ():
        if isinstance(value, dict):
            yield "profiles.%s." % key, value


def _existing(*paths: Path, default: Path) -> Path:
    """omo reads only the first of these that exists."""
    return next((path for path in paths if path.exists()), default)


def _settings_path(home: Path) -> Path:
    agent = home / ".omo" / "agent"
    return _existing(agent / "settings.jsonc", default=agent / "settings.json")


def _user_path(home: Path) -> Path:
    folder = home / ".omo"
    return _existing(folder / "omo.jsonc", folder / "omo.json", default=folder / "omo.jsonc")


def routes(cfg: Config, home: Path) -> list[Route]:
    """Every model and address in the installed files, and in project files that would override them."""
    paths = (home / ".omo" / "agent" / "models.json", _settings_path(home), _user_path(home))
    if not any(path.exists() for path in paths):
        return []
    found: list[Route] = []
    models, settings, user = (installed_data(path, read_json, path.name, found) for path in paths)

    providers = models.get("providers", {})
    relay = relay_for(cfg, TOOL, [_dict(providers).get(PROVIDER)], KEYS)
    found += provider_routes(providers, "providers", KEYS, relay)
    found += [(key, _default_ok(key, settings.get(key), relay)) for key in DEFAULTS]
    found += _model_routes(settings, relay)
    path = _project_settings_path(home)
    if path:
        data = installed_data(path, read_json, str(path), found)
        project = [(key, _default_ok(key, data[key], relay)) for key in DEFAULTS if key in data]
        found += _in_file(path, project + _model_routes(data, relay))

    profiles = _dict(user.get("model_profiles"))
    # Without this setting omo picks a model by itself as soon as it finds another provider it can use.
    found.append(("model_profile", _profile_ok(user.get("model_profile"), profiles, relay)))
    found += _scoped_routes(user, profiles, relay)
    for path in project_files(home, (".omo/omo.jsonc", ".omo/omo.json")):
        data = installed_data(path, read_json, str(path), found)
        known = profiles | _dict(data.get("model_profiles"))
        project = _scoped_routes(data, known, relay)
        if "model_profile" in data:
            project.insert(0, ("model_profile", _profile_ok(data["model_profile"], known, relay)))
        found += _in_file(path, project)
    return found


def _project_settings_path(home: Path) -> Path | None:
    """omo merges one project file over the user's settings. It looks only in the nearest real ".omo" folder."""
    for folder in project_folders(home):
        own = folder / ".omo"
        if own.is_dir() and not own.is_symlink() and not own.is_junction():
            return next((path for path in (own / "settings.jsonc", own / "settings.json") if path.exists()), None)
    return None


def _in_file(path: Path, routes: list[Route]) -> list[Route]:
    return [("%s (%s)" % (item, path), ok) for item, ok in routes]


def _default_ok(key: str, value: Any, relay: Relay) -> bool:
    return relay.reached and (value == PROVIDER if key == "defaultProvider" else value in list(relay.names))


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _model_routes(data: dict[str, Any], relay: Relay) -> list[Route]:
    return [(found.name, relay.takes(found)) for found in find(data, KEYS)]


def _scoped_routes(data: dict[str, Any], profiles: dict[str, Any], relay: Relay) -> list[Route]:
    chosen = [
        (name + "model_profile", _profile_ok(scope["model_profile"], profiles, relay))
        for name, scope in _scopes(data)
        if "model_profile" in scope
    ]
    return _model_routes(data, relay) + chosen


def _profile_ok(name: Any, profiles: dict[str, Any], relay: Relay) -> bool:
    """A profile counts only when it is written out here; the built-in ones use other providers."""
    models = _model_routes(_dict(profiles.get(name)), relay) if isinstance(name, str) else []
    return bool(models) and all(ok for _, ok in models)
