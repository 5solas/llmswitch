"""`llm check` and `llm models`: what is wrong with the setup, and how to repair it."""

from __future__ import annotations

import asyncio
import importlib
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from llmswitch import daemon, probe, winenv
from llmswitch.advice import (
    CHECK_AGAIN,
    FAIL,
    NEW_TERMINAL,
    OK,
    PLACEHOLDER,
    UNKNOWN,
    WARN,
    Result,
    bare,
    forget_machine,
    forget_user,
    has_placeholder,
    joined,
    key_state,
    line,
    meanwhile,
    paragraphs,
    provider_placeholders,
    quoted,
    sendable,
    set_no_proxy,
    some,
    unknown_id,
)
from llmswitch.config import HOST, PORT, ROLES, TOOLS, Config, ModelSpec, Provider, advertised_context, home_dir
from llmswitch.contracts import Finding
from llmswitch.daemon import RelayStatus
from llmswitch.errors import LlmSwitchError
from llmswitch.modelnames import resembling, short_name
from llmswitch.network import proxy_setting
from llmswitch.probe import Facts, ModelList, TimeLimits
from llmswitch.serveradvice import chat_trouble, server_trouble
from llmswitch.translate import quality

SLOW_MS = 8000
MANY_MODELS = 20  # a longer list is a public catalogue: only relatives of the configured models are shown
SHOWN_MODELS = 10
# Where an environment variable can be wrong.
HERE, USER, MACHINE = "이 터미널(명령 창)", "Windows에 저장된 사용자 환경 변수", "Windows에 저장된 시스템 환경 변수"
REOPEN = "터미널(명령 창)을 모두 닫고 새로 여세요."
FREE_PORT = """\
중계기는 이 포트가 비어 있어야 켤 수 있습니다. 먼저 누가 쓰는지 보세요:
  netstat -ano | findstr LISTENING | findstr :%d
나온 줄 맨 끝의 번호가 그 프로그램의 번호입니다. 그 번호를 아래 명령의 "번호" 자리에 넣으면 이름이 나옵니다:
  tasklist /FI "PID eq 번호"
꺼도 되는 프로그램인지 확인하세요. python.exe나 pythonw.exe이면 응답하지 않는 중계기일 수 있습니다. 꺼도 되면 끝내세요:
  taskkill /PID 번호 /F
그다음 다시 확인하세요:
  llm check"""
NO_ANSWER = "서버가 바쁘거나 시간 안에 답하지 않아 확인하지 못했습니다. 잠시 뒤 llm check를 다시 실행하세요."

Routes = list[tuple[str, bool]]


def run_checks(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    stored: Callable[[str], str] | None = None,
    saved: Callable[[str], tuple[str, str]] | None = None,
    relay: Callable[[], RelayStatus] = daemon.status,
    routes: Callable[[Config, str], Routes | None] | None = None,
    limits: TimeLimits | None = None,
) -> list[Finding]:
    """The fourteen items in order. ``env`` and ``stored`` work as in ``ModelSpec.api_key``.

    ``saved`` gives the user's and the machine's value of a variable, like ``winenv.saved_env``.
    """
    checker = _Checker(cfg, _Machine(env, stored, saved), relay(), _ask_tools(cfg, routes or installed_routes))
    checker.ask_servers(limits or TimeLimits())
    items = (
        ("설정 파일의 빈칸", checker.placeholders),
        ("키 환경 변수", checker.keys),
        ("서버 연결", checker.connections),
        ("모델 이름", checker.model_ids),
        ("최대 입력 길이", checker.contexts),
        ("도구 호출", checker.tool_calls),
        ("thinking 끄기", checker.thinking),
        ("Claude Code 연결 방식", checker.anthropic),
        ("영어 변환", checker.translation),
        ("중계기 실행", checker.relay),
        ("도구 설정 설치", checker.tools),
        ("프록시 예외(NO_PROXY)", checker.no_proxy),
        ("첫 응답 속도", checker.speed),
        ("중계기 우회", checker.bypass),
    )
    return [
        finding
        for number, (title, item) in enumerate(items, 1)
        for finding in joined("%d. %s" % (number, title), item())
    ]


