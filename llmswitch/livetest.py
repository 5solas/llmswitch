"""`llm test`: real questions through the relay, checked against what the relay recorded about them."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import shutil
import stat
import statistics
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import cycle, islice
from pathlib import Path
from typing import Any

import httpx

from llmswitch import daemon
from llmswitch.advice import (
    FAIL,
    GET_TOOL,
    NO_TOOLS,
    OK,
    SKIPPED,
    START_AGAIN,
    START_RELAY,
    UNKNOWN,
    WARN,
    Result,
    bare,
    joined,
    paragraphs,
)
from llmswitch.config import HOST, MAX_PARALLEL, PORT, TOOLS, Config
from llmswitch.contracts import Finding, ProcResult, RunCommand
from llmswitch.daemon import RelayStatus
from llmswitch.dialect import OPENAI
from llmswitch.exchange import REVIEW_WAIT_S
from llmswitch.install import proc
from llmswitch.toolcommands import COMMANDS
from llmswitch.translate.sse import parse_sse

ADDRESS = "http://%s:%d" % (HOST, PORT)
QUESTION = "대한민국의 수도는 어디인가요? 한 단어로만 답하세요. (시험 번호: %s)"
# For one question to a tool. The relay asks the next model after 75 s of silence, except for "review", see _failed.
RUN_S = 180.0
TOTAL_S = 600.0  # for all questions to the tools together
LEAST_S = 30.0  # some tools take this long to start
FOLDER = "llmswitch-test-"  # how the names of the working folders begin
LEFTOVER_S = 86400.0  # a folder this old is no longer in use
LATE_S = 3.0  # a request is recorded when it has ended, which can be just after the tool has
POLL_S = 0.1
ANSWER_S = 60.0  # for the end of an answer after the relay's own limit for its beginning
WAITED_MS = 100  # shorter waits are not noticeable
SIDE_ROLE = "quick"  # gets what tools ask by themselves, for example a title; see ToolCommand.side_requests

_TEST_AGAIN = "그다음 이 명령으로 다시 시험하세요:\n  llm test"
_FIND_CAUSE = "이 명령으로 원인을 찾으세요:\n  llm check"
_NO_TIME = (
    "위에 문제가 표시되어 있으면 그것을 먼저 고치세요.\n"
    "표시된 문제가 없으면 답이 늦었을 뿐입니다. " + _FIND_CAUSE + "\n" + _TEST_AGAIN
)
_INSTALL = "이 명령으로 도구 설정을 다시 설치하세요:\n  llm install"
_FIND_BYPASS = "이 명령의 14번(중계기 우회)에서 어느 설정인지 확인하세요:\n  llm check"

Record = dict[str, Any]


class _RelayGone(Exception):
    """The relay does not tell its status (any more)."""


def run_tools(
    cfg: Config,
    *,
    run: RunCommand = proc.run,
    relay: Callable[[], RelayStatus] = daemon.status,
    address: str = ADDRESS,
    clock: Callable[[], float] = time.monotonic,
    which: Callable[[str], str | None] = shutil.which,
) -> list[Finding]:
    """Ask every installed tool one question per role. Takes ``TOTAL_S`` at most."""
    _remove_leftovers()
    with httpx.Client(base_url=address, trust_env=False, timeout=10) as client:
        trouble = _relay_trouble(relay(), client)
        if trouble is not None:
            return [trouble]
        test = _ToolTest(cfg, run, client, clock, which)
        with ThreadPoolExecutor(len(TOOLS)) as pool:
            running = [pool.submit(test.ask_all, tool) for tool in TOOLS]
            try:
                answers = [future.result() for future in running]
            except BaseException:  # Ctrl+C reaches only this thread
                proc.kill_all()
                raise
    if all(result.status == SKIPPED for results in answers for result in results):
        return [Finding(FAIL, "도구", NO_TOOLS % ", ".join(TOOLS), GET_TOOL)]
    return [finding for tool, results in zip(TOOLS, answers, strict=True) for finding in joined(tool, results)]


def _relay_trouble(status: RelayStatus, client: httpx.Client) -> Finding | None:
    if not status.running:
        return Finding(FAIL, "중계기", status.message, START_RELAY)
    try:
        _read_status(client)
    except _RelayGone:
        return Finding(FAIL, "중계기", "중계기가 켜져 있지만 상태를 알려주지 않습니다.", START_AGAIN)
    return None


def _read_status(client: httpx.Client) -> dict[str, Any]:
    try:
        return _status_of(client.get("/api/status"))
    except httpx.HTTPError as exc:
        raise _RelayGone from exc


def _status_of(response: httpx.Response) -> dict[str, Any]:
    try:
        status = response.raise_for_status().json()
    except (httpx.HTTPError, ValueError) as exc:
        raise _RelayGone from exc
    if not isinstance(status, dict) or not {"models", "recent"} <= status.keys():
        raise _RelayGone
    return status


def _remove_leftovers() -> None:
    """Folders of earlier runs that could not be removed, because a tool was still at work in them."""
    for path in Path(tempfile.gettempdir()).glob(FOLDER + "*"):
        with contextlib.suppress(OSError):
            if path.is_dir() and not path.is_symlink() and time.time() - path.stat().st_mtime > LEFTOVER_S:
                shutil.rmtree(path, onexc=_remove_protected)


def _remove_protected(remove: Callable[..., object], path: str, error: BaseException) -> None:
    """Git protects its files against writing, which on Windows keeps them from being removed."""
    if remove in (os.unlink, os.rmdir):
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IRWXU)
            remove(path)


def _new_canary() -> str:
    return "LLMSWITCH-TEST-" + secrets.token_hex(8)


class _ToolTest:
    """Used by one thread per tool."""

    def __init__(
        self,
        cfg: Config,
        run: RunCommand,
        client: httpx.Client,
        clock: Callable[[], float],
        which: Callable[[str], str | None],
    ) -> None:
        self._cfg = cfg
        self._run = run
        self._client = client
        self._clock = clock
        self._which = which
        self._deadline = clock() + TOTAL_S

    def ask_all(self, tool: str) -> list[Result]:
        """One result per role, named in ``who``. What stops the first question would stop the others too."""
        roles = COMMANDS[tool].roles
        results: list[Result] = []
        with tempfile.TemporaryDirectory(prefix=FOLDER, ignore_cleanup_errors=True) as folder:
            # Without git the tools only lose their project folder; nothing here depends on it.
            self._run(["git", "init", "-q"], cwd=Path(folder), timeout=30)
            for number, role in enumerate(roles):
                try:
                    result = self._ask(tool, role, Path(folder))
                except _RelayGone:
                    detail = "중계기가 시험 도중 꺼졌거나 응답하지 않습니다."
                    return results + [Result(left, FAIL, detail, START_RELAY) for left in roles[number:]]
                if result is None:
                    return results + self._missing(tool, roles[number:])
                results.append(result)
        return results

    def _ask(self, tool: str, role: str, folder: Path) -> Result | None:
        """None when the tool or its launcher is not on this PC."""
        left = self._deadline - self._clock()
        if left < LEAST_S:
            detail = "시험 전체에 정해 둔 시간 %d분을 앞의 시험이 다 써서 묻지 못했습니다." % (TOTAL_S // 60)
            return Result(role, UNKNOWN, detail, _NO_TIME)
        canary = _new_canary()
        timeout = min(RUN_S, left)
        command = COMMANDS[tool]
        result = self._run(command.argv(role), cwd=folder, timeout=timeout, input_text=QUESTION % canary)
        if result.error.startswith("command not found"):
            return None
        # The exit code of a launcher does not tell: cmd.exe ends with 1 for a missing program as for other errors.
        if result.returncode and command.starts and self._which(command.starts) is None:
            return None
        if result.timed_out and timeout < RUN_S:
            detail = "시험 전체에 정해 둔 시간 %d분이 다 되어 %d초 만에 멈췄습니다. 더 기다리면 답했을 수도 있습니다."
            return Result(role, UNKNOWN, detail % (TOTAL_S // 60, timeout), _NO_TIME)
        records, status = self._find(canary, tool, role)
        if not result.ok or not command.answer(result.stdout):
            return _failed(tool, role, result, timeout, _without_side(tool, role, records)[0])
        return self._judge(tool, role, records, status)

    def _missing(self, tool: str, roles: tuple[str, ...]) -> list[Result]:
        command = COMMANDS[tool]
        if command.starts and self._which(command.starts):
            detail = "%s 명령을 찾을 수 없습니다. 이 명령은 llm install이 만듭니다." % command.argv("lead")[0]
            fix = _INSTALL + "\n그다음 터미널(명령 창)을 모두 닫고 새로 여세요."
            return [Result(role, FAIL, detail, fix) for role in roles]
        detail = "이 PC에서 %s 명령을 찾을 수 없습니다. 쓰지 않는 도구라면 할 일이 없습니다." % command.program
        return [Result("", SKIPPED, detail)]

    def _find(self, canary: str, tool: str, role: str) -> tuple[list[Record], dict[str, Any]]:
        """The relay's records of one question, and the status they came with.

        Looks until the question itself was answered in its role. Anything else, such as a title, can come first.
        """
        until = time.monotonic() + LATE_S
        while True:
            status = _read_status(self._client)
            records = [record for record in status["recent"] if record["canary"] == canary]
            arrived = any(_is_from(record, tool, role) for record in _answers(tool, records))
            if arrived or time.monotonic() >= until:
                return records, status
            time.sleep(POLL_S)

    def _judge(self, tool: str, role: str, records: list[Record], status: dict[str, Any]) -> Result:
        """The tool has an answer. Did it come through the relay, from the right place, with the right question?"""
        answers = _answers(tool, records)
        others = [record for record in records if not _is_from(record, tool, role, SIDE_ROLE)]
        if not answers:
            asked = [record for record in records if not _is_side(record, tool)]
            if role == SIDE_ROLE and not others and not asked and any(map(_is_answer, records)):
                return _unclear(role, len(records))
            if role == SIDE_ROLE and asked:
                return _bypass(role, asked, False)  # it offered tools, so it is the question and it failed
            return _bypass(role, *_without_side(tool, role, records))
        expected = [record for record in answers if _is_from(record, tool, role)]
        if others or not expected:
            seen = dict.fromkeys(_place(record, tool) for record in others or answers)
            detail = "%s 역할로 물었는데 중계기에는 다음으로 왔습니다: %s" % (role, ", ".join(seen))
            return Result(role, WARN, detail, _INSTALL)
        models = {model["name"]: model["translate"] for model in status["models"]}
        problems: dict[str, str] = {}  # what is wrong -> what to do
        routes: dict[str, None] = {}
        for record in expected:
            model = record["model"]
            spec = self._cfg.models.get(model)
            english = models.get(model, spec is not None and spec.translate)
            if record["fallback_from"]:
                detail = "지정된 %s 모델이 답하지 않아 %s 모델이 대신 답했습니다." % (record["fallback_from"], model)
                fix = "%s\n이 역할을 답한 모델로 바꾸려면:\n  llm set %s %s" % (_FIND_CAUSE, role, bare(model))
                problems[detail] = fix
            wrong = _wrong_language(record, english)
            if wrong:
                problems[wrong % model] = "이 명령으로 영어 변환을 점검하세요:\n  llm translate --check"
            sent = "영어로 바꿔" if english else "한국어 그대로"
            routes["%s 역할 → %s 모델. 질문은 %s 보냈습니다." % (role, model, sent)] = None
        if problems:
            return Result(role, WARN, paragraphs(*problems), paragraphs(*dict.fromkeys(problems.values())))
        return Result(role, OK, paragraphs(*routes))


def _is_from(record: Record, tool: str, *roles: str) -> bool:
    return record["tool"] == tool and record["role"] in roles


def _is_side(record: Record, tool: str) -> bool:
    """A request that can be what the tool asked by itself. An older relay does not say, so it counts as one."""
    return _is_from(record, tool, SIDE_ROLE) and not record.get("tools")


def _is_answer(record: Record) -> bool:
    return record["status"] == 200 and not record["error"]


def _answers(tool: str, records: list[Record]) -> list[Record]:
    """The relay's complete answers to the question itself.

    What a tool asks ``SIDE_ROLE`` by itself has the same canary, so requests to that role count only when there are
    more of them than the tool sends by itself. A request that offered tools is never one of those: a title has none.
    """
    answers = [record for record in records if _is_answer(record)]
    side = [record for record in answers if _is_side(record, tool)]
    if len(side) > COMMANDS[tool].side_requests:
        return answers
    return [record for record in answers if record not in side]


def _without_side(tool: str, role: str, records: list[Record]) -> tuple[list[Record], bool]:
    """The records that can be the question, and whether there were others, which the tool asked by itself."""
    if role == SIDE_ROLE or not COMMANDS[tool].side_requests:
        return records, False
    kept = [record for record in records if not _is_side(record, tool)]
    return kept, len(kept) < len(records)


def _bypass(role: str, tried: list[Record], side: bool) -> Result:
    """The tool has an answer that is not from the relay. ``tried``: failed requests that can be the question."""
    if tried:
        detail = (
            "중계기 우회: 도구는 답했지만 중계기는 이 질문에 제대로 답하지 못했습니다. "
            "다른 서버가 대신 답한 것으로 보입니다."
        )
        reasons = [record["error"] for record in tried if record["error"]]
        if reasons:
            detail += " 중계기에 남은 이유: %s" % reasons[0]
        return Result(role, FAIL, detail, paragraphs(_FIND_BYPASS, _INSTALL))
    detail = "중계기 우회: 도구는 답했지만 중계기에는 이 질문의 기록이 없습니다. 다른 서버로 바로 보낸 것입니다."
    if side:
        detail += " 대화 제목처럼 도구가 따로 보내는 작은 요청(%s 역할)만 중계기로 왔습니다." % SIDE_ROLE
    return Result(role, FAIL, detail, paragraphs(_INSTALL, "그래도 같으면 " + _FIND_BYPASS))


def _unclear(role: str, count: int) -> Result:
    detail = (
        "질문이 중계기를 거쳤는지 구분할 수 없습니다. 이 도구는 대화 제목 같은 작은 요청도 스스로 %s 역할로 보낼 수 "
        "있는데, 중계기에 온 %s 역할 요청이 %d개뿐입니다. 이것만으로는 문제가 아니며, "
        "llm check의 14번(중계기 우회)에 문제가 나오지 않으면 무해합니다." % (role, role, count)
    )
    fix = "이 명령의 14번(중계기 우회)에 문제가 나오는지 확인하세요. 나오지 않으면 할 일이 없습니다:\n  llm check"
    return Result(role, UNKNOWN, detail, fix)


def _failed(tool: str, role: str, result: ProcResult, timeout: float, records: list[Record]) -> Result:
    """The tool gave no answer. Its output may hold a key or the user's text, so it is not repeated."""
    if result.error:
        detail = "도구를 시작하지 못했습니다."
    elif result.timed_out:
        detail = "%d초 안에 답이 오지 않아 멈췄습니다." % timeout
    elif result.returncode:
        detail = "도구가 오류로 끝났습니다(종료 코드 %d)." % result.returncode
    else:
        detail = "도구가 끝났지만 답이 없습니다."
    # When this test ended the tool, the relay only noted that the tool left: in the answer (200) or before it (499).
    ours = (200, 499) if result.timed_out else (499,)
    reasons = [record["error"] for record in records if record["error"] and record["status"] not in ours]
    if reasons:
        detail += " 중계기에 남은 이유: %s" % reasons[0]
    elif records:
        detail += " 질문은 중계기에 도착했지만 모델의 답이 늦었습니다." if result.timed_out else ""
    else:
        detail += " 질문이 중계기에 도착하지 않았습니다."
    if role == "review" and result.timed_out and records and not reasons:
        detail += " review는 다른 모델에 넘기지 않고 %d분까지 기다리므로, 고장이 아니라 느린 것일 수 있습니다."
        return Result(role, UNKNOWN, detail % (REVIEW_WAIT_S // 60), _FIND_CAUSE)
    show = "echo hello | %s" % " ".join(COMMANDS[tool].argv(role))
    return Result(
        role, FAIL, detail, paragraphs(_FIND_CAUSE, "도구가 직접 보여 주는 오류는 이렇게 볼 수 있습니다:\n  " + show)
    )


def _place(record: Record, tool: str) -> str:
    place = "%s 역할" % record["role"] if record["role"] else "%s 모델(역할 없이 직접 지정)" % record["requested"]
    return place if record["tool"] == tool else "%s 도구의 %s" % (record["tool"], place)


def _wrong_language(record: Record, english: bool) -> str:
    """What is wrong with the language the model was asked in, with room for its name, or ""."""
    sent = record["input"]
    if not english:
        return (
            "%s 모델은 원문을 받아야 하는데 영어로 바뀐 질문을 받았습니다." if sent in ("translated", "cached") else ""
        )
    if sent in ("failed", "hangul-left") or record["hangul_left"]:
        return "%s 모델에는 영어로 바꿔 보내야 하는데 변환이 안 되어 한국어가 그대로 갔습니다."
    if sent not in ("translated", "cached"):
        return "%s 모델에는 영어로 바꿔 보내야 하는데 질문을 바꾸지 않았습니다."
    return ""


# ---- many questions at once


def run_parallel(
    cfg: Config,
    n: int,
    *,
    relay: Callable[[], RelayStatus] = daemon.status,
    address: str = ADDRESS,
    clock: Callable[[], float] = time.monotonic,
) -> list[Finding]:
    """Send ``n`` streaming questions at the same time, the way omo does, and see how the relay copes."""
    if not 1 <= n <= MAX_PARALLEL:
        detail = "한 번에 보낼 질문 수는 1에서 %d 사이여야 합니다." % MAX_PARALLEL
        return [Finding(FAIL, "동시 질문", detail, "예를 들어 이렇게 실행하세요:\n  llm test --parallel 24")]
    with httpx.Client(base_url=address, trust_env=False, timeout=10) as client:
        trouble = _relay_trouble(relay(), client)
    if trouble is not None:
        return [trouble]
    return asyncio.run(_send_all(n, address, clock, cfg.total_wait_s))


@dataclass(frozen=True)
class _Outcome:
    canary: str
    first_s: float = 0.0  # until the first output
    problem: str = ""  # Korean; "" for a complete answer
    timed_out: bool = False  # ended from here; the relay's record knows no better reason


class _Watch:
    """Looks at the relay's status while the questions run: it lists only the newest 100 requests."""

    def __init__(self, client: httpx.AsyncClient, canaries: list[str]) -> None:
        self._client = client
        self._canaries = set(canaries)
        self.records: dict[str, Record] = {}
        self.most_running = 0

    async def look(self) -> None:
        try:
            status = _status_of(await self._client.get("/api/status", timeout=10))
        except httpx.HTTPError, _RelayGone:  # busy; the next look counts
            return
        self.most_running = max(self.most_running, sum(model["running"] for model in status["models"]))
        self.records |= {record["canary"]: record for record in status["recent"] if record["canary"] in self._canaries}

    async def keep_looking(self) -> None:
        while True:
            await self.look()
            await asyncio.sleep(POLL_S)

    async def finish(self) -> None:
        until = time.monotonic() + LATE_S
        await self.look()
        while len(self.records) < len(self._canaries) and time.monotonic() < until:
            await asyncio.sleep(POLL_S)
            await self.look()


async def _send_all(n: int, address: str, clock: Callable[[], float], wait_s: float) -> list[Finding]:
    questions = [(_new_canary(), role) for role in ["lead", *islice(cycle(("build", "quick", "review")), n - 1)]]
    limits = httpx.Limits(max_connections=None)
    async with httpx.AsyncClient(base_url=address, trust_env=False, timeout=None, limits=limits) as client:
        watch = _Watch(client, [canary for canary, _ in questions])
        looking = asyncio.create_task(watch.keep_looking())
        try:
            limits_s = {"review": max(wait_s, REVIEW_WAIT_S) + ANSWER_S}
            sending = (
                _send(client, canary, role, clock, limits_s.get(role, wait_s + ANSWER_S)) for canary, role in questions
            )
            outcomes = await asyncio.gather(*sending)
        finally:
            looking.cancel()
        await watch.finish()
    return [_summary(outcomes, watch.records), *_load_findings(outcomes, watch)]


async def _send(
    client: httpx.AsyncClient, canary: str, role: str, clock: Callable[[], float], limit_s: float
) -> _Outcome:
    body = {"model": role, "messages": [{"role": "user", "content": QUESTION % canary}], "stream": True}
    started = clock()
    first_s = None
    try:
        async with (
            asyncio.timeout(limit_s),
            client.stream("POST", "/omo/v1/chat/completions", json=body) as response,
        ):
            if response.status_code != 200:
                return _Outcome(canary, problem="중계기가 오류 %d번으로 답했습니다." % response.status_code)
            async for event in parse_sse(response.aiter_bytes()):
                if OPENAI.error_status(event) is not None:
                    return _Outcome(canary, problem="답이 나오던 도중 끊겼습니다.")
                if first_s is None and OPENAI.has_output(event):
                    first_s = clock() - started
    except TimeoutError:
        return _Outcome(canary, problem="%g초 안에 답이 끝나지 않았습니다." % limit_s, timed_out=True)
    except httpx.HTTPError:
        return _Outcome(canary, problem="중계기와 연결이 끊겼습니다.")
    return _Outcome(canary, problem="답이 없습니다.") if first_s is None else _Outcome(canary, first_s)


def _summary(outcomes: list[_Outcome], records: dict[str, Record]) -> Finding:
    n = len(outcomes)
    title = "동시 질문 %d개" % n
    times = [outcome.first_s for outcome in outcomes if not outcome.problem]
    detail = "%d개 중 %d개가 답을 받았습니다." % (n, len(times))
    if times:
        detail += " 첫 응답까지 중앙값 %.1f초, 최댓값 %.1f초." % (statistics.median(times), max(times))
    if len(times) == n:
        return Finding(OK, title, detail)
    recorded = {canary: record["error"] for canary, record in records.items()}
    reasons = Counter(
        (not outcome.timed_out and recorded.get(outcome.canary)) or outcome.problem
        for outcome in outcomes
        if outcome.problem
    )
    listed = ["- %s (%d개)" % reason for reason in reasons.most_common(5)]
    fix = (
        "%s\n서버가 한 번에 이만큼 받지 못하는 것일 수도 있습니다. 수를 줄여 다시 시험하세요:\n  llm test --parallel %d"
    )
    return Finding(FAIL, title, paragraphs(detail, "실패한 이유:", *listed), fix % (_FIND_CAUSE, max(1, n // 2)))


def _load_findings(outcomes: list[_Outcome], watch: _Watch) -> list[Finding]:
    n, answered = len(outcomes), {outcome.canary for outcome in outcomes if not outcome.problem}
    records = list(watch.records.values())
    waited = sum(record["wait_ms"] >= WAITED_MS for record in records)
    queue = "빈자리를 기다린 질문은 없습니다."
    if waited:
        queue = (
            "%d개는 빈자리가 날 때까지 기다렸습니다. 모델마다 한 번에 보내는 수에 한도가 있어서 정상입니다." % waited
        )
    detail = "중계기가 한 번에 처리한 요청은 최대 %d개입니다. %s" % (watch.most_running, queue)
    findings = [Finding(OK, "동시 처리", detail)]

    replaced = Counter(
        (record["fallback_from"], record["model"])
        for record in records
        if record["fallback_from"] and record["canary"] in answered
    )
    if replaced:
        listed = ", ".join("%s → %s %d개" % (*pair, count) for pair, count in replaced.most_common())
        detail = "지정된 모델이 답하지 않아 다른 모델이 대신 답한 질문이 %d개 있습니다: %s" % (replaced.total(), listed)
        findings.append(Finding(WARN, "대체 모델", detail, _FIND_CAUSE))
    else:
        findings.append(Finding(OK, "대체 모델", "다른 모델이 대신 답한 질문은 없습니다."))
    if len(records) < n:
        detail = "%d개는 중계기 기록에서 찾지 못해 기다림과 대체 여부를 세지 못했습니다." % (n - len(records))
        findings.append(Finding(UNKNOWN, "중계기 기록", detail))
    return findings
