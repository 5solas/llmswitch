"""Hermes: model, subagents and auxiliary tasks through the relay, plus the skill for worker CLIs.

The keys were checked with Hermes 0.19.0, see docs/verified/hermes.md.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from llmswitch.config import COMPACT, HOME_ENV, ROLES, Config, role_context
from llmswitch.contracts import HermesSetting, RunCommand
from llmswitch.errors import InstallError
from llmswitch.install import files, hermesset, proc
from llmswitch.install.apply import KIND_FILE, KIND_HERMES, Change
from llmswitch.install.originals import recorded_path
from llmswitch.tools import relay_url
from llmswitch.tools.yamlscan import scalars

COMMAND = "hermes"  # proc.run starts the first one on PATH
SKILL = Path("skills") / "delegate-cli" / "SKILL.md"  # below the folder that holds config.yaml
ASSETS = Path(__file__).resolve().parent.parent / "assets" / "hermes"

AUXILIARY = {
    "vision": "build",
    "compression": COMPACT,
    "approval": "quick",
    "review": "review",
    "mcp": "quick",
    "title_generation": "quick",
    "memory_query_rewrite": "quick",
    "group_router": "quick",
}
CHILDREN = 12
COMPRESS_AT = 0.8  # of the length of lead; the gateway shortens conversations itself from 0.85
# model.key_env would name a key the relay does not need; this Hermes no longer uses the two tasks.
UNSET = ["model.key_env", "auxiliary.web_extract", "auxiliary.session_search"]
VISION_MARGIN_S = 20  # Hermes must wait longer than the relay tries, or it sends the image twice

NEW_SESSION = "이미 열려 있는 Hermes 대화는 예전 모델을 계속 씁니다. 설치한 뒤 새 대화를 시작하세요."
NOT_FOUND = "Hermes를 실행할 수 없어 Hermes 설정은 건너뜁니다. Hermes를 설치한 뒤 llm install을 다시 실행하세요."

# Parts of config.yaml that choose a model. Others, such as tts, also have a "provider" of their own.
MODEL_SECTIONS = (
    "model",
    "delegation",
    "auxiliary",
    "fallback_model",
    "fallback_providers",
    "providers",
    "custom_providers",
    "moa",
    "cron",
)
# The settings that follow config.toml; the others are always the same.
_FOLLOWING = (".context_length", ".context_window", ".threshold_tokens", ".timeout")
_ADDRESS_KEYS = ("base_url", "api_base", "api", "url")
_PROVIDER_KEYS = ("provider", "model_provider")
_ROUTE_KEYS = (*_ADDRESS_KEYS, *_PROVIDER_KEYS, "default", "model")
_NOT_A_MODEL = ("cron", "provider")  # names the scheduler
_URL_RE = re.compile(r"https?://[^\s,'\"\]}]+")


def build(cfg: Config, home: Path, run: RunCommand = proc.run) -> list[Change]:
    """The `hermes config` calls and the skill, or a note when Hermes is not installed."""
    config = _config_path(home, run)
    if config is None:
        missing = _default_folder(home) / "config.yaml"
        return [Change(tool="hermes", path=missing, kind=KIND_HERMES, keys=[], notes=[NOT_FOUND])]
    settings = _settings(cfg)
    return [
        Change(
            tool="hermes",
            path=config,
            kind=KIND_HERMES,
            keys=[setting.key for setting in settings] + UNSET,
            settings=settings,
            unset=list(UNSET),
            notes=[NEW_SESSION],
        ),
        Change(
            tool="hermes",
            path=config.parent / SKILL,
            kind=KIND_FILE,
            keys=["delegate-cli"],
            content=(ASSETS / "delegate-cli" / "SKILL.md").read_bytes(),
        ),
    ]


def write_settings(change: Change, run: RunCommand) -> None:
    """Run the calls in order, then read the values back. Raises naming what did not take or could not be read.

    Nothing Hermes prints is repeated: for a damaged file it quotes lines, which may hold keys.
    """
    env = _env(change.path.parent)
    for setting in change.settings:
        result = hermesset.apply_settings([setting], run, hermes_cmd=COMMAND, env=env)[0]
        if not result.ok:
            raise _refused(setting.key, result)
    for key in change.unset:
        result = hermesset.unset_keys([key], run, hermes_cmd=COMMAND, env=env)[0]
        if not result.ok and "not set" not in result.message:
            raise _refused(key, result)
    wrong, unread = _read_back(change.settings, run, env)
    problems = []
    if wrong:
        problems.append("Hermes에 저장했지만 값이 반영되지 않은 설정이 있습니다: %s" % ", ".join(wrong))
    if unread:
        problems.append(
            "Hermes에 저장한 값을 다시 읽지 못해 맞는지 확인하지 못했습니다(두 번 시도). 값이 틀렸다는 뜻은 아닙니다. "
            "다음 명령이 답하는지 확인한 뒤 llm install을 다시 실행하세요.\n%s"
            % "\n".join("  %s config get %s --json  (%s)" % (COMMAND, name, why) for name, why in unread.items())
        )
    if problems:
        raise InstallError("\n".join(problems))


def routes(cfg: Config, home: Path) -> list[tuple[str, bool]]:
    """Every address, provider and model name in config.yaml, and whether it leads to the relay."""
    values = _installed(home)
    if values is None:
        return []
    sections: dict[tuple[str, ...], dict[str, str]] = {}
    for path, value in values:
        if path[0] in MODEL_SECTIONS and path != _NOT_A_MODEL and value not in ("", "null", "~", "{}", "[]"):
            sections.setdefault(path[:-1], {})[path[-1]] = value
    main = sections.get(("model",), {})
    main_ok = _is_relay(main) and main.get("provider", "custom") == "custom"
    found = [] if main else [("model.base_url", False)]
    for parent, values in sections.items():
        for name, value in values.items():
            item = ".".join((*parent, name))
            if value[0] in "[{":  # written on one line
                if any(key in value for key in _ROUTE_KEYS):
                    addresses = _URL_RE.findall(value)
                    found.append((item, bool(addresses) and all(_same_address(url) for url in addresses)))
            elif not parent:  # `fallback_model: name`, without any address
                found.append((item, False))
            elif name in _ROUTE_KEYS:
                found.append((item, main_ok if parent == ("model",) else _leads_to_relay(values, main_ok)))
    return found


def has_other_numbers(cfg: Config, home: Path) -> bool:
    """Whether config.yaml has other lengths or times than config.toml asks for. Reads the file; starts no program."""
    installed = _installed(home)
    if installed is None:
        return False  # Hermes was removed: an install would not bring the file back
    values = {".".join(path): value for path, value in installed}
    numbers = [setting for setting in _settings(cfg) if setting.key.endswith(_FOLLOWING)]
    return any(values.get(setting.key) != str(setting.value) for setting in numbers)


def _installed(home: Path) -> list[tuple[tuple[str, ...], str]] | None:
    """What config.yaml holds, or None without the file."""
    try:
        recorded = recorded_path("hermes", "config.yaml")
    except InstallError:  # the record of the install cannot be read; Hermes is usually in its default folder
        recorded = None
    raw = files.read(recorded or _default_folder(home) / "config.yaml")
    return None if raw is None else list(scalars(raw.decode("utf-8-sig", errors="replace")))


def _settings(cfg: Config) -> list[HermesSetting]:
    """In the order that matters: a new provider can drop the address set before it."""
    url, context = relay_url("hermes"), role_context(cfg, "lead")
    pairs: list[tuple[str, Any]] = [
        ("model.provider", "custom"),
        ("model.base_url", url),
        ("model.default", "lead"),
        ("model.context_length", context),
        ("delegation.provider", "custom"),
        ("delegation.base_url", url),
        ("delegation.model", "build"),
        ("delegation.max_concurrent_children", CHILDREN),
    ]
    for task, role in AUXILIARY.items():
        prefix = "auxiliary.%s." % task
        pairs += [(prefix + "provider", "custom"), (prefix + "base_url", url), (prefix + "model", role)]
    pairs.append(("auxiliary.vision.timeout", int(cfg.total_wait_s) + VISION_MARGIN_S))
    # model.context_length covers only the main model.
    pairs += [("model_overrides.custom.%s.context_window" % role, role_context(cfg, role)) for role in ROLES]
    pairs += [
        ("auxiliary.compression.context_length", role_context(cfg, COMPACT)),
        ("compression.threshold", COMPRESS_AT),
        ("compression.threshold_tokens", context),  # some versions stop at 256,000 without it
    ]
    return [HermesSetting(key, value) for key, value in pairs]


def _default_folder(home: Path) -> Path:
    """Where Hermes keeps its settings unless it is told otherwise; never outside a replaced home."""
    env = {} if os.environ.get(HOME_ENV) else os.environ
    if env.get("HERMES_HOME", "").strip():
        return Path(os.path.expandvars(env["HERMES_HOME"])).expanduser()
    if os.name != "nt":
        return home / ".hermes"
    return Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local") / "hermes"


def _env(folder: Path) -> dict[str, str] | None:
    """With a replaced home, keeps every call inside it. Otherwise Hermes finds its folder itself."""
    return {"HERMES_HOME": str(folder)} if os.environ.get(HOME_ENV) else None


def _config_path(home: Path, run: RunCommand) -> Path | None:
    """The file `hermes config path` reports, or None when there is no Hermes to ask."""
    result = run([COMMAND, "config", "path"], timeout=60, env=_env(_default_folder(home)))
    if result.error:
        return None
    lines = result.stdout.split("\n") if result.ok else []
    answer = next((line.strip() for line in reversed(lines) if line.strip()), "")
    if not answer or not Path(answer).is_absolute():
        raise InstallError(
            "Hermes의 설정 파일 위치를 알아내지 못했습니다. 아무것도 바꾸지 않았습니다. "
            "다음 명령이 파일 위치를 보여 주는지 확인하세요.\n  hermes config path"
        )
    return Path(answer)


def _refused(key: str, result: hermesset.SetResult) -> InstallError:
    reason = "거절했습니다" if result.answered else "응답하지 않았습니다"
    return InstallError(
        "Hermes가 %s 설정을 바꾸는 명령을 %s. 원인을 보려면 hermes config check를 실행하세요." % (key, reason)
    )


def _read_back(
    settings: list[HermesSetting], run: RunCommand, env: dict[str, str] | None
) -> tuple[list[str], dict[str, str]]:
    """The keys whose value, as Hermes itself reads it, is not the one we set, and why a section could not be read."""
    sections: dict[str, Any] = {}
    unread: dict[str, str] = {}
    for name in dict.fromkeys(setting.key.split(".")[0] for setting in settings):
        sections[name], why = _section(name, run, env)
        if why:  # often only a slow start
            sections[name], why = _section(name, run, env)
        if why:
            unread[name] = why
    wrong = []
    for setting in settings:
        first, *rest = setting.key.split(".")
        node = sections[first]
        for part in rest:
            node = node.get(part) if isinstance(node, dict) else None
        if first not in unread and hermesset.format_value(node) != hermesset.format_value(setting.value):
            wrong.append(setting.key)
    return wrong, unread


def _section(name: str, run: RunCommand, env: dict[str, str] | None) -> tuple[Any, str]:
    """One top-level section, None when it is not set, and in Korean why the command gave no answer, or ""."""
    result = run([COMMAND, "config", "get", name, "--json"], timeout=30, env=env)
    if result.error:
        return None, "실행되지 않음"
    if result.timed_out:
        return None, "제한 시간 안에 답이 없음"
    if not result.ok:
        return None, "" if "not set" in result.stderr + result.stdout else "오류 번호 %s" % result.returncode
    try:
        return json.loads(result.stdout.strip().split("\n")[-1]), ""
    except ValueError:
        return None, "알아볼 수 없는 답"


def _leads_to_relay(values: dict[str, str], main_ok: bool) -> bool:
    """Whether a block with these values reaches the relay; without its own route it follows the main model."""
    if any(values.get(key) for key in _ADDRESS_KEYS):
        return _is_relay(values)
    return main_ok and all(values.get(key, "auto") in ("auto", "main") for key in _PROVIDER_KEYS)


def _is_relay(values: dict[str, str]) -> bool:
    addresses = [values[key] for key in _ADDRESS_KEYS if key in values]
    return bool(addresses) and all(_same_address(address) for address in addresses)


def _same_address(address: str) -> bool:
    return address.rstrip("/") == relay_url("hermes")
