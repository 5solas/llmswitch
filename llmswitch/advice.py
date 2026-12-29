"""Words for `llm check` and `llm models`: what a problem means and exactly what to type or change."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from llmswitch.config import HOST, ROLES, Config, ModelSpec, Provider, model_context, role_context
from llmswitch.contracts import Finding
from llmswitch.modelnames import closest

OK, WARN, FAIL, UNKNOWN = "정상", "주의", "실패", "확인 못 함"
SKIPPED = "설치 안 됨 (건너뜀)"  # a tool that is not on this PC; nothing is wrong
PLACEHOLDER = "CHANGE-ME"
LISTED_IDS = 10
SETX_LIMIT = 1024  # setx cuts a longer value and saves what is left
NEW_TERMINAL = "그다음 터미널(명령 창)을 모두 닫고 새 터미널을 여세요."
RESTART_RELAY = (
    "새 터미널에서 이 명령을 차례로 실행해 중계기를 다시 켜세요. 켜져 있던 중계기는 예전 값을 계속 씁니다:\n"
    "  llm stop\n  llm start"
)
NO_TOOLS = "도구(%s)를 하나도 찾지 못했습니다."
GET_TOOL = "쓰려는 도구를 먼저 설치하고, 터미널(명령 창)을 모두 닫고 새로 연 뒤 이 명령을 실행하세요:\n  llm install"
START_RELAY = "이 명령으로 중계기를 켜세요:\n  llm start"
START_AGAIN = "이 명령을 차례로 실행해 다시 켜세요:\n  llm stop\n  llm start"
_DELETE = "  powershell -Command \"[Environment]::SetEnvironmentVariable('%s', [NullString]::Value, '%s')\""
CHECK_AGAIN = "잠시 뒤 다시 확인하세요:\n  llm check"


def llm_command() -> str:
    """What to type for `llm` in this terminal. The launcher is there only after `llm install`."""
    own = Path(sys.prefix).resolve()  # `uv run` puts the llm of this program on PATH, for itself only
    folders = [Path(name) for name in os.environ.get("PATH", "").split(os.pathsep) if name]
    others = os.pathsep.join(str(folder) for folder in folders if not folder.resolve().is_relative_to(own))
    if others and shutil.which("llm", path=others):
        return "llm"
    return "uv run llm" if shutil.which("uv") else str(Path(".venv") / "Scripts" / "llm")


@dataclass(frozen=True)
class Result:
    """What was found about one model, provider or tool."""

    who: str
    status: str
    detail: str = ""
    fix: str = ""


def joined(title: str, results: Iterable[Result]) -> list[Finding]:
    """Findings in order; results that say the same become one finding that names all they are about."""
    names: dict[Result, list[str]] = {}
    for result in results:
        names.setdefault(replace(result, who=""), []).append(result.who)
    return [
        Finding(same.status, title + (": %s" % ", ".join(who) if any(who) else ""), same.detail, same.fix)
        for same, who in names.items()
    ]


def bare(name: str) -> str:
    """The name as typed in a table heading or a command: in quotes when it holds more than letters and digits."""
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else quoted(name)


def quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def some(names: list[str], count: int) -> str:
    more = " 외 %d개" % (len(names) - count) if len(names) > count else ""
    return ", ".join(names[:count]) + more


def line(cfg: Config, kind: str, name: str, text: str) -> str:
    """Which line to change in config.toml, and to what."""
    place = "%s의 [%s.%s] 묶음" % (cfg.path.name, kind, bare(name))
    return "%s에서 이 줄을 바꾸고 저장하세요(없으면 추가):\n  %s" % (place, text)


def set_key(name: str) -> str:
    """How to save a key in the environment variable ``name``."""
    text = '아래 명령에서 "여기에-키"를 서버 담당자에게 받은 키로 바꿔 실행하세요:\n  setx %s "여기에-키"\n%s'
    return text % (name, NEW_TERMINAL)


def replace_key(name: str) -> str:
    """``set_key`` for a key that was there before: a running relay holds on to the old one."""
    return paragraphs(set_key(name), RESTART_RELAY)


def forget(name: str) -> str:
    """How to delete an environment variable that may be saved for the user or for the whole computer."""
    return paragraphs(
        forget_user(name),
        "새 터미널에서도 llm check에 같은 문제가 나오면 PC 전체에 저장된 값입니다. " + _forget_machine_steps(name),
    )


def forget_user(name: str) -> str:
    """How to delete a variable of the user so that new terminals no longer have it.

    Not with reg.exe: it does not tell Windows, which then hands the old value to new terminals until the next
    sign-in. And not with $null, which newer PowerShell versions turn into an empty text.
    """
    return paragraphs(
        "다른 프로그램에서 쓰지 않는 값이면 이 명령으로 지우세요:", _DELETE % (name, "User"), NEW_TERMINAL
    )


def forget_machine(name: str) -> str:
    return (
        "PC 전체에 저장된 값은 관리자만 지울 수 있습니다. 다른 프로그램에서 쓰지 않는 값이면 "
        + _forget_machine_steps(name)
    )


def _forget_machine_steps(name: str) -> str:
    return paragraphs(
        "시작 단추를 오른쪽 클릭해 관리자용 터미널을 열고 이 명령을 실행한 뒤, 터미널을 모두 닫고 새로 여세요:",
        _DELETE % (name, "Machine"),
    )


def set_no_proxy(entries: Iterable[str]) -> str:
    """The command that makes calls to ``entries`` and to this computer go around the proxy."""
    value = ",".join(dict.fromkeys([*entries, HOST, "localhost"]))
    if len(value) <= SETX_LIMIT:
        return '이 명령을 실행하세요:\n  setx NO_PROXY "%s"' % value
    command = '  [Environment]::SetEnvironmentVariable("NO_PROXY", "%s", "User")' % value
    return "PowerShell 창에서 이 명령을 실행하세요:\n" + command


def fitting_presets(
    presets: Mapping[str, Mapping[str, str]], slow: Collection[str], failing: Collection[str]
) -> list[str]:
    """The presets without a failing model, and with a slow one at most in "review", which is worth the wait."""
    return [
        name
        for name, preset in presets.items()
        if not set(preset.values()).intersection(failing) and not slow_roles(preset, slow)
    ]


def slow_roles(roles: Mapping[str, str], slow: Collection[str]) -> list[str]:
    """The roles that a slow model holds up."""
    return [role for role in ROLES if role != "review" and roles[role] in slow]


def meanwhile(cfg: Config, model: str, slow: Collection[str], failing: Collection[str]) -> str:
    """Commands that move the work from ``model`` to models that neither are slow nor fail, or "".

    A role only gets a model that takes in what the tools were told for it, and that may stand in for others.
    """
    usual = cfg.presets[cfg.default_preset]
    if model in slow and not slow_roles(usual, [model]):
        return ""
    fitting = fitting_presets(cfg.presets, slow, failing)
    good = [name for name in cfg.fallback or cfg.models if name not in slow and name not in failing]
    if fitting:
        nearest = max(fitting, key=lambda name: sum(usual[role] == cfg.presets[name][role] for role in ROLES))
        commands = ["llm use %s" % bare(nearest)]
    else:
        commands = []
        for role in (role for role in ROLES if usual[role] == model and (role != "review" or model in failing)):
            fit = [
                name
                for name in good
                if cfg.models[name].may_have(role) and model_context(cfg, name) >= role_context(cfg, role)
            ]
            commands += ["llm set %s %s" % (role, bare(name)) for name in fit[:1]]
    if not commands:
        return ""
    return "그동안 다른 모델로 일하려면:\n" + "\n".join("  " + command for command in commands)


def short_roles(cfg: Config, roles: Mapping[str, str]) -> dict[str, str]:
    """For each role whose model takes in less than the tools were told for that role: what that means."""
    text = "%s 역할은 도구에 %d까지 받는다고 알려 두었는데, 지금 모델 %s은(는) %d까지만 받습니다. 그보다 긴 대화는 "
    others = "더 긴 입력을 받는 모델이 대신 답하고, 그런 모델이 없으면 오류가 납니다."
    ends = dict.fromkeys(ROLES, others) | {"review": "오류가 납니다. review는 다른 모델에 넘기지 않기 때문입니다."}
    lengths = {role: (role_context(cfg, role), model, model_context(cfg, model)) for role, model in roles.items()}
    return {
        role: text % (role, told, model, takes) + ends[role]
        for role, (told, model, takes) in lengths.items()
        if takes < told
    }


def paragraphs(*parts: str) -> str:
    return "\n".join(part for part in parts if part)


def has_placeholder(provider: Provider) -> bool:
    return PLACEHOLDER in (provider.base_url + provider.anthropic_url).upper()


def provider_placeholders(cfg: Config, provider: Provider) -> list[Result]:
    results = []
    for key, value in (("base_url", provider.base_url), ("anthropic_url", provider.anthropic_url)):
        if PLACEHOLDER in value.upper():
            detail = "%s에 아직 %s가 남아 있습니다." % (key, PLACEHOLDER)
            change = line(cfg, "providers", provider.name, '%s = "http://서버주소:8000/v1"' % key)
            results.append(Result(provider.name, FAIL, detail, "서버 담당자에게 주소를 물어보세요. " + change))
    return results


def sendable(key: str) -> str:
    """The key, or "" when it cannot be part of a request, such as a Korean placeholder."""
    return key if key.isascii() and key.isprintable() and " " not in key else ""


def key_state(cfg: Config, provider: Provider, key: str) -> Result:
    """Whether the provider's key is there. The value itself is never shown."""
    name = provider.api_key_env
    if not name:
        return Result(provider.name, OK, "키 없이 쓰는 서버로 설정되어 있습니다.")
    if sendable(key):
        return Result(provider.name, OK, "환경 변수 %s에 키가 있습니다." % name)
    if key:
        detail = "환경 변수 %s에 키로 쓸 수 없는 글자(한글이나 빈칸)가 들어 있습니다." % name
        return Result(provider.name, FAIL, detail, replace_key(name))
    keyless = "키가 필요 없는 서버라면 " + line(cfg, "providers", provider.name, 'api_key_env = ""')
    return Result(provider.name, FAIL, "환경 변수 %s에 키가 없습니다." % name, paragraphs(set_key(name), keyless))