def format_findings(findings: Iterable[Finding]) -> str:
    """The text for the terminal; the last line counts the results."""
    findings = list(findings)
    lines: list[str] = []
    for finding in findings:
        lines.append("[%s] %s" % (finding.status, finding.title))
        text = finding.detail
        if finding.fix:
            text = paragraphs(text, "%s: %s" % ("할 일" if finding.status == OK else "고치는 법", finding.fix))
        lines += ["    " + part for part in text.splitlines()]
    counts = [sum(finding.status == status for finding in findings) for status in (OK, WARN, FAIL, UNKNOWN)]
    summary = "결과: 정상 %d, 주의 %d, 실패 %d, 확인 못 함 %d" % tuple(counts)
    if counts[2]:
        summary += '. "실패"를 위에서부터 하나씩 고치고 같은 명령을 다시 실행하세요.'
    return "\n".join([*lines, "", summary])


def installed_routes(cfg: Config, tool: str) -> Routes | None:
    """Every model and address in the installed settings of ``tool``, and whether it uses the relay."""
    name = "llmswitch.tools.%s" % tool
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None
    return module.routes(cfg, home_dir())


def compare_models(
    cfg: Config, *, env: Mapping[str, str] | None = None, stored: Callable[[str], str] | None = None
) -> list[Finding]:
    """What the servers offer against config.toml: models that vanished, and new ones with the lines to add."""
    machine = _Machine(env, stored)
    providers = _providers(cfg)
    keys = {name: machine.key(cfg, name) for name in providers}
    reachable = [name for name, provider in providers.items() if not has_placeholder(provider)]

    async def ask() -> list[ModelList]:
        return await asyncio.gather(*(probe.list_models(providers[name], sendable(keys[name])) for name in reachable))

    lists = dict(zip(reachable, asyncio.run(ask()), strict=True))
    findings: list[Finding] = []
    taken = {*ROLES, *cfg.models}
    for name, provider in providers.items():
        found = lists.get(name)
        if found is not None and found.contexts is not None:
            findings += _compare(cfg, provider, found.contexts, taken)
            continue
        if found is None:
            trouble = provider_placeholders(cfg, provider)
        else:
            key = key_state(cfg, provider, keys[name])
            needs_key = found.status in (401, 403) and key.status == FAIL
            direct = _direct_hosts(providers, lists)
            trouble = [key if needs_key else server_trouble(cfg, provider, found, machine.no_proxy(), direct)]
        findings += joined("서버의 모델 목록", trouble)
    return findings


class _Machine:
    """Environment variables of this terminal and those saved in Windows. The values may be secret."""

    def __init__(
        self,
        env: Mapping[str, str] | None,
        stored: Callable[[str], str] | None,
        saved: Callable[[str], tuple[str, str]] | None = None,
    ) -> None:
        if env is None:
            env = os.environ
            saved = saved or (winenv.saved_env if stored is None else None)
            stored = stored or winenv.stored_env
        self._env = env
        self._stored = stored or (lambda name: "")
        self._saved = saved or (lambda name: (self._stored(name), ""))

    def here(self, name: str) -> str:
        """The value in this terminal; proxy variables are often written in lower case."""
        return (self._env.get(name) or self._env.get(name.lower()) or "").strip()

    def places(self, name: str) -> list[tuple[str, str]]:
        """Where ``name`` is saved in Windows, and its values. Programs get the first one: the user's comes first."""
        user, machine = self._saved(name)
        return [(place, value.strip()) for place, value in ((USER, user), (MACHINE, machine)) if value.strip()]

    def saved(self, name: str) -> str:
        """The value that programs started from a new terminal get."""
        return next((value for _, value in self.places(name)), "")

    def no_proxy(self) -> list[str]:
        """The hosts that go around the proxy, in this terminal or as saved in Windows."""
        return list(dict.fromkeys(_entries(self.here("NO_PROXY")) + _entries(self.saved("NO_PROXY"))))

    def key(self, cfg: Config, provider: str) -> str:
        spec = next(spec for spec in cfg.models.values() if spec.provider.name == provider)
        return spec.api_key(self._env, self._stored)


