"""Reads config.toml, the one file a person edits."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from llmswitch import winenv
from llmswitch.errors import ConfigError
from llmswitch.tomltable import SINGULAR_PROVIDER, Table, read_toml, unreadable_value

COMPACT = "compact"  # shortens long conversations for the tools
ROLES = ("lead", "build", "quick", "review", COMPACT)
THINKING_LEVELS = ("off", "low", "medium", "high", "default")
THINKING_STYLES = ("effort", "template")
ANTHROPIC_MODES = ("auto", "native", "convert")
TOOLS = ("hermes", "omo", "opencode", "omp", "claude")
HOST = "127.0.0.1"
PORT = 8791
HOME_ENV = "LLMSWITCH_HOME"  # stands in for "~" (tests)
CONFIG_ENV = "LLMSWITCH_CONFIG"  # path of config.toml
MAX_PARALLEL = 512
DEFAULT_OUTPUT = 16384  # tokens of one answer, the thinking included
QUICK_ONLY = "%s 모델은 번역과 빠른 일(quick)에만 쓸 수 있습니다. 이 역할에는 다른 모델을 고르세요."
LONG_OUTPUT = 65536  # room for a long file and the thinking before it, where the context allows it
MAX_TOKENS = 100_000_000  # far above every model; a longer number is a slip that could not even be shown

# The keys each table may hold. Any other key is reported, so a typo is never silently ignored.
_TOP_KEYS = ("provider", "providers", "models", "presets", "routing", "limits", "translation")
_PROVIDER_KEYS = ("base_url", "anthropic_url", "api_key_env", "anthropic")
_MODEL_KEYS = (
    "model_id",
    "thinking",
    "context",
    "translate",
    "provider",
    "output",
    "thinking_style",
    "parallel",
    "sampling",
)
_ROUTING_KEYS = ("default_preset", "fallback", "first_output_timeout_s", "total_wait_s")
_LIMITS_KEYS = ("parallel", "lead_extra")
_TRANSLATION_KEYS = ("translator", "answer_korean")
# Upper case only: most real keys contain lower case letters or "-", so a key pasted here is caught.
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")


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
    output: int = DEFAULT_OUTPUT
    thinking: str = "default"
    thinking_style: str = "effort"
    translate: bool = False
    parallel: int = 24
    sampling: dict[str, Any] = field(default_factory=dict)

    @property
    def base_url(self) -> str:
        return self.provider.base_url

    def may_have(self, role: str) -> bool:
        """Gemma only translates and has "quick": it repeated a refused command without end when it had to edit files."""
        return role == "quick" or "gemma" not in self.model_id.lower()

    def api_key(self, env: Mapping[str, str] | None = None, stored: Callable[[str], str] | None = None) -> str:
        """The provider key, or "" when none is configured or found. Never log the result.

        Looks in the process environment, then in the environment saved in Windows (``stored``), because a relay
        started before the key was set does not have it. A given ``env`` is the only place unless ``stored`` is
        given too.
        """
        name = self.provider.api_key_env
        if not name:
            return ""
        if env is None:
            env = os.environ
            stored = stored or winenv.stored_env
        return env.get(name, "").strip() or (stored(name).strip() if stored else "")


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
    path = Path(path)
    try:
        return _load(path)
    except ValueError, OverflowError, RecursionError:  # whatever a strange value breaks, the relay has to go on
        raise unreadable_value(path) from None


def _load(path: Path) -> Config:
    problems: list[str] = []
    root = Table(read_toml(path), "", _TOP_KEYS, problems)
    limits = root.table("limits", _LIMITS_KEYS)
    parallel = limits.integer("parallel", 24, 1, MAX_PARALLEL)
    lead_extra = limits.integer("lead_extra", 2, 0, MAX_PARALLEL)

    singular = root.data.get("provider")
    if isinstance(singular, dict):
        # Read as it was meant, so that nothing else in the file looks wrong because of it.
        root.problem("provider", SINGULAR_PROVIDER)
        plural = root.data.get("providers")
        root.data = {**root.data, "providers": {**singular, **(plural if isinstance(plural, dict) else {})}}
    providers = {name: _provider(name, table) for name, table in root.named_tables("providers", _PROVIDER_KEYS).items()}
    default_provider = "" if isinstance(singular, dict) else root.choice("provider", providers)
    models = {
        name: _model(name, table, providers, default_provider, parallel)
        for name, table in root.named_tables("models", _MODEL_KEYS).items()
    }
    for name in models:
        if name in ROLES:
            root.problem(
                "models.%s" % name,
                "역할 이름(%s)은 모델 이름으로 쓸 수 없습니다. 다른 이름으로 바꾸세요." % ", ".join(ROLES),
            )
    presets = {name: _preset(table, models) for name, table in root.named_tables("presets", ROLES).items()}
    routing = root.table("routing", _ROUTING_KEYS)
    default_preset = routing.choice("default_preset", presets)
    fallback = routing.choices("fallback", sorted(models))
    first_output_timeout_s = routing.seconds("first_output_timeout_s", 75)
    total_wait_s = routing.seconds("total_wait_s", 240)

    section = root.table("translation", _TRANSLATION_KEYS)
    translation = TranslationConfig(
        translator=section.choice("translator", sorted(models), "gemma"),
        answer_korean=section.flag("answer_korean", True),
    )
    if translation.translator in models and models[translation.translator].translate:
        root.problem(
            "models.%s.translate" % translation.translator,
            "번역을 맡은 모델(translation.translator)에는 쓸 수 없습니다. 이 줄을 지우거나 false로 바꾸세요.",
        )
    _check_context(root, models, presets)
    if problems:
        raise ConfigError(problems)
    return Config(
        path=path,
        models=models,
        presets=presets,
        default_preset=default_preset,
        fallback=fallback,
        first_output_timeout_s=first_output_timeout_s,
        total_wait_s=total_wait_s,
        parallel=parallel,
        lead_extra=lead_extra,
        translation=translation,
    )


# Hermes refuses to start when it is told less (agent/agent_init.py _enforce_minimum_context, read in its source;
# no exception for provider "custom").
HERMES_MINIMUM_CONTEXT = 64_000


def role_models(cfg: Config, role: str) -> list[ModelSpec]:
    """The models that the presets give to ``role``."""
    return [cfg.models[name] for name in dict.fromkeys(preset[role] for preset in cfg.presets.values())]


def role_mates(cfg: Config, name: str) -> list[ModelSpec]:
    """The model itself and those that share a role with it: the tools are told one length for all of them."""
    names = dict.fromkeys([name])
    for role in ROLES:
        shared = [spec.name for spec in role_models(cfg, role)]
        if name in shared:
            names |= dict.fromkeys(shared)
    return [cfg.models[mate] for mate in names]


def fitting_output(context: int) -> int:
    """The longest answer that leaves the tools enough of ``context``.

    omo is the strictest: it wants room for an answer, its own instructions and those of the project (30 KB were
    tried) before the point where it shortens a conversation.
    """
    return max(DEFAULT_OUTPUT, context // 6)


def role_context(cfg: Config, role: str) -> int:
    """Context length told to the tools for ``role``: safe whichever preset is used."""
    return _shared_context(role_models(cfg, role))


def model_context(cfg: Config, name: str) -> int:
    """Context length told to the tools for a model they call by its own name."""
    return _shared_context([cfg.models[name]])


def _shared_context(models: Iterable[ModelSpec]) -> int:
    """The smallest context minus the largest answer, and 5 % less because models count tokens differently."""
    models = list(models)
    return (min(spec.context for spec in models) - max(spec.output for spec in models)) * 95 // 100


def context_for(advertised: int, output: int) -> int:
    """The smallest context for which tools are told at least ``advertised``, with this longest answer."""
    return output + -(-advertised * 100 // 95)


def _preset(table: Table, models: Mapping[str, ModelSpec]) -> dict[str, str]:
    """The model of every role. Files from before the role "compact" do not name it; "lead" has the longest work."""
    preset = {role: table.choice(role, sorted(models)) for role in ROLES if role != COMPACT or role in table.data}
    for role, name in preset.items():
        if name in models and not models[name].may_have(role):
            table.problem(role, QUICK_ONLY % name)
    return {**preset, COMPACT: preset.get(COMPACT, preset["lead"])}


def _provider(name: str, table: Table) -> Provider:
    base_url = table.address("base_url", required=True)
    # Claude Code's address is derived from base_url by its /v1 ending, unless it is written separately.
    if base_url and not table.data.get("anthropic_url") and not urlsplit(base_url).path.endswith("/v1"):
        table.problem("base_url", '주소가 /v1로 끝나야 합니다. 예: "http://서버주소:8000/v1"')
    api_key_env = table.data.get("api_key_env", "")
    if not isinstance(api_key_env, str) or (api_key_env and not _ENV_NAME_RE.fullmatch(api_key_env)):
        table.problem(
            "api_key_env",
            "키가 아니라 키를 넣어 둔 환경 변수의 이름을 적으세요. 영어 대문자, 숫자, 밑줄(_)만 씁니다. "
            '예: "LLMSWITCH_COMPANY_KEY"',
        )
        api_key_env = ""
    return Provider(
        name=name,
        base_url=base_url,
        api_key_env=api_key_env,
        anthropic=table.choice("anthropic", ANTHROPIC_MODES, "auto"),
        anthropic_url=table.address("anthropic_url", required=False),
    )


def _model(
    name: str, table: Table, providers: Mapping[str, Provider], default_provider: str, parallel: int
) -> ModelSpec:
    provider = default_provider
    if "provider" in table.data:
        provider = table.choice("provider", providers)
    sampling = table.data.get("sampling", {})
    if not isinstance(sampling, dict):
        table.problem("sampling", "{ temperature = 0.6, top_p = 0.95 } 모양으로 적으세요.")
        sampling = {}
    try:
        json.dumps(sampling, allow_nan=False)
    except TypeError, ValueError:  # a date, nan, inf or thousands of digits: the relay could not send it to the model
        table.problem(
            "sampling", "숫자, 글자, true/false만 쓸 수 있습니다. 날짜, nan, inf나 지나치게 긴 숫자는 쓸 수 없습니다."
        )
        sampling = {}
    return ModelSpec(
        name=name,
        provider=providers.get(provider) or Provider(provider, ""),  # the latter only next to a reported problem
        model_id=table.text("model_id", '서버가 쓰는 모델 이름을 적으세요. 예: "google/gemma-4-26B-A4B-it"'),
        thinking=table.choice("thinking", THINKING_LEVELS, "default"),
        context=table.integer("context", 262144, 1, MAX_TOKENS),
        translate=table.flag("translate", False),
        output=table.integer("output", DEFAULT_OUTPUT, 1, MAX_TOKENS),
        thinking_style=table.choice("thinking_style", THINKING_STYLES, "effort"),
        parallel=table.integer("parallel", parallel, 1, MAX_PARALLEL),
        sampling=sampling,
    )


def _check_context(root: Table, models: Mapping[str, ModelSpec], presets: Mapping[str, Mapping[str, str]]) -> None:
    """Every model alone, and the models that share a role, must leave room for a question."""
    groups = [[spec] for spec in models.values()]
    groups += [[models[name] for preset in presets.values() if (name := preset[role]) in models] for role in ROLES]
    reported = set[str]()
    for group in groups:
        if not group or _shared_context(group) > 0:
            continue
        smallest = min(group, key=lambda spec: spec.context)
        longest = max(group, key=lambda spec: spec.output)
        if smallest.name in reported:
            continue
        reported.add(smallest.name)
        root.problem(
            "models.%s.context" % smallest.name,
            "가장 긴 답변 길이인 models.%s.output(%d)보다 커야 합니다. 이 값을 늘리거나 output을 줄이세요."
            % (longest.name, longest.output),
        )