def unknown_id(cfg: Config, spec: ModelSpec, offered: Collection[str]) -> Result:
    """``spec`` names a model that its server does not have."""
    similar = closest(spec.model_id, offered)
    if similar:
        fix = line(cfg, "models", spec.name, "model_id = %s" % quoted(similar[0]))
        if similar[0].casefold() != spec.model_id.casefold():
            warning = (
                "%s은(는) 이름만 비슷한 다른 모델입니다. 모델 변경 공지를 보거나 서버 담당자에게 물어, 이 모델로 바꾸는 "
                "것이 맞는지 먼저 확인하세요. 맞으면 "
            )
            fix = warning % similar[0] + fix
        if len(similar) > 1:
            fix = paragraphs(fix, "이름이 비슷한 또 다른 모델: %s" % ", ".join(similar[1:]))
    elif offered:
        fix = paragraphs(
            "비슷한 이름이 없습니다. 서버에 있는 모델 중에서 고르세요: %s" % some(sorted(offered), LISTED_IDS),
            line(cfg, "models", spec.name, 'model_id = "고른 이름"'),
        )
    else:
        fix = "서버에 켜져 있는 모델이 하나도 없습니다. 서버 담당자에게 알리세요. " + CHECK_AGAIN
    gone = {
        name for name, other in cfg.models.items() if other.provider == spec.provider and other.model_id not in offered
    }
    detail = "서버에 %s 모델이 없습니다." % spec.model_id
    return Result(spec.name, FAIL, detail, paragraphs(fix, meanwhile(cfg, spec.name, (), gone)))