class _Checker:
    """One method per item. What cannot be checked names the item that has to be repaired first."""

    def __init__(
        self, cfg: Config, machine: _Machine, relay: RelayStatus, routes: dict[str, Routes | str | None]
    ) -> None:
        self.cfg = cfg
        self.machine = machine
        self.relay_status = relay
        self.routes = routes
        self.providers = _providers(cfg)
        self.key_values = {name: machine.key(cfg, name) for name in self.providers}
        self.facts = Facts()

    def ask_servers(self, limits: TimeLimits) -> None:
        models = [
            spec
            for spec in self.cfg.models.values()
            if not self._not_asked(spec.provider) and PLACEHOLDER not in spec.model_id.upper()
        ]
        translator = None
        if any(spec.translate for spec in self.cfg.models.values()):
            translator = self.cfg.models[self.cfg.translation.translator]
        self.facts = asyncio.run(probe.probe(models, self.key_values, translator, limits))

    # What has to be repaired first. Each returns a Korean sentence, or "" when nothing is in the way.

    def _not_asked(self, provider: Provider) -> str:
        if has_placeholder(provider):
            return _first(1, "설정 파일의 빈칸")
        if key_state(self.cfg, provider, self.key_values[provider.name]).status == FAIL:
            return _first(2, "키 환경 변수")
        return ""

    def _no_list(self, spec: ModelSpec) -> str:
        if PLACEHOLDER in spec.model_id.upper():
            return _first(1, "설정 파일의 빈칸")
        reason = self._not_asked(spec.provider)
        if reason or self.facts.lists[spec.provider.name].contexts is not None:
            return reason
        if self._connection(spec.provider).status == FAIL:
            return _first(3, "서버 연결")
        return "서버가 모델 목록을 알려주지 않습니다. 이름과 길이가 맞는지 서버 담당자에게 물어보세요."

    def _no_chat(self, spec: ModelSpec) -> str:
        chat = self.facts.chats.get(spec.name)
        if chat is None:
            return self._no_list(spec) or _first(4, "모델 이름")
        if not chat.problem:
            return ""
        return _first(3, "서버 연결") if self._connection(spec.provider).status == FAIL else _first(13, "첫 응답 속도")

    def _each_model(self, check: Callable[[ModelSpec], Result]) -> list[Result]:
        results = []
        for spec in self.cfg.models.values():
            reason = self._no_chat(spec)
            results.append(Result(spec.name, UNKNOWN, reason) if reason else check(spec))
        return results

    # The items.

    def placeholders(self) -> list[Result]:
        found = [result for provider in self.providers.values() for result in provider_placeholders(self.cfg, provider)]
        for spec in self.cfg.models.values():
            if PLACEHOLDER in spec.model_id.upper():
                fix = line(self.cfg, "models", spec.name, 'model_id = "서버가 쓰는 모델 이름"')
                found.append(Result(spec.name, FAIL, "model_id에 아직 %s가 남아 있습니다." % PLACEHOLDER, fix))
        return found or [Result("", OK, "확인한 파일: %s" % self.cfg.path)]

    def keys(self) -> list[Result]:
        return [key_state(self.cfg, provider, self.key_values[name]) for name, provider in self.providers.items()]

    def connections(self) -> list[Result]:
        return [self._connection(provider) for provider in self.providers.values()]

    def _connection(self, provider: Provider) -> Result:
        found = self.facts.lists.get(provider.name)
        if found is None:
            return Result(provider.name, UNKNOWN, self._not_asked(provider) or _first(1, "설정 파일의 빈칸"))
        chats = [
            self.facts.chats[spec.name]
            for spec in self.cfg.models.values()
            if spec.provider.name == provider.name and spec.name in self.facts.chats
        ]
        if chats and all(chat.status in (401, 403) for chat in chats):  # a public model list does not show a bad key
            refused = ModelList("http", chats[0].status, chats[0].setting)
            return server_trouble(self.cfg, provider, refused, self.machine.no_proxy())
        if found.problem and not any(not chat.problem for chat in chats):
            direct = _direct_hosts(self.providers, self.facts.lists)
            return server_trouble(self.cfg, provider, found, self.machine.no_proxy(), direct)
        return Result(provider.name, OK, "%s에 연결했습니다." % provider.base_url)

    def _contexts(self, spec: ModelSpec) -> dict[str, int | None]:
        return self.facts.lists[spec.provider.name].contexts or {}

    def model_ids(self) -> list[Result]:
        results = []
        for spec in self.cfg.models.values():
            reason = self._no_list(spec)
            if reason:
                results.append(Result(spec.name, UNKNOWN, reason))
            elif spec.model_id in self._contexts(spec):
                results.append(Result(spec.name, OK, "서버에 있는 모델입니다."))
            else:
                results.append(unknown_id(self.cfg, spec, self._contexts(spec)))
        return results

    def contexts(self) -> list[Result]:
        results = []
        # Models without an answer count as bad here: they are no replacement.
        bad = [
            name for name, spec in self.cfg.models.items() if self._no_chat(spec) or self._shared_at_limit(spec) <= 0
        ]
        for spec in self.cfg.models.values():
            reason = self._no_list(spec)
            if not reason and spec.model_id not in self._contexts(spec):
                reason = _first(4, "모델 이름")
            if reason:
                results.append(Result(spec.name, UNKNOWN, reason))
                continue
            limit = self._contexts(spec)[spec.model_id]
            if limit is None:
                detail = "서버가 최대 길이를 알려주지 않습니다. 설정한 값 %d이(가) 맞는지 서버 담당자에게 물어보세요."
                results.append(Result(spec.name, UNKNOWN, detail % spec.context))
            elif spec.context > limit:
                detail = "설정한 값은 %d인데 서버는 %d까지만 받습니다." % (spec.context, limit)
                shared = self._shared_at_limit(spec)
                if shared <= 0:  # a config.toml with this number is refused as a whole
                    detail += " 에이전트 도구에 쓰기에는 너무 짧은 길이입니다."
                    request = "서버 담당자에게 이 문장을 보내세요:\n  %s 모델의 최대 입력 길이를 %d까지 늘려 주세요."
                    request %= (spec.model_id, spec.context)
                    fix = paragraphs(request, meanwhile(self.cfg, spec.name, bad))
                else:
                    if shared < advertised_context(self.cfg):
                        detail += " 맞추면 모든 도구의 최대 입력 길이가 %d(으)로 줄어듭니다." % shared
                    change = line(self.cfg, "models", spec.name, "context = %d" % limit)
                    fix = paragraphs(change, "그다음 도구 설정도 새 값으로 바꾸세요:\n  llm install")
                results.append(Result(spec.name, FAIL, detail, fix))
            else:
                results.append(Result(spec.name, OK, "서버가 받는 길이 안에 있습니다."))
        return results

    def _shared_at_limit(self, spec: ModelSpec) -> int:
        """The length all tools would be told if ``spec`` were set to what its server accepts."""
        found = self.facts.lists.get(spec.provider.name, ModelList())
        limit = (found.contexts or {}).get(spec.model_id) or spec.context
        changed = replace(spec, context=min(spec.context, limit))
        return advertised_context(replace(self.cfg, models=self.cfg.models | {spec.name: changed}))

    def tool_calls(self) -> list[Result]:
        facts = self.facts.tools
        # Models that could not be asked count as broken here: they are no replacement.
        broken = {
            name
            for name in self.cfg.models
            if name not in facts or not (_passing(facts[name]) or facts[name].problem in ("", "cut"))
        }

        def check(spec: ModelSpec) -> Result:
            found = facts[spec.name]
            if not found.problem:
                return Result(spec.name, OK, "모델이 도구를 제대로 부릅니다.")
            if _passing(found):
                return Result(spec.name, UNKNOWN, NO_ANSWER)
            if found.problem == "cut":
                detail = "모델이 생각하는 데 답 길이를 다 써서 도구를 부르는지 보지 못했습니다. llm test로 확인하세요."
                return Result(spec.name, UNKNOWN, detail)
            detail = "모델이 파일 읽기 같은 도구를 부르지 못합니다. 이대로는 작업을 맡길 수 없습니다."
            request = (
                "서버 담당자에게 이 문장을 보내세요:\n  %s 모델의 도구 호출(tool calling)을 켜 주세요. "
                "vLLM이면 --enable-auto-tool-choice와 --tool-call-parser 옵션입니다." % spec.model_id
            )
            return Result(
                spec.name,
                FAIL,
                detail + _error_number(found.status),
                paragraphs(request, meanwhile(self.cfg, spec.name, broken)),
            )

        return self._each_model(check)

    def thinking(self) -> list[Result]:
        facts = self.facts.thinking
        quiet = [name for name, found in facts.items() if found.style]

        def check(spec: ModelSpec) -> Result:
            found = facts[spec.name]
            refused = self.facts.chats[spec.name].level_refused
            if spec.thinking == "default":  # nothing is sent, so nothing can be ignored or refused
                return Result(spec.name, OK, 'thinking = "default"라서 설정을 보내지 않고 모델의 기본값을 씁니다.')
            if found.style and found.style != spec.thinking_style:
                detail = "서버가 지금 방식(%s)으로 보낸 thinking 설정을 따르지 않습니다." % spec.thinking_style
                fix = line(self.cfg, "models", spec.name, 'thinking_style = "%s"' % found.style)
                return Result(spec.name, FAIL, detail, fix)
            if refused:
                detail = 'thinking = "%s" 설정을 보내면 서버가 요청을 거절합니다.' % spec.thinking
                return Result(spec.name, FAIL, detail, line(self.cfg, "models", spec.name, 'thinking = "default"'))
            if _passing(found):
                return Result(spec.name, UNKNOWN, NO_ANSWER)
            if found.problem:
                detail = "서버가 시험 요청을 처리하지 못했습니다. 잠시 뒤 llm check를 다시 실행하세요."
                return Result(spec.name, UNKNOWN, detail + _error_number(found.status))
            if found.style:
                return Result(spec.name, OK, "thinking을 끄면 실제로 꺼집니다.")
            detail = (
                "thinking을 꺼도 모델이 생각을 계속합니다. 이 모델의 특성일 수 있고, 답이 늦어질 뿐 쓸 수는 있습니다."
            )
            if spec.thinking == "off":
                return Result(spec.name, WARN, detail, line(self.cfg, "models", spec.name, 'thinking = "low"'))
            fix = "그대로 써도 됩니다."
            if quiet:
                fix += " 빨라야 하는 quick 역할에 이 모델을 쓰고 있다면 이 명령으로 바꾸세요:\n  llm set quick %s"
                fix %= bare(quiet[0])
            return Result(spec.name, WARN, detail, fix)

        return self._each_model(check)

    def anthropic(self) -> list[Result]:
        def check(spec: ModelSpec) -> Result:
            found = self.facts.messages.get(spec.name)
            if found is None or (spec.provider.anthropic == "auto" and found.status in (404, 405)):
                return Result(spec.name, OK, "Claude Code 요청을 중계기가 이 서버의 방식으로 바꿔서 보냅니다.")
            if not found.problem:
                return Result(spec.name, OK, "서버가 Claude Code 방식을 그대로 받습니다.")
            if _passing(found):
                return Result(spec.name, UNKNOWN, NO_ANSWER)
            detail = "서버가 Claude Code 방식의 요청을 처리하지 못합니다." + _error_number(found.status)
            fix = line(self.cfg, "providers", spec.provider.name, 'anthropic = "convert"')
            return Result(spec.name, FAIL, detail, fix)

        return self._each_model(check)

    def translation(self) -> list[Result]:
        readers = [name for name, spec in self.cfg.models.items() if spec.translate]
        if not readers:
            return [Result("", OK, "영어로 바꿔 보내는 모델이 없습니다. 모든 모델이 한국어를 그대로 받습니다.")]
        spec = self.cfg.models[self.cfg.translation.translator]
        found = self.facts.translation
        if found is None:
            return [Result(spec.name, UNKNOWN, self._no_chat(spec))]
        if found.ok:
            return [Result(spec.name, OK, "%s 모델에 보낼 한국어를 영어로 바꿉니다." % ", ".join(readers))]
        return [Result(spec.name, FAIL, quality.reason_text(found.reason) + ".", quality.advice(self.cfg))]

    def relay(self) -> list[Result]:
        status = self.relay_status
        if status.port_taken:
            detail = "다른 프로그램이 포트 %d번을 쓰고 있거나 켜져 있는 중계기가 응답하지 않습니다." % PORT
            return [Result("", FAIL, detail, FREE_PORT % PORT)]
        if not status.running:
            return [Result("", FAIL, status.message, "이 명령으로 중계기를 켜세요:\n  llm start")]
        if status.config_path and Path(status.config_path).resolve() != self.cfg.path.resolve():
            detail = "실행 중인 중계기가 다른 설정 파일을 쓰고 있습니다: %s" % status.config_path
            return [Result("", WARN, detail, "이 명령을 차례로 실행해 다시 켜세요:\n  llm stop\n  llm start")]
        return [Result("", OK, status.message)]

    def tools(self) -> list[Result]:
        install = "이 명령으로 도구 설정을 설치하세요:\n  llm install"
        results = []
        for tool, routes in self.routes.items():
            if routes is None:
                results.append(Result(tool, UNKNOWN, "설치된 설정을 읽지 못했습니다."))
            elif isinstance(routes, str):
                results.append(Result(tool, FAIL, routes, install))
            elif any(relayed for _, relayed in routes):
                results.append(Result(tool, OK, "중계기용 설정이 설치되어 있습니다."))
            else:
                results.append(Result(tool, FAIL, "중계기를 쓰도록 설정되어 있지 않습니다.", install))
        return results

    def no_proxy(self) -> list[Result]:
        names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        here = [name for name in names if self.machine.here(name)]
        saved = [name for name in names if self.machine.saved(name)]
        used = [name for name in names if name in here or name in saved]
        if not used:
            return [Result("", OK, "프록시 환경 변수를 쓰지 않습니다.")]
        saved_spares = _spares_relay(_entries(self.machine.saved("NO_PROXY")))
        wrong = []
        if here and not _spares_relay(_entries(self.machine.here("NO_PROXY"))):
            wrong.append(HERE + "의 NO_PROXY")
        if saved and not saved_spares:  # what every program gets that is not started from this terminal
            place = next((place for place, _ in self.machine.places("NO_PROXY")), "")
            wrong.append(place + " NO_PROXY" if place else "Windows에 저장된 NO_PROXY(아직 없음)")
        if not wrong:
            return [Result("", OK, "프록시를 쓰지만 중계기 주소는 예외로 되어 있습니다.")]
        detail = "%s 설정 때문에, 도구가 이 PC 안의 중계기(%s)로 보낼 요청까지 프록시로 보낼 수 있습니다. 고칠 곳: %s"
        detail %= (", ".join(used), HOST, ", ".join(wrong))
        if saved_spares:
            return [Result("", WARN, detail, "예외는 이미 저장되어 있습니다. " + REOPEN)]
        fix = paragraphs(set_no_proxy(self.machine.no_proxy()), NEW_TERMINAL)
        if any("setx NO_PROXY" in result.fix for result in self.connections()):  # one would overwrite the other
            fix = "3번(서버 연결)에 나온 NO_PROXY 명령을 실행하면 이 문제도 해결됩니다. 그 명령을 쓰지 않을 때만 " + fix
        return [Result("", WARN, detail, fix)]

    def speed(self) -> list[Result]:
        chats = self.facts.chats
        bad = {
            name
            for name in self.cfg.models
            if name not in chats or chats[name].problem or chats[name].first_ms > SLOW_MS
        }

        def check(spec: ModelSpec) -> Result:
            chat = chats.get(spec.name)
            if chat is None or self._connection(spec.provider).status == FAIL:
                return Result(spec.name, UNKNOWN, self._no_chat(spec))
            other = meanwhile(self.cfg, spec.name, bad)
            if not chat.problem:
                detail = "첫 응답까지 %.1f초 걸렸습니다." % (chat.first_ms / 1000)
                if chat.first_ms <= SLOW_MS:
                    return Result(spec.name, OK, detail)
                return Result(spec.name, WARN, detail + " 느립니다.", other or CHECK_AGAIN)
            trouble = chat_trouble(self.cfg, spec, chat, self.machine.no_proxy())
            return replace(trouble, fix=paragraphs(trouble.fix, other))

        return [check(spec) for spec in self.cfg.models.values()]

    def bypass(self) -> list[Result]:
        results = []
        for tool, routes in self.routes.items():
            if not isinstance(routes, list) or not routes:
                results.append(Result(tool, UNKNOWN, _first(11, "도구 설정 설치")))
                continue
            direct = [item for item, relayed in routes if not relayed]
            if direct:
                detail = "중계기를 거치지 않는 설정이 있습니다: %s" % some(direct, 5)
                fix = "이 명령으로 설정을 다시 설치하세요:\n  llm install"
                results.append(Result(tool, FAIL, detail, fix))
            else:
                results.append(Result(tool, OK, "설정에 있는 모델과 주소가 모두 중계기를 가리킵니다."))
        for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
            here, saved = self.machine.here(name), self.machine.places(name)
            bad = [place for place, value in saved if not _is_relay(value)]
            if saved and _is_relay(saved[0][1]):
                bad = []  # it hides the one saved for the whole computer
            wrong = [HERE] * bool(here and not _is_relay(here)) + bad
            if not wrong:
                results.append(Result(name, OK, "이 환경 변수는 중계기를 피해 가지 않습니다."))
                continue
            detail = "이 환경 변수에 다른 주소가 들어 있어, 도구가 중계기를 거치지 않을 수 있습니다. 잘못된 곳: %s"
            fix = (
                "지금 터미널에만 있는 값입니다. %s 그래도 남아 있으면 Windows에서 로그아웃했다가 다시 로그인하세요."
                % REOPEN
            )
            if bad:
                steps = ((USER, forget_user), (MACHINE, forget_machine))
                fix = paragraphs(*(forget(name) for place, forget in steps if place in bad))
            results.append(Result(name, WARN, detail % ", ".join(wrong), fix))
        return results


