"""`llm check` and `llm models`: what is wrong with the setup, and how to repair it."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from llmswitch import bypass, daemon, probe, winenv
from llmswitch.advice import (
    CHECK_AGAIN,
    FAIL,
    GET_TOOL,
    NEW_TERMINAL,
    NO_TOOLS,
    OK,
    PLACEHOLDER,
    SKIPPED,
    START_AGAIN,
    START_RELAY,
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
from llmswitch.bypass import Routes
from llmswitch.config import (
    COMPACT,
    DEFAULT_OUTPUT,
    HERMES_MINIMUM_CONTEXT,
    HOST,
    PORT,
    ROLES,
    TOOLS,
    Config,
    ModelSpec,
    Provider,
    context_for,
    fitting_output,
    model_context,
    role_mates,
    role_models,
)
from llmswitch.contracts import Finding
from llmswitch.daemon import RelayStatus
from llmswitch.install import drift
from llmswitch.install.originals import UnreadableRecord
from llmswitch.modelnames import resembling, short_name
from llmswitch.network import proxy_setting
from llmswitch.probe import Facts, ModelList, TimeLimits
from llmswitch.router import told_context
from llmswitch.serveradvice import chat_trouble, server_trouble
from llmswitch.toolcommands import COMMANDS
from llmswitch.translate import quality
from llmswitch.winenv import HERE, MACHINE, USER

SLOW_MS = 8000
MANY_MODELS = 20  # a longer list is a public catalogue: only relatives of the configured models are shown
SHOWN_MODELS = 10
MINIMUM_OUTPUT = 2048  # a shorter answer limit would make every tool useless: not offered as a way out
LONG_WORK = ("lead", "build", "review")  # the roles whose conversations get long and are shortened by "compact"
HERMES_ROLES = (*LONG_WORK, COMPACT)  # Hermes refuses these when they are short; "quick" only gets small tasks
INSTALL_AGAIN = "그다음 도구 설정도 새 값으로 바꾸세요:\n  llm install"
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


def run_checks(
    cfg: Config,
    *,
    env: Mapping[str, str] | None = None,
    stored: Callable[[str], str] | None = None,
    saved: Callable[[str], tuple[str, str]] | None = None,
    relay: Callable[[], RelayStatus] = daemon.status,
    routes: Callable[[Config, str], Routes | None] = bypass.installed_routes,
    limits: TimeLimits | None = None,
    which: Callable[[str], str | None] = shutil.which,
    outdated: Callable[[Config, Iterable[str]], dict[str, bool | None]] = drift.outdated,
) -> list[Finding]:
    """The fourteen items in order. ``env`` and ``stored`` work as in ``ModelSpec.api_key``.

    ``saved`` gives the user's and the machine's value of a variable, like ``winenv.saved_env``.
    """
    missing = {tool for tool in TOOLS if which(COMMANDS[tool].program) is None}
    checker = _Checker(cfg, _Machine(env, stored, saved), relay(), bypass.ask_tools(cfg, routes), missing, outdated)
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
    if skipped := sum(finding.status == SKIPPED for finding in findings):
        summary += ", %s %d" % (SKIPPED, skipped)
    if counts[2]:
        summary += '. "실패"를 위에서부터 하나씩 고치고 같은 명령을 다시 실행하세요.'
    return "\n".join([*lines, "", summary])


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


class _Machine(winenv.Variables):
    """Also knows the proxy exceptions and the providers' keys."""

    def no_proxy(self) -> list[str]:
        """The hosts that go around the proxy, in this terminal or as saved in Windows."""
        return list(dict.fromkeys(_entries(self.here("NO_PROXY")) + _entries(self.saved("NO_PROXY"))))

    def key(self, cfg: Config, provider: str) -> str:
        spec = next(spec for spec in cfg.models.values() if spec.provider.name == provider)
        return spec.api_key(self._env, self._stored)


