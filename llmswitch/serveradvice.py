"""Words for a model server that cannot be used, or refuses one model: whose fault it may be and what to do."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import replace
from urllib.parse import urlsplit

from llmswitch.advice import (
    CHECK_AGAIN,
    FAIL,
    NEW_TERMINAL,
    RESTART_RELAY,
    Result,
    bare,
    forget,
    line,
    paragraphs,
    replace_key,
    set_key,
    set_no_proxy,
)
from llmswitch.config import Config, ModelSpec, Provider
from llmswitch.network import unsaved_proxies
from llmswitch.probe import Chat, ModelList

NO_CREDIT = (
    "서버 계정의 잔액이 부족하거나 결제에 문제가 있습니다.",
    "기다려도 풀리지 않습니다. 모델 서버 웹사이트에 로그인해 잔액과 결제 수단을 확인하거나, 계정 담당자에게 알리세요.",
)
_WAY = ("connect", "timeout", "format")  # a proxy can cause these, also with a page of its own
_WAY_STATUS = (403, 502, 503, 504)
_PROXY_COMMAND = '  setx %s "http://프록시주소:포트"'


def server_trouble(
    cfg: Config, provider: Provider, found: ModelList, no_proxy: Iterable[str] = (), direct: Iterable[str] = ()
) -> Result:
    """Why the server of ``provider`` cannot be used. ``found`` has a problem.

    ``no_proxy`` is what NO_PROXY holds. ``direct`` are hosts that work without a proxy and must go on doing so.
    """
    entries = list(no_proxy)
    host = urlsplit(provider.base_url).hostname or ""
    if found.problem == "setting":
        return _unusable_setting(provider, found.setting, host, entries)
    if found.problem == "certificate":
        return _distrusted(provider, host)
    if found.problem == "proxy":
        return _refused_by_proxy(provider, found, host, entries)
    if found.setting and (found.problem in _WAY or found.status in _WAY_STATUS):
        detail = "%s: 요청이 프록시(%s)를 거쳤고 서버를 쓸 수 없었습니다. 서버가 아니라 프록시가 막았을 수 있습니다.%s"
        detail %= (provider.base_url, found.setting, _number(found.status))
        other = "회사 밖 서버이거나 그래도 같은 문제가 나오면:\n" + _without_proxy(cfg, provider, found).fix
        return Result(provider.name, FAIL, detail, paragraphs(_go_around(host, entries), other))
    trouble = _without_proxy(cfg, provider, found)
    missing = unsaved_proxies(provider.base_url) if found.problem in ("connect", "timeout") else []
    if not missing:
        return trouble
    detail = " Windows 설정에는 프록시가 있지만, 이 프로그램은 환경 변수에 저장된 프록시만 씁니다."
    fix = paragraphs(_use_windows_proxy(missing, [*entries, *direct]), "회사 안에 있는 서버라면 " + trouble.fix)
    return replace(trouble, detail=trouble.detail + detail, fix=fix)


def chat_trouble(cfg: Config, spec: ModelSpec, chat: Chat, no_proxy: Iterable[str] = ()) -> Result:
    """Why one model does not answer although its server can be used. Waiting is only advised when it can help."""
    if chat.problem in ("setting", "certificate", "proxy"):
        found = ModelList(chat.problem, chat.status, chat.setting)
        return replace(server_trouble(cfg, spec.provider, found, no_proxy), who=spec.name)
    refused = "서버가 요청을 거절했습니다." + _number(chat.status)
    if chat.problem == "timeout":
        detail, fix = "모델이 제한 시간 안에 답을 시작하지 않았습니다.", CHECK_AGAIN
    elif chat.problem == "connect":
        detail, fix = "모델이 답하기 전에 연결이 끊겼습니다.", CHECK_AGAIN
    elif chat.status == 429 or chat.status >= 500:
        detail, fix = refused, CHECK_AGAIN
    elif chat.status in (401, 403):
        detail = "이 키로는 이 모델을 쓸 수 없습니다." + _number(chat.status)
        fix = _tell_admin("지금 쓰는 키로 %s 모델을 쓸 수 있게 권한을 켜 주세요. 지금은 오류 %d번이 납니다.")
        fix %= (spec.model_id, chat.status)
    elif chat.status == 402:
        detail, fix = NO_CREDIT[0] + _number(402), NO_CREDIT[1]
    elif chat.status == 404:
        change = line(cfg, "models", spec.name, 'model_id = "서버가 쓰는 모델 이름"')
        detail, fix = refused, "모델 이름이 맞는지 서버 담당자에게 물어보세요. " + change
    elif chat.problem == "http":
        fix = _tell_admin("%s 모델에 짧은 대화를 보내면 오류 %d번이 납니다. 서버 기록에서 이유를 확인해 주세요.")
        fix %= (spec.model_id, chat.status)
        if chat.status in (400, 422) and spec.sampling:
            place = (cfg.path.name, bare(spec.name), bare(spec.name))
            drop = "%s의 [models.%s] 묶음에서 sampling 줄(또는 [models.%s.sampling] 묶음)을 지우고 저장한 뒤 " % place
            drop += "다시 확인하세요. 서버가 받지 않는 값이 들어 있을 수 있습니다:\n  llm check"
            fix = paragraphs(drop, "그래도 같으면 " + fix)
        detail = refused
    else:
        detail = "모델이 빈 답을 보냈습니다."
        fix = _tell_admin("%s 모델에 짧은 대화를 보내면 빈 답이 옵니다. 이유를 확인해 주세요.") % spec.model_id
    return Result(spec.name, FAIL, detail, fix)


def _number(status: int) -> str:
    return " (오류 %d번)" % status if status else ""


def _tell_admin(sentence: str, who: str = "서버 담당자") -> str:
    return "%s에게 이 문장을 보내세요:\n  %s" % (who, sentence)


def _go_around(host: str, entries: list[str]) -> str:
    lead = "회사 안에 있는 서버라면 프록시를 거치지 않고 바로 연결해야 합니다. "
    return paragraphs(lead + set_no_proxy([*entries, host]), NEW_TERMINAL, RESTART_RELAY)


def _use_windows_proxy(missing: list[str], around: list[str]) -> str:
    return paragraphs(
        "회사 밖에 있는 서버라면 프록시를 환경 변수에 저장해야 합니다. Windows 설정 > 네트워크 및 인터넷 > 프록시에 있는 "
        "주소와 포트를 아래 명령에 넣어 실행하세요. 모르면 회사 네트워크 담당자에게 물어보세요:",
        *(_PROXY_COMMAND % name for name in missing),
        "프록시를 거치면 안 되는 주소도 함께 저장해야 합니다. " + set_no_proxy(around),
        "이 값들은 이 PC의 다른 프로그램에도 적용됩니다. 프록시를 거치면 안 되는 회사 서버가 더 있으면 그 주소를 "
        "NO_PROXY 값 끝에 쉼표로 이어 적으세요.",
        NEW_TERMINAL,
        RESTART_RELAY,
    )


def _refused_by_proxy(provider: Provider, found: ModelList, host: str, entries: list[str]) -> Result:
    reason = "로그인을 요구하며" if found.status == 407 else "서버로 가는 길을"
    detail = "%s: 서버까지 가지 못했습니다. 중간의 프록시가 %s 막았습니다.%s"
    detail %= (provider.base_url, reason, _number(found.status))
    sentence = "이 PC의 프로그램이 프록시를 거쳐 %s에 접속할 수 있게 해 주세요. 지금은 프록시가 막습니다.%s"
    ask = _tell_admin(sentence, "회사 네트워크 담당자") % (host, _number(found.status))
    if found.setting:
        ask = paragraphs(_go_around(host, entries), "회사 밖 서버이거나 그래도 같은 문제가 나오면 " + ask)
    return Result(provider.name, FAIL, detail, ask)


def _distrusted(provider: Provider, host: str) -> Result:
    detail = "%s: 서버의 보안 인증서를 확인할 수 없어 연결하지 않았습니다." % provider.base_url
    detail += " 회사가 직접 만든 인증서이면 브라우저에서는 열려도 이 프로그램에서는 막힙니다."
    sentence = (
        "Python 프로그램이 %s의 인증서를 믿지 못합니다. 인증서가 만료되지 않았는지 확인하고, 회사 인증서와 공개 인증서를 "
        "함께 담은 PEM 파일을 주세요."
    )
    fix = paragraphs(
        "PC의 날짜와 시간이 맞는지 먼저 보세요. 맞으면 " + _tell_admin(sentence % host),
        '파일을 받으면 아래 명령의 경로를 그 파일의 경로로 바꿔 실행하세요:\n  setx SSL_CERT_FILE "C:\\받은파일.pem"',
        NEW_TERMINAL,
        RESTART_RELAY,
    )
    return Result(provider.name, FAIL, detail, fix)


def _unusable_setting(provider: Provider, setting: str, host: str, entries: list[str]) -> Result:
    detail = "%s: 이 PC의 설정 때문에 연결을 시도하지 못했습니다. " % provider.base_url
    if setting.startswith("SSL_"):
        detail += "환경 변수 %s에 적힌 곳에서 인증서를 읽을 수 없습니다." % setting
        lead = '인증서 파일이 다른 곳에 있으면 그 경로로 바꿔 실행하세요:\n  setx %s "C:\\인증서.pem"' % setting
        fix = paragraphs(lead, NEW_TERMINAL, forget(setting))
    elif setting == "NO_PROXY":
        detail += "환경 변수 NO_PROXY에 읽을 수 없는 항목이 있습니다."
        fix = paragraphs("읽을 수 없는 항목을 뺀 값으로 바꿉니다. " + set_no_proxy(_readable(entries)), NEW_TERMINAL)
    else:
        detail += "환경 변수 %s에 적힌 프록시 주소를 쓸 수 없습니다. http://로 시작하는 주소만 됩니다(socks는 안 됨)."
        detail %= setting
        fix = paragraphs(
            "회사 네트워크 담당자에게 http://로 시작하는 프록시 주소를 물어보고, 그 주소로 바꿔 실행하세요:\n"
            + _PROXY_COMMAND % setting,
            NEW_TERMINAL,
            "프록시가 필요 없는 PC이고 " + forget(setting),
        )
    return Result(provider.name, FAIL, detail, paragraphs(fix, RESTART_RELAY))


def _readable(entries: list[str]) -> list[str]:
    """The entries of NO_PROXY that httpx understands; an IPv6 address must not be in brackets."""

    def readable(entry: str) -> bool:
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return bool(re.fullmatch(r"[\w.*-]+(:\d+)?", entry))
        return True

    return [entry for entry in (entry.strip("[]") for entry in entries) if readable(entry)]


def _without_proxy(cfg: Config, provider: Provider, found: ModelList) -> Result:
    """The trouble when nothing stands between this computer and the server."""
    number = _number(found.status)
    if found.status in (401, 403):
        detail = "서버에는 연결됐지만 키를 받아 주지 않습니다.%s" % number
        if provider.api_key_env:
            fix = "키가 틀렸거나 만료됐습니다. " + replace_key(provider.api_key_env)
        else:
            stem = re.sub(r"[^A-Z0-9]+", "_", provider.name.upper()).strip("_") or "SERVER"
            name = "LLMSWITCH_%s_KEY" % stem
            change = line(cfg, "providers", provider.name, 'api_key_env = "%s"' % name)
            fix = paragraphs("키가 필요한 서버입니다. " + change, set_key(name))
        return Result(provider.name, FAIL, detail, fix)
    if found.status == 402:
        return Result(provider.name, FAIL, NO_CREDIT[0] + number, NO_CREDIT[1])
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
