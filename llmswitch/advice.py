"""Words for `llm check` and `llm models`: what a problem means and exactly what to type or change."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace

from llmswitch.config import ROLES, Config, ModelSpec, Provider
from llmswitch.contracts import Finding
from llmswitch.modelnames import closest
from llmswitch.probe import ModelList

OK, WARN, FAIL, UNKNOWN = "정상", "주의", "실패", "확인 못 함"
PLACEHOLDER = "CHANGE-ME"
LISTED_IDS = 10
NEW_TERMINAL = "그다음 터미널(명령 창)을 모두 닫고 새 터미널을 여세요."
CHECK_AGAIN = "잠시 뒤 다시 확인하세요:\n  llm check"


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


def meanwhile(cfg: Config, model: str, bad: Collection[str]) -> str:
    """Commands that move the work from ``model`` to models outside ``bad``, or ""."""
    usual = cfg.presets[cfg.default_preset]
    fitting = [name for name, preset in cfg.presets.items() if not set(bad).intersection(preset.values())]
    good = [name for name in cfg.models if name not in bad]
    if fitting:
        nearest = max(fitting, key=lambda name: sum(usual[role] == cfg.presets[name][role] for role in ROLES))
        commands = ["llm use %s" % bare(nearest)]
    elif good:
        commands = ["llm set %s %s" % (role, bare(good[0])) for role in ROLES if usual[role] == model]
    else:
        commands = []
    if not commands:
        return ""
    return "그동안 다른 모델로 일하려면:\n" + "\n".join("  " + command for command in commands)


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
        return Result(provider.name, FAIL, detail, set_key(name))
    keyless = "키가 필요 없는 서버라면 " + line(cfg, "providers", provider.name, 'api_key_env = ""')
    return Result(provider.name, FAIL, "환경 변수 %s에 키가 없습니다." % name, paragraphs(set_key(name), keyless))


def server_trouble(cfg: Config, provider: Provider, found: ModelList) -> Result:
    """Why the server of ``provider`` cannot be used. ``found`` has a problem."""
    number = " (서버 오류 %d번)" % found.status if found.status else ""
    if found.status in (401, 403):
        detail = "서버에는 연결됐지만 키를 받아 주지 않습니다.%s" % number
        if provider.api_key_env:
            fix = "키가 틀렸거나 만료됐습니다. " + set_key(provider.api_key_env)
        else:
            stem = re.sub(r"[^A-Z0-9]+", "_", provider.name.upper()).strip("_") or "SERVER"
            name = "LLMSWITCH_%s_KEY" % stem
            change = line(cfg, "providers", provider.name, 'api_key_env = "%s"' % name)
            fix = paragraphs("키가 필요한 서버입니다. " + change, set_key(name))
        return Result(provider.name, FAIL, detail, fix)
    if found.status >= 500 or found.status == 429:
        detail = "서버가 지금 요청을 처리하지 못합니다.%s" % number
        return Result(provider.name, FAIL, detail, "계속되면 서버 담당자에게 알리세요. " + CHECK_AGAIN)
    change = line(cfg, "providers", provider.name, 'base_url = "http://서버주소:8000/v1"')
    if found.problem in ("connect", "timeout"):
        what = "연결할 수 없습니다" if found.problem == "connect" else "제한 시간 안에 답이 없습니다"
        fix = paragraphs(
            "회사 망(VPN)에 연결됐는지 먼저 보고, 주소가 맞는지 서버 담당자에게 확인하세요. 주소가 다르면 " + change,
            "이 명령으로 연결만 따로 시험할 수 있습니다:\n  curl.exe %s/models" % provider.base_url,
        )
        return Result(provider.name, FAIL, "%s: %s." % (provider.base_url, what), fix)
    detail = "%s: 이 주소에는 모델 서버가 없습니다.%s" % (provider.base_url, number)
    return Result(provider.name, FAIL, detail, "서버 주소를 /v1까지 정확히 적어야 합니다. " + change)


def unknown_id(cfg: Config, spec: ModelSpec, offered: Collection[str]) -> Result:
    """``spec`` names a model that its server does not have."""
    similar = closest(spec.model_id, offered)
    if similar:
        fix = line(cfg, "models", spec.name, "model_id = %s" % quoted(similar[0]))
        if len(similar) > 1:
            fix = paragraphs(fix, "비슷한 다른 이름: %s" % ", ".join(similar[1:]))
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
    return Result(spec.name, FAIL, detail, paragraphs(fix, meanwhile(cfg, spec.name, gone)))