class _Checker:
    """One method per item. What cannot be checked names the item that has to be repaired first."""

    def __init__(
        self,
        cfg: Config,
        machine: _Machine,
        relay: RelayStatus,
        routes: dict[str, Routes | str | None],
        missing: set[str],
        outdated: Callable[[Config, Iterable[str]], dict[str, bool | None]],
    ) -> None:
        self.cfg = cfg
        self.outdated = outdated
        self.machine = machine
        self.relay_status = relay
        self.routes = {tool: found for tool, found in routes.items() if tool not in missing}
        self.missing = [tool for tool in TOOLS if tool in missing]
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
        return self.facts.lists.get(spec.provider.name, ModelList()).contexts or {}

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
        bad = [name for name, spec in self.cfg.models.items() if self._no_chat(spec) or self._too_short(spec)]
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
                results.append(self._context_above(spec, limit, bad))
            else:
                results.append(Result(spec.name, OK, "서버가 받는 길이 안에 있습니다."))
        refused = self._long_answers()
        # A shorter answer leaves more for the question, so what Hermes needs is counted once that is repaired.
        unsettled = {found.who for found in refused}.intersection(
            spec.name for role in HERMES_ROLES for spec in role_models(self.cfg, role)
        )
        tight = [] if unsettled else self._short_for_hermes() or self._short_for_omo()
        return [*results, *refused, *tight, *self._short_for_compaction()]

    def _long_answers(self) -> list[Result]:
        """The models whose server refuses ``output``: every request of a tool that asks for so much would fail."""
        results = []
        for spec in self.cfg.models.values():
            found = self.facts.longest.get(spec.name)
            limit = self._contexts(spec).get(spec.model_id)
            if found is None or found.status not in (400, 422) or (limit is not None and spec.context > limit):
                continue  # a context above the server's is repaired first, and may be the reason
            detail = "서버가 답의 최대 길이 output = %d을(를) 받지 않습니다. 이대로는 도구의 요청이 거절됩니다."
            change = line(self.cfg, "models", spec.name, "output = %d" % min(DEFAULT_OUTPUT, spec.output // 2))
            ask = "더 길게 쓰려면 이 모델이 한 번에 낼 수 있는 최대 답변 길이를 서버 담당자에게 물어보고 그 값을 적으세요."
            results.append(Result(spec.name, FAIL, detail % spec.output, paragraphs(change, ask, INSTALL_AGAIN)))
        return results

    def _context_above(self, spec: ModelSpec, limit: int, bad: list[str]) -> Result:
        """``spec`` is set to more than the ``limit`` of its server."""
        detail = "설정한 값은 %d인데 서버는 %d까지만 받습니다." % (spec.context, limit)
        if self._too_short(spec):  # a config.toml with this number is refused as a whole
            detail += " 에이전트 도구에 쓰기에는 너무 짧은 길이입니다."
            request = "서버 담당자에게 이 문장을 보내세요:\n  %s 모델의 최대 입력 길이를 %d까지 늘려 주세요."
            request %= (spec.model_id, spec.context)
            return Result(spec.name, FAIL, detail, paragraphs(request, meanwhile(self.cfg, spec.name, (), bad)))
        lowered = self._at_limit(spec)
        outputs = {
            name: new.output for name, new in lowered.models.items() if new.output < self.cfg.models[name].output
        }
        lines = ["context = %d" % limit]
        if spec.name in outputs:
            lines.append("output = %d" % outputs.pop(spec.name))
        change = paragraphs(
            line(self.cfg, "models", spec.name, "\n  ".join(lines)),
            *(line(self.cfg, "models", name, "output = %d" % output) for name, output in outputs.items()),
        )
        if len(lines) > 1 or outputs:
            detail += " 그 길이에 비해 답의 최대 길이(output)도 너무 깁니다."
        shorter = [role for role in ROLES if told_context(lowered, role) < told_context(self.cfg, role)]
        if shorter:
            told = ", ".join("%s %d" % (role, told_context(lowered, role)) for role in shorter)
            detail += (
                " 맞추면 이 모델을 쓰는 역할의 최대 입력 길이가 줄어듭니다(새 값: %s)."
                " %d에서 답에 쓸 길이와 약간의 여유를 뺀 값입니다." % (told, limit)
            )
        help_hermes = ""
        if set(self._refused_by_hermes(lowered)).intersection(shorter):  # not into the trap unwarned
            detail += " 그러면 Hermes가 시작하지 않습니다(최소 %d 필요)." % HERMES_MINIMUM_CONTEXT
            help_hermes = self._hermes_help(lowered)[0]
        return Result(spec.name, FAIL, detail, paragraphs(change, help_hermes, INSTALL_AGAIN))

    def _short_for_hermes(self) -> list[Result]:
        roles = self._refused_by_hermes(self.cfg)
        if not roles:
            return []
        detail = (
            "Hermes는 최대 입력 길이가 %d보다 작으면 시작하지 않습니다. 지금 도구에 알려 주는 길이는 이렇습니다: %s."
            " 그 역할의 모델에 설정한 가장 짧은 길이에서 답에 쓸 길이와 약간의 여유를 뺀 값입니다."
        )
        told = ", ".join("%s %d" % (role, told_context(self.cfg, role)) for role in roles)
        text, editable = self._hermes_help(self.cfg)
        fix = paragraphs(text, INSTALL_AGAIN) if editable else text
        return [Result("hermes", FAIL, detail % (HERMES_MINIMUM_CONTEXT, told), fix)]

    def _short_for_omo(self) -> list[Result]:
        """Roles whose longest answer takes so much of their length that omo may not start."""
        if "omo" in self.missing:
            return []
        changes: dict[str, int] = {}
        for role in HERMES_ROLES:
            specs = role_models(self.cfg, role)
            if any(spec.context > (self._contexts(spec).get(spec.model_id) or spec.context) for spec in specs):
                continue  # told with the finding about its context
            context = min(spec.context for spec in specs)
            fitting = fitting_output(context)
            if max(spec.output for spec in specs) * 3 > context:
                long = [spec.name for spec in specs if spec.output > fitting]
                changes |= {name: min(fitting, changes.get(name, fitting)) for name in long}
        if not changes:
            return []
        detail = (
            "입력 길이(context)에 비해 답의 최대 길이(output)가 너무 깁니다. 이대로는 omo가 시작하지 않거나,"
            " 모든 도구가 긴 대화를 너무 일찍 줄일 수 있습니다."
        )
        lines = (line(self.cfg, "models", name, "output = %d" % output) for name, output in changes.items())
        return [Result("omo", WARN, detail, paragraphs(*lines, INSTALL_AGAIN))]

    def _refused_by_hermes(self, cfg: Config) -> list[str]:
        """The roles that are too short for Hermes, when it is on this PC."""
        if "hermes" in self.missing:
            return []
        return [role for role in HERMES_ROLES if told_context(cfg, role) < HERMES_MINIMUM_CONTEXT]

    def _hermes_help(self, cfg: Config) -> tuple[str, bool]:
        """What lets Hermes start with ``cfg``, and whether it is something to edit (then llm install follows).

        A longer context, or a shorter answer; or nothing, when the server allows no more.
        """
        specs = {spec.name: spec for role in self._refused_by_hermes(cfg) for spec in role_models(cfg, role)}.values()
        output = max(spec.output for spec in specs)
        # What these models can be set to: only where the server told a limit. A silent or unreached one sets none.
        told = [limit for spec in specs if (limit := self._contexts(spec).get(spec.model_id))]
        reach = min(told) if told else None
        silent = len(told) < len(specs)
        spare = context_for(HERMES_MINIMUM_CONTEXT, 0)  # what a context must exceed by the longest answer
        need = context_for(HERMES_MINIMUM_CONTEXT, output)
        every = "%s의 %s 묶음에서" % (cfg.path.name, ", ".join("[models.%s]" % bare(spec.name) for spec in specs))
        other = "다른 도구는 그대로 쓸 수 있지만, omo는 이 길이에서 시작하지 않을 수 있습니다."
        if reach is not None and reach < need:
            shorter = min(reach - spare, fitting_output(reach))  # the longest answer that still leaves enough
            if shorter < MINIMUM_OUTPUT:  # a tiny answer would spoil every tool
                text = "이 서버가 받는 길이(%d)로는 Hermes를 쓸 수 없습니다. " % reach
                text += "Hermes를 쓰려면 서버 담당자에게 최대 입력 길이를 %d 이상으로 늘려 달라고 하세요. " % need
                return text + other, False
            text = "Hermes를 쓰려면 %s context를 %d에 맞추고 output = %d 줄을 넣거나 고치세요(없으면 추가)."
            text += " 그러면 모든 도구에서 이 모델의 답이 짧아집니다. "
            text += "그렇게 할 수 없으면 이 서버에서는 Hermes를 쓸 수 없습니다. "
            return (text % (every, reach, shorter)) + other, True
        text = "Hermes를 쓰려면 %s context를 %d 이상으로 바꾸세요." % (every, need)
        if silent:
            text += " 서버가 최대 길이를 알려주지 않는 모델이 있으니, 서버 담당자에게 이 길이를 받는지 물어보세요."
        else:
            text += " 서버는 %d까지 받습니다." % reach
        shorter = min(spec.context for spec in specs) - spare
        if MINIMUM_OUTPUT <= shorter < output:
            text += (
                " 또는 %s output = %d 줄을 넣거나 고치세요(없으면 추가). 그러면 모든 도구에서 이 모델의 답이 짧아집니다."
                % (every, shorter)
            )
        return text, True

    def _short_for_compaction(self) -> list[Result]:
        """The model that shortens conversations must take in what the others were allowed to write."""
        longest = max(LONG_WORK, key=lambda role: told_context(self.cfg, role))
        ours, theirs = told_context(self.cfg, COMPACT), told_context(self.cfg, longest)
        if ours >= theirs:
            return []
        detail = (
            "긴 대화를 줄이는 역할(%s)은 %d까지만 받는데 %s은(는) %d까지 씁니다. 그래서 도구가 대화를 더 일찍 줄이거나, "
            "줄일 때 앞부분을 빠뜨릴 수 있습니다." % (COMPACT, ours, longest, theirs)
        )
        # With the same models as the longest role it is told the same length.
        other = [name for name, preset in self.cfg.presets.items() if preset[COMPACT] != preset[longest]]
        short = [name for name in other if model_context(self.cfg, self.cfg.presets[name][COMPACT]) < theirs]
        changes = [
            line(self.cfg, "presets", name, "%s = %s" % (COMPACT, quoted(self.cfg.presets[name][longest])))
            for name in short or other
        ]
        return [Result(COMPACT, WARN, detail, paragraphs(*changes, INSTALL_AGAIN))]

    def _at_limit(self, spec: ModelSpec) -> Config:
        """The settings with ``spec`` set to what its server accepts, and with answers that fit into it.

        The longest answer of any model counts for a whole role, so those that share one with ``spec`` follow.
        """
        limit = self._contexts(spec).get(spec.model_id)
        if limit is None or spec.context <= limit:
            return self.cfg
        mates = role_mates(self.cfg, spec.name)
        # With the limits of all of them, so that the findings about two models name the same length.
        fitting = fitting_output(
            min(min(mate.context, self._contexts(mate).get(mate.model_id) or mate.context) for mate in mates)
        )
        changed = {mate.name: replace(mate, output=min(mate.output, fitting)) for mate in mates}
        changed[spec.name] = replace(changed[spec.name], context=limit)
        return replace(self.cfg, models=self.cfg.models | changed)

    def _too_short(self, spec: ModelSpec) -> bool:
        """Whether a tool could not ask anything if ``spec`` were set to what its server accepts."""
        cfg = self._at_limit(spec)
        used = [role for role in ROLES if cfg.models[spec.name] in role_models(cfg, role)]
        return min(told_context(cfg, name) for name in (spec.name, *used)) <= 0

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
                paragraphs(request, meanwhile(self.cfg, spec.name, (), broken)),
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
            if found.refused:
                detail = "서버가 thinking을 끄라는 요청을 받지 않습니다%s. 끄지 못할 뿐 쓸 수는 있습니다."
                detail %= _error_number(found.refused)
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
        fix = quality.advice(self.cfg)
        unanswered = found.reason in ("timeout", "truncated", "empty", "http-400", "http-422")
        if unanswered and any(result.who == spec.name and result.status != OK for result in self.thinking()):
            first = "먼저 7번(thinking 끄기)에 나온 대로 %s 모델을 고치고 다시 확인하세요. 그래도 같으면 이렇게 하세요."
            fix = paragraphs(first % spec.name, fix)
        return [Result(spec.name, FAIL, quality.reason_text(found.reason) + ".", fix)]

    def relay(self) -> list[Result]:
        status = self.relay_status
        if status.port_taken:
            detail = "다른 프로그램이 포트 %d번을 쓰고 있거나 켜져 있는 중계기가 응답하지 않습니다." % PORT
            return [Result("", FAIL, detail, FREE_PORT % PORT)]
        if not status.running:
            return [Result("", FAIL, status.message, START_RELAY)]
        if status.config_path and Path(status.config_path).resolve() != self.cfg.path.resolve():
            detail = "실행 중인 중계기가 다른 설정 파일을 쓰고 있습니다: %s" % status.config_path
            return [Result("", WARN, detail, START_AGAIN)]
        return [Result("", OK, status.message)]

    def tools(self) -> list[Result]:
        install = "이 명령으로 도구 설정을 설치하세요:\n  llm install"
        if not self.routes:
            return [Result("", FAIL, NO_TOOLS % ", ".join(self.missing), GET_TOOL)]
        results = self._skipped("이 PC에서 명령을 찾을 수 없습니다. 쓰지 않는 도구라면 할 일이 없습니다.")
        relayed = [
            tool
            for tool, routes in self.routes.items()
            if isinstance(routes, list) and any(relayed for _, relayed in routes)
        ]
        old: dict[str, bool | None] = {}
        record = ""
        try:
            old = self.outdated(self.cfg, relayed)
        except UnreadableRecord as exc:  # the same comparison as `llm status`, which stops here too
            record = drift.NO_RECORD % exc.step
        if record:
            install = record  # llm install stops until the record is repaired: its repair step comes first
        for tool, routes in self.routes.items():
            if routes is None:
                results.append(Result(tool, UNKNOWN, "설치된 설정을 읽지 못했습니다."))
            elif isinstance(routes, str):
                results.append(Result(tool, FAIL, routes, install))
            elif tool not in relayed:
                results.append(Result(tool, FAIL, "중계기를 쓰도록 설정되어 있지 않습니다.", install))
            elif record:
                results.append(Result(tool, UNKNOWN, record))
            elif old.get(tool) is None and tool in old:
                detail = "도구 설정이 지금 config.toml과 같은지 확인하지 못했습니다. llm install --dry-run을 실행하면 이유를 볼 수 있습니다."
                results.append(Result(tool, UNKNOWN, detail))
            elif old.get(tool):
                results.append(Result(tool, WARN, "도구 설정이 지금 config.toml과 다릅니다.", install))
            else:
                results.append(Result(tool, OK, "중계기용 설정이 설치되어 있습니다."))
        if record and not relayed:  # no tool line carries the problem
            results.append(Result("", UNKNOWN, record))
        return results

    def _skipped(self, detail: str) -> list[Result]:
        return [Result(tool, SKIPPED, detail) for tool in self.missing]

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
        failing = {name for name in self.cfg.models if name not in chats or chats[name].problem not in ("", "timeout")}
        slow = {name for name in self.cfg.models if name not in failing}
        slow = {name for name in slow if chats[name].problem or chats[name].first_ms > SLOW_MS}

        def check(spec: ModelSpec) -> Result:
            chat = chats.get(spec.name)
            if chat is None or self._connection(spec.provider).status == FAIL:
                return Result(spec.name, UNKNOWN, self._no_chat(spec))
            other = meanwhile(self.cfg, spec.name, slow, failing)
            if not chat.problem:
                detail = "첫 응답까지 %.1f초 걸렸습니다." % (chat.first_ms / 1000)
                if chat.first_ms <= SLOW_MS:
                    return Result(spec.name, OK, detail)
                return Result(spec.name, WARN, detail + " 느립니다.", other or CHECK_AGAIN)
            trouble = chat_trouble(self.cfg, spec, chat, self.machine.no_proxy())
            return replace(trouble, fix=paragraphs(trouble.fix, other))

        return [check(spec) for spec in self.cfg.models.values()]

    def bypass(self) -> list[Result]:
        results = self._skipped("이 PC에 없는 도구라 확인할 것이 없습니다.")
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
        for name in bypass.VARIABLES:
            wrong = bypass.wrong_places(self.machine, name)
            if not wrong:
                results.append(Result(name, OK, "이 환경 변수는 중계기를 피해 가지 않습니다."))
                continue
            detail = "이 환경 변수에 다른 주소가 들어 있어, 도구가 중계기를 거치지 않을 수 있습니다. 잘못된 곳: %s"
            fix = (
                "지금 터미널에만 있는 값입니다. %s 그래도 남아 있으면 Windows에서 로그아웃했다가 다시 로그인하세요."
                % REOPEN
            )
            if wrong != [HERE]:
                steps = ((USER, forget_user), (MACHINE, forget_machine))
                fix = paragraphs(*(forget(name) for place, forget in steps if place in wrong))
            results.append(Result(name, WARN, detail % ", ".join(wrong), fix))
        return results


def _first(number: int, title: str) -> str:
    return "먼저 %d번(%s)을 해결해야 확인할 수 있습니다." % (number, title)


def _passing(found: probe.Result) -> bool:
    """Trouble that says nothing about what the model can do, such as a busy server."""
    return found.problem in ("timeout", "connect", "proxy", "certificate", "setting") or found.status == 429


def _error_number(status: int) -> str:
    return " (서버 오류 %d번)" % status if status else ""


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
    context = limit or min(spec.context for spec in cfg.models.values())
    spec = ModelSpec(name, provider, model_id, context=context)

    def told(output: int) -> int:
        return model_context(replace(cfg, models=cfg.models | {name: replace(spec, output=output)}), name)

    allowed = told(spec.output)
    if allowed <= 0:
        return Finding(OK, title, "받을 수 있는 길이가 %d뿐이라 에이전트 도구에는 쓸 수 없습니다." % context)
    # As long as what the tools ask for in that role, or the new model would cut their answers.
    outputs = {role: min(other.output for other in role_models(cfg, role)) for role in ("lead", "quick")}
    fitting = (role for role, output in outputs.items() if told(output) >= told_context(cfg, role))
    role = next(filter(spec.may_have, fitting), "")
    output = outputs.get(role, spec.output)
    allowed = told(output)
    detail = ""
    if limit is None:
        detail = "서버가 최대 길이를 알려주지 않습니다. 아래 context 값이 맞는지 서버 담당자에게 물어보세요."
    elif role == "quick" and not spec.may_have("lead"):
        detail = "Gemma 모델은 번역과 quick 역할에만 씁니다."
    elif role == "quick":
        detail = "지금 lead가 받는 길이(%d)보다 짧은 모델입니다(%d). 긴 작업을 하는 역할보다 quick에 어울립니다."
        detail %= (told_context(cfg, "lead"), allowed)
    elif not role:
        detail = (
            "지금 quick이 받는 길이(%d)보다도 짧은 모델입니다(%d). 어느 역할에 써도 긴 대화에서 오류가 날 수 있습니다."
        )
        detail %= (told_context(cfg, "quick"), allowed)
    lines = ["[models.%s]" % name, "model_id = %s" % quoted(model_id)]
    if len(_providers(cfg)) > 1:
        lines.append("provider = %s" % quoted(provider.name))
    lines += ['thinking = "default"', "context = %d" % context]
    if output != spec.output:
        lines.append("output = %d" % output)
    fix = paragraphs(
        "이 모델을 쓰려면 %s 맨 아래에 이 줄들을 붙여 넣고 저장하세요:" % cfg.path.name,
        *("  " + text for text in lines),
        "그다음 이 명령을 차례로 실행하세요:\n  llm check\n  llm install",
        "  llm set %s %s" % (role, name) if role else "",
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