def _first(number: int, title: str) -> str:
    return "먼저 %d번(%s)을 해결해야 확인할 수 있습니다." % (number, title)


def _passing(found: probe.Result) -> bool:
    """Trouble that says nothing about what the model can do, such as a busy server."""
    return found.problem in ("timeout", "connect", "proxy", "certificate", "setting") or found.status == 429


def _error_number(status: int) -> str:
    return " (서버 오류 %d번)" % status if status else ""


def _ask_tools(cfg: Config, routes: Callable[[Config, str], Routes | None]) -> dict[str, Routes | str | None]:
    """Per tool its routes, a Korean sentence about what is wrong with its settings, or None when they stay unknown."""
    answers: dict[str, Routes | str | None] = {}
    for tool in TOOLS:
        try:
            answers[tool] = routes(cfg, tool)
        except LlmSwitchError as exc:
            answers[tool] = str(exc)
        except Exception:  # the other items still count; the text may quote the user's file, so it is not shown
            answers[tool] = None
    return answers


def _providers(cfg: Config) -> dict[str, Provider]:
    """The providers that are in use."""
    return {spec.provider.name: spec.provider for spec in cfg.models.values()}


def _compare(cfg: Config, provider: Provider, offered: dict[str, int | None], taken: set[str]) -> list[Finding]:
    """Findings about one provider. The names proposed for its new models are added to ``taken``."""
    configured = [spec for spec in cfg.models.values() if spec.provider.name == provider.name]
    kept = [Result(spec.name, OK, "서버에 그대로 있습니다.") for spec in configured if spec.model_id in offered]
    gone = [unknown_id(cfg, spec, offered) for spec in configured if spec.model_id not in offered]
    known = {spec.model_id for spec in configured}
    new = [model_id for model_id in offered if model_id not in known]
    shown = new if len(offered) <= MANY_MODELS else resembling(known, new)[:SHOWN_MODELS]
    findings = [*joined("쓰던 모델", kept), *joined("사라진 모델", gone)]
    for model_id in shown:
        name = short_name(model_id, taken)
        taken.add(name)
        findings.append(_new_model(cfg, provider, name, model_id, offered[model_id]))
    if len(new) > len(shown):
        detail = "보여 드리지 않은 모델이 %d개 더 있습니다. 대부분 쓰던 모델과 이름이 다른 것들입니다."
        findings.append(Finding(OK, "그 밖의 모델: %s" % provider.name, detail % (len(new) - len(shown))))
    return findings


def _new_model(cfg: Config, provider: Provider, name: str, model_id: str, limit: int | None) -> Finding:
    title = "새 모델: %s" % model_id
    contexts = [spec.context for spec in cfg.models.values()]
    # More than the longest configured context brings nothing, because tools are told the shortest one.
    context = min(contexts) if limit is None else min(limit, max(contexts))
    spec = ModelSpec(name, provider, model_id, context=context)
    allowed = advertised_context(replace(cfg, models=cfg.models | {name: spec}))
    if allowed <= 0:
        return Finding(OK, title, "받을 수 있는 길이가 %d뿐이라 에이전트 도구에는 쓸 수 없습니다." % context)
    detail = ""
    if limit is None:
        detail = "서버가 최대 길이를 알려주지 않습니다. 아래 context 값이 맞는지 서버 담당자에게 물어보세요."
    elif allowed < advertised_context(cfg):
        detail = "이 모델을 추가하면 모든 도구의 최대 입력 길이가 %d(으)로 줄어듭니다." % allowed
    lines = ["[models.%s]" % name, "model_id = %s" % quoted(model_id)]
    if len(_providers(cfg)) > 1:
        lines.append("provider = %s" % quoted(provider.name))
    lines += ['thinking = "default"', "context = %d" % context]
    fix = paragraphs(
        "이 모델을 쓰려면 %s 맨 아래에 이 줄들을 붙여 넣고 저장하세요:" % cfg.path.name,
        *("  " + text for text in lines),
        "그다음 이 명령을 차례로 실행하세요:\n  llm check\n  llm install\n  llm set lead %s" % name,
    )
    return Finding(OK, title, detail, fix)


def _direct_hosts(providers: Mapping[str, Provider], lists: Mapping[str, ModelList]) -> list[str]:
    """The servers that were reached without a proxy."""
    urls = [
        providers[name].base_url
        for name, found in lists.items()
        if found.problem not in ("connect", "timeout", "setting")
    ]
    return list(dict.fromkeys(urlsplit(url).hostname or "" for url in urls if not proxy_setting(url)))


def _entries(value: str) -> list[str]:
    return [entry.strip() for entry in value.split(",") if entry.strip()]


def _spares_relay(no_proxy: list[str]) -> bool:
    return HOST in no_proxy or "*" in no_proxy


def _is_relay(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.hostname in (HOST, "localhost") and parts.port == PORT
    except ValueError:
        return False
