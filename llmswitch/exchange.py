"""One request of a tool: find its models, wait for a slot, ask one model after the other, pass on the answer."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import traceback
import uuid
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote

import httpx
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from llmswitch import answercheck, network
from llmswitch.answercheck import AnswerCheck
from llmswitch.anthropic.dialect import ANTHROPIC, CONVERTING
from llmswitch.config import Config, ModelSpec
from llmswitch.dialect import BadRequest, Dialect, UpstreamRequest
from llmswitch.feed import Feed
from llmswitch.keys import KeyProblem, usable_key
from llmswitch.limiter import LimitTimeout
from llmswitch.records import Record
from llmswitch.relay import Relay
from llmswitch.router import Route, UnknownModel, resolve
from llmswitch.translate.sse import split_events
from llmswitch.translation import Question

MAX_BODY = 64 * 2**20
TOO_LARGE = "요청이 너무 큽니다. 한 번에 %dMB까지 보낼 수 있습니다." % (MAX_BODY // 2**20)
WHOLE_ANSWER_S = 600.0  # waiting and all attempts together, for an answer that is not streamed
KEEPALIVE_S = 15.0
TICK_S = 0.25  # how often the check of an answer looks at the clock
WRITE_S = 600.0  # a paused terminal window may stop a tool from reading for minutes
LINGER_S = 0.2  # for what a server sends after the closing event
RETRY_AFTER_S = 10
TAIL = 8192  # bytes at the end of a stream that are searched for the token count and for how it ended
MAX_NAME = 100  # characters of an unknown model name that are recorded

_EVENT_ENDS = (b"\n\n", b"\r\n\r\n", b"\r\r")
_BROKEN = (httpx.HTTPError, OSError)  # no connection, or one that was cut
_CANARY_RE = re.compile(rb"LLMSWITCH-TEST-[0-9A-Fa-f]{1,64}")
# How servers say that a question is longer than the model can take: vLLM, SGLang, DeepInfra, Anthropic.
_TOO_LONG_RE = re.compile(
    rb"context[ _](?:length|window)|maximum model length|(?:prompt|input) (?:is )?too long", re.IGNORECASE
)
_JSON = [(b"content-type", b"application/json")]
# Headers of the model server that describe its own connection, or that its answer no longer fits.
_DROPPED = frozenset(
    "connection keep-alive proxy-authenticate proxy-connection te trailer transfer-encoding upgrade "
    "content-length content-encoding set-cookie server date alt-svc".split()
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reply:
    """A whole answer. ``error`` is the line for the record: Korean, without text of the server or the tool."""

    status: int
    body: bytes
    headers: list[tuple[bytes, bytes]] = field(default_factory=lambda: _JSON)
    error: str = ""
    failed: bool = False  # the model is at fault: count it, and let the next one try
    own: bool = False  # in the relay's words, not in those of the model's server

    @property
    def too_long(self) -> bool:
        """Whether the server refused the question for its length, which a model with a longer context may not."""
        return self.status in (400, 413) and not self.own and _TOO_LONG_RE.search(self.body) is not None


class _Refused(Exception):
    """The request cannot be served, whichever model is asked."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Exchange:
    def __init__(self, relay: Relay, dialect: Dialect, tool: str, scope: Scope, receive: Receive, send: Send) -> None:
        self._relay = relay
        self._dialect = dialect  # the tool's; see _ask for the server's
        self._receive = receive
        self._send = send
        self._headers = Headers(scope=scope)
        self._arrived = time.monotonic()
        self._started = False  # the tool has got a status line
        self._complete = False  # it has got a whole stream; whoever hangs up now does no harm
        self._ended = False
        self._stopped_by = "중계기를 멈췄습니다."
        self._rec = Record(ts=time.time(), id=uuid.uuid4().hex[:12], tool=tool)
        self._asked: list[str] = []  # the models, in order

    # ---- lifecycle

    async def run(self) -> None:
        """Serve the request. Whatever happens, its slot is free and its record is kept when this returns."""
        with self._relay.busy():
            work = asyncio.create_task(self._work())
            try:
                await asyncio.wait({work})
            finally:  # also when the relay is being stopped
                if not work.done():
                    work.cancel()
                    await asyncio.wait({work})
                if work.cancelled() and not self._complete:
                    self._rec.status = self._rec.status or 499
                    self._rec.error = "답이 끝나기 전에 " + self._stopped_by
                self._rec.total_ms = self._ms()
                self._relay.records.add(self._rec)

    async def _work(self) -> None:
        watcher: asyncio.Task[None] | None = None
        try:
            raw = await self._read_body()
            watcher = asyncio.create_task(self._watch(asyncio.current_task()))
            reply = await self._answer(raw)
        except _Refused as exc:
            reply = self._own_reply(exc.status, exc.message)
        except BadRequest as exc:
            reply = self._own_reply(400, str(exc))
        except Exception as exc:
            _log_mistake(exc)
            reply = self._own_reply(500, "중계기 안에서 오류가 났습니다. 중계기 기록(relay.log)을 확인하세요.")
        try:
            if reply is not None:
                await self._reply(reply)
            await self._end()
        finally:
            if watcher is not None:
                watcher.cancel()

    async def _read_body(self) -> bytes:
        parts = []
        size = 0
        while True:
            message = await self._receive()
            if message["type"] == "http.disconnect":
                raise self._gone()
            parts.append(message.get("body", b""))
            size += len(parts[-1])
            if size > MAX_BODY:
                raise _Refused(413, TOO_LARGE)
            if not message.get("more_body"):
                return b"".join(parts)

    async def _watch(self, work: asyncio.Task[Any] | None) -> None:
        """Cancel everything, the upstream call included, once the tool hangs up."""
        while (await self._receive())["type"] != "http.disconnect":
            pass
        if not self._ended and work is not None:
            self._gone()
            work.cancel()

    def _gone(self, how: str = "도구가 연결을 끊었습니다.") -> asyncio.CancelledError:
        """Note that the tool takes no more. Raising the result ends the request like any other hang-up."""
        self._stopped_by = how
        return asyncio.CancelledError()

    def _ms(self) -> int:
        return int((time.monotonic() - self._arrived) * 1000)

    # ---- sending to the tool

    async def _start(self, status: int, headers: list[tuple[bytes, bytes]]) -> None:
        self._rec.status = status
        if self._rec.model:
            headers = [*headers, (b"x-llmswitch-model", quote(self._rec.model, safe="/:@+ ").encode("ascii"))]
        self._started = True
        await self._put({"type": "http.response.start", "status": status, "headers": headers})

    async def _write(self, data: bytes) -> None:
        await self._put({"type": "http.response.body", "body": data, "more_body": True})

    async def _end(self) -> None:
        self._ended = True
        await self._put({"type": "http.response.body", "body": b"", "more_body": False})

    async def _put(self, message: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(WRITE_S):
                await self._send(message)
        except TimeoutError:
            raise self._gone("도구가 오랫동안 답을 받아 가지 않아 연결을 끊었습니다.") from None

    async def _reply(self, reply: Reply) -> None:
        self._rec.error = reply.error
        if self._started:
            await self._write(self._dialect.error_event(reply.error))
            return
        await self._start(reply.status, [*reply.headers, (b"content-length", b"%d" % len(reply.body))])
        await self._write(reply.body)

    def _own_reply(self, status: int, message: str, *, error: str = "", failed: bool = False) -> Reply:
        """An error in the relay's own words."""
        headers = [*_JSON, (b"retry-after", b"%d" % RETRY_AFTER_S)] if status == 503 else _JSON
        return Reply(status, self._dialect.error(status, message), headers, error or message, failed, own=True)

    # ---- choosing the model

    async def _answer(self, raw: bytes) -> Reply | None:
        """Ask the candidates in turn. None when the answer has been sent already."""
        body = _parse(raw)
        canaries = _CANARY_RE.findall(raw)
        if canaries:  # the newest message comes last
            self._rec.canary = canaries[-1].decode("ascii")
        self._rec.tools = bool(body.get("tools"))
        requested = body.get("model")
        if not isinstance(requested, str):
            raise _Refused(400, "요청에 모델 이름(model)이 없습니다.")
        # Half a surrogate pair could not be written to the record.
        self._rec.requested = requested[:MAX_NAME].encode("utf-8", "replace").decode("utf-8")

        relay = self._relay
        relay.reload_if_changed()
        cfg = relay.cfg  # a config saved from here on is for the next request
        if self._dialect.model_name(requested) not in cfg.models:
            requested = self._rec.requested  # a name this long cannot be right, and the answer repeats it
        requested = self._dialect.model_name(requested)
        try:
            route = resolve(requested, cfg, relay.state, relay.health, time.monotonic())
        except UnknownModel as exc:
            raise _Refused(404, str(exc)) from None
        self._rec.role = route.role
        assigned = relay.state.roles[route.role] if route.role else requested
        streaming = body.get("stream") is True
        deadline = self._arrived + (cfg.total_wait_s if streaming else WHOLE_ANSWER_S)

        reply = await self._ask_in_turn(cfg, route, assigned, body, deadline)
        if reply is None or not reply.own or reply.status not in (502, 503) or len(self._asked) < 2:
            return reply  # other words of the relay, such as those about a refused key, are about one model
        message = "%s 역할에 지정된 모델은 %s입니다. %s 모델에 차례로 물었지만 답한 모델이 없습니다. 마지막 이유: %s"
        message %= (route.role, assigned, ", ".join(self._asked), reply.error)
        if reply.status == 503 and streaming:
            message += (
                " 모델이 느린 날에는 config.toml의 first_output_timeout_s(다음 모델로 넘어가기 전에 기다리는 시간, "
                "지금 %g초)를 늘리세요." % cfg.first_output_timeout_s
            )
        return self._own_reply(reply.status, message)

    async def _ask_in_turn(
        self, cfg: Config, route: Route, assigned: str, body: dict[str, Any], deadline: float
    ) -> Reply | None:
        relay = self._relay
        question = Question(relay.translation, relay.pairs, self._dialect, body)
        failure: tuple[Reply, ModelSpec] | None = None
        refusal: tuple[Reply, ModelSpec] | None = None  # because of the question's length
        own_refusal = False  # by the role's own model, which is well and can answer a shorter question
        refused_at = 0  # the longest context that was too short for the question
        missing = ""
        ready = [name for name in route.candidates if _has_key(cfg.models[name])]
        for name in route.candidates:
            spec = cfg.models[name]
            if spec.context <= refused_at:
                continue
            try:
                key = usable_key(spec)
            except KeyProblem as exc:
                missing = missing or str(exc)
                if name != assigned:
                    continue  # nobody asked for this model by name, so its key is no news
                self._asking(spec, None)
                raise _Refused(401, str(exc)) from None
            self._asking(spec, assigned if name != assigned else None)
            self._asked.append(name)
            # A model's slot is for its own work only, so the question is translated first.
            prepared, check = await question.prepare(cfg, self._rec, relay.state.translate[name], deadline)
            queued = time.monotonic()
            try:
                ticket = await relay.limiter.acquire(name, route.role, deadline)
            except LimitTimeout as exc:
                return self._own_reply(503, "%s 잠시 뒤 다시 시도하세요." % exc)
            finally:
                self._rec.wait_ms += int((time.monotonic() - queued) * 1000)
            try:
                # Whoever could take over gets a chance in time. Without anyone else, a slow answer is better than none.
                last = next((other for other in reversed(ready) if cfg.models[other].context > refused_at), None)
                patience = math.inf if name == last else cfg.first_output_timeout_s
                reply, english = await self._ask(cfg, spec, key, question, prepared, deadline, patience, check)
            finally:
                ticket.release()  # before the next model's slot is asked for
            if english is not None:
                await self._correct(cfg, english)
            elif check and reply is not None and reply.status < 300:
                reply = await self._corrected(cfg, reply)
            if reply is None:
                return None
            if reply.too_long:
                own_refusal = own_refusal or name == assigned
                if refusal is None or name == assigned:
                    refusal = reply, spec
                refused_at = max(refused_at, spec.context)
                continue
            if not reply.failed and (reply.status < 400 or not own_refusal):
                return reply
            failure = reply, spec
            if reply.failed:
                relay.health.record(name, False, None, time.monotonic())
        # A tool tries again after a failure, but shortens the conversation when it hears that it is too long. So the
        # refusal of the role's own model has the last word, and that of a smaller model that stood in has not.
        last_word = refusal if own_refusal else failure or refusal
        if last_word is None:
            raise _Refused(401, missing)
        reply, spec = last_word
        self._asking(spec, assigned if spec.name != assigned else None)
        return reply

    def _asking(self, spec: ModelSpec, fallback_from: str | None) -> None:
        self._rec.model = spec.name
        self._rec.upstream_model = spec.model_id
        self._rec.fallback_from = fallback_from

    # ---- one attempt

    async def _ask(
        self,
        cfg: Config,
        spec: ModelSpec,
        key: str,
        question: Question,
        body: dict[str, Any],
        deadline: float,
        patience: float,
        check: bool,
    ) -> tuple[Reply | None, AnswerCheck | None]:
        """Ask one model. For Claude Code again in another form, when the server refused only the form of the request.

        The model gets ``patience`` seconds to begin a stream. Returns the same as ``_stream``.
        """
        support = self._relay.messages_support
        wire = self._dialect  # the one this server understands
        if wire is ANTHROPIC and not support.expected(spec.provider):
            wire = CONVERTING
        while True:
            request = wire.request(body, spec, key, self._headers)
            question.inspect(request.content, self._rec, moved=wire.moves_texts)
            self._rec.limit, self._rec.output = request.limit, spec.output
            english = None
            if body.get("stream") is True:
                reply, english = await self._stream(cfg, spec, key, wire, request, deadline, patience, check)
            else:
                reply = await self._whole(spec, key, wire, request, deadline)
            if reply is None or wire is not ANTHROPIC:
                return reply, english
            if reply.status in (404, 405):
                reply = await self._without_messages(cfg, spec, key, reply, deadline, patience)
                if reply is not None:
                    return reply, english
                wire = CONVERTING
                continue
            other = ANTHROPIC.without_refused_thinking(body, reply.body) if reply.status == 400 else None
            if other is None:
                return reply, english
            body = other

    async def _without_messages(
        self, cfg: Config, spec: ModelSpec, key: str, refusal: Reply, deadline: float, patience: float
    ) -> Reply | None:
        """After a 404 or 405 from /messages: None when only that address is missing, else what to tell the tool.

        ``refusal`` is passed on unless the server failed in a way that may be gone with the next request.
        A tool tries again after such a failure, but takes a 404 for a model that does not exist.
        """
        began = time.monotonic()
        until = min(began + patience, deadline)
        while True:
            left = until - time.monotonic()
            try:
                async with asyncio.timeout(left):
                    probe = await self._relay.messages_support.probe(spec, key, left)
            except TimeoutError:
                return self._no_start(cfg, spec, began, until, deadline)
            if probe.works:
                return None
            if not isinstance(probe.failure, TimeoutError):
                break
            # Another request with less time had begun this probe, or the two limits ended at the same moment.
        if probe.failure is not None:
            return self._unreachable(spec, probe.failure)
        if probe.response is None:
            return refusal
        problem, _ = self._read_whole(spec, key, CONVERTING, probe.response)
        passing = problem is not None and (problem.status == 429 or problem.status >= 500)
        return problem if passing else refusal

    async def _whole(
        self, spec: ModelSpec, key: str, wire: Dialect, request: UpstreamRequest, deadline: float
    ) -> Reply:
        client = self._relay.client
        outgoing = client.build_request("POST", request.url, content=request.content, headers=request.headers)
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                response = await network.send(client, outgoing)
        except TimeoutError:
            return self._too_late(deadline)
        except _BROKEN as exc:
            return self._unreachable(spec, exc)
        problem, body = self._read_whole(spec, key, wire, response)
        if problem is not None:
            return problem
        self._relay.health.record(spec.name, True, None, time.monotonic())
        self._rec.first_ms = self._ms()
        self._note_length(body)
        return Reply(response.status_code, body, _passed_on(response))

    def _note_length(self, end: bytes) -> None:
        """How long the answer became, from its end, and whether it was cut there."""
        rec = self._rec
        rec.out_tokens = self._dialect.output_tokens(end)
        # vLLM up to 0.30 calls a tool call finished that it cut in the middle: then only the count tells.
        rec.cut = self._dialect.is_cut(end) or 0 < rec.limit <= rec.out_tokens

    def _read_whole(
        self, spec: ModelSpec, key: str, wire: Dialect, response: httpx.Response
    ) -> tuple[Reply | None, bytes]:
        """What is wrong with an answer that was not streamed, and the answer in the tool's format."""
        if not response.is_success:
            return self._error_reply(spec, key, response), b""
        status, body = wire.answer(response.content, self._rec.requested)
        return (self._server_error(spec, key, status, body, _JSON) if status else None), body

    async def _stream(
        self,
        cfg: Config,
        spec: ModelSpec,
        key: str,
        wire: Dialect,
        request: UpstreamRequest,
        deadline: float,
        patience: float,
        check: bool,
    ) -> tuple[Reply | None, AnswerCheck | None]:
        """Wait for the first output, then pass everything on. Only before that may another model take over.

        Returns the reason why there is no answer, or an English answer that the tool has not got yet.
        """
        client = self._relay.client
        outgoing = client.build_request("POST", request.url, content=request.content, headers=request.headers)
        began = time.monotonic()
        until = min(began + patience, deadline)
        response: httpx.Response | None = None
        reading: asyncio.Task[None] | None = None
        whole = False
        try:
            try:
                async with asyncio.timeout(until - began):
                    response = await network.send(client, outgoing, stream=True)
                    if not response.is_success:
                        return self._error_reply(spec, key, response), None
                    feed = Feed(wire.events(response.aiter_bytes(), self._rec.requested))
                    reading = asyncio.create_task(feed.fill())
                    head, problem = await self._first_output(spec, key, feed)
            except TimeoutError:
                return self._no_start(cfg, spec, began, until, deadline), None
            except _BROKEN as exc:
                return self._unreachable(spec, exc), None
            if problem is not None:
                return problem, None
            now = time.monotonic()
            self._relay.health.record(spec.name, True, int((now - began) * 1000), now)
            self._rec.first_ms = self._ms()
            await self._start(response.status_code, _passed_on(response))
            whole, english = await self._pass_on(feed, head, AnswerCheck(now) if check else None)
            return None, english
        finally:
            if response is not None and reading is not None:
                network.release(response, reading, LINGER_S if whole else 0)

    async def _first_output(self, spec: ModelSpec, key: str, feed: Feed) -> tuple[bytes, Reply | None]:
        """Everything received up to the first output, or the reason why there is none."""
        seen = b""
        while (events := await feed.take(None)) is not None:
            seen += events
            for event in split_events(events):
                status = self._dialect.error_status(event)
                if status is not None:
                    body = json.dumps(event.data, ensure_ascii=False).encode("utf-8", "backslashreplace")
                    return b"", self._server_error(spec, key, status, body, _JSON)
                if self._dialect.has_output(event):
                    return seen, None
                if self._dialect.is_complete(event.raw):
                    return b"", self._no_answer(spec)
        if feed.failure is not None:
            raise feed.failure
        return b"", self._no_answer(spec)

    async def _pass_on(self, feed: Feed, head: bytes, check: AnswerCheck | None) -> tuple[bool, AnswerCheck | None]:
        """Relay the answer to its closing event, whether or not the server then hangs up.

        Returns whether that event came, and the check when it holds an English answer back. Once the check has
        decided anything else, it is dropped and the bytes pass without a look at their events.
        """
        events: bytes | None = head
        end = b""
        closed = False
        written = time.monotonic()
        try:
            while events is not None:
                if events:
                    end = events if len(events) > TAIL else (end + events)[-TAIL:]
                    closed = self._dialect.is_complete(events)
                out = events or self._dialect.keepalive
                if check is not None:
                    now = time.monotonic()
                    out = check.feed(events, now)
                    if check.decided:
                        self._rec.answer = check.verdict
                        check = None
                    if not out and now - written >= KEEPALIVE_S:
                        out = self._dialect.keepalive
                    if out:
                        written = now
                self._complete = closed and check is None
                if out:
                    await self._write(out)
                if closed:
                    break
                events = await feed.take(KEEPALIVE_S if check is None else min(TICK_S, KEEPALIVE_S))
        finally:
            self._note_length(end)

        rest = b""
        if self._dialect.ends_in_error(end):
            self._rec.error = "답이 나오던 도중 모델 서버가 오류를 보냈습니다."
        elif not closed and (feed.failure is not None or not self._dialect.is_finished(end)):
            message = "답이 나오던 도중 모델 서버와 연결이 끊겼습니다. 다시 시도하세요."
            self._rec.error = message
            rest = self._dialect.error_event(message)
            if check is not None:  # what it holds back comes first
                rest = check.feed(rest, time.monotonic())
            elif not end.endswith(_EVENT_ENDS):  # the server stopped inside an event
                rest = b"\n\n" + rest
        if check is not None:
            rest += check.end(time.monotonic())
            if check.decided:
                self._rec.answer = check.verdict
                self._complete = not self._rec.error
                check = None
        if rest:
            await self._write(rest)
        return closed, check

    # ---- answers in the wrong language

    async def _correct(self, cfg: Config, english: AnswerCheck) -> None:
        """End a stream with the Korean translation of the answer that was held back."""
        work = asyncio.create_task(self._relay.translation.to_korean(cfg, english.text))
        try:
            while not (await asyncio.wait({work}, timeout=KEEPALIVE_S))[0]:
                await self._write(self._dialect.keepalive)
        finally:
            work.cancel()
        korean = work.result()
        self._rec.answer = "failed" if korean is None else "corrected"
        self._complete = True
        await self._write(english.finish(korean))

    async def _corrected(self, cfg: Config, reply: Reply) -> Reply:
        self._rec.answer, text = answercheck.english_text(reply.body)
        if not text:
            return reply
        korean = await self._relay.translation.to_korean(cfg, text)
        if korean is None:
            self._rec.answer = "failed"
            return reply
        self._rec.answer = "corrected"
        return replace(reply, body=answercheck.with_text(reply.body, korean))

    # ---- what went wrong

    def _too_late(self, deadline: float) -> Reply:
        """The time of a whole answer is over."""
        seconds = round(deadline - self._arrived, 1)
        return self._own_reply(503, "%g초 안에 답을 끝낸 모델이 없습니다. 잠시 뒤 다시 시도하세요." % seconds)

    def _no_start(self, cfg: Config, spec: ModelSpec, began: float, until: float, deadline: float) -> Reply:
        """The model has not begun a stream. It is at fault only when it had the time that any model gets."""
        limit, setting = cfg.first_output_timeout_s, "first_output_timeout_s"
        if until == deadline:
            limit, setting = round(deadline - self._arrived, 1), "total_wait_s"
        where = "(config.toml의 %s)" % setting if limit == getattr(cfg, setting) else ""  # not for a whole answer
        message = "%s 모델이 %g초 안에 답을 시작하지 않았습니다%s. 잠시 뒤 다시 시도하세요." % (spec.name, limit, where)
        failed = until < deadline or deadline - began >= cfg.first_output_timeout_s
        return self._own_reply(503, message, failed=failed)

    def _no_answer(self, spec: ModelSpec) -> Reply:
        return self._own_reply(502, "%s 모델의 서버가 답 없이 연결을 끝냈습니다." % spec.name, failed=True)

    def _unreachable(self, spec: ModelSpec, exc: Exception) -> Reply:
        message = "%s 모델의 서버에 연결하지 못했거나 연결이 끊겼습니다(%s)." % (spec.name, type(exc).__name__)
        return self._own_reply(502, message, failed=True)

    def _error_reply(self, spec: ModelSpec, key: str, response: httpx.Response) -> Reply:
        if response.status_code < 400:  # a redirect could lead the tool past the relay
            message = "%s 모델의 서버가 다른 주소로 가라고 답했습니다(%d). config.toml의 base_url을 확인하세요."
            return self._own_reply(502, message % (spec.name, response.status_code), failed=True)
        return self._server_error(spec, key, response.status_code, response.content, _passed_on(response))

    def _server_error(
        self, spec: ModelSpec, key: str, status: int, body: bytes, headers: list[tuple[bytes, bytes]]
    ) -> Reply:
        """The server's own error. Its words stay, because tools look for hints in them."""
        if key:  # some servers repeat the key they refuse
            body = body.replace(key.encode("ascii"), b"***")
        if status in (401, 403):
            hint = _key_hint(spec, status)
            text = body[:2000].decode("utf-8", "replace")
            return self._own_reply(status, "%s 서버의 답: %s" % (hint, text), error=hint)
        in_format = self._dialect.error_body(status, body)
        if in_format is not body:
            body = in_format
            headers = [header for header in headers if header[0] != b"content-type"] + _JSON
        error = "%s 모델의 서버가 오류 %d번으로 답했습니다." % (spec.name, status)
        return Reply(status, body, headers, error, failed=status in (404, 429) or status >= 500)


def _parse(raw: bytes) -> dict[str, Any]:
    try:
        body = json.loads(raw)
    except ValueError, RecursionError:
        body = None
    if not isinstance(body, dict):
        raise _Refused(400, "요청 내용을 읽을 수 없습니다. JSON 형식이 아닙니다.")
    return body


def _has_key(spec: ModelSpec) -> bool:
    try:
        usable_key(spec)
    except KeyProblem:
        return False
    return True


def _key_hint(spec: ModelSpec, status: int) -> str:
    name = spec.provider.api_key_env
    if not name:
        return (
            "%s 모델의 서버가 API 키를 요구합니다(%d). config.toml의 [providers.%s]에 api_key_env를 적고, "
            "그 이름의 환경 변수에 키를 넣으세요." % (spec.name, status, spec.provider.name)
        )
    return (
        "%s 모델의 서버가 요청을 거부했습니다(%d). 환경 변수 %s에 넣은 API 키가 맞는지, 이 모델을 쓸 수 있는 키인지 "
        "확인하세요. 키를 고쳤으면 중계기를 다시 시작하세요." % (spec.name, status, name)
    )


def _passed_on(response: httpx.Response) -> list[tuple[bytes, bytes]]:
    return [(name.lower(), value) for name, value in response.headers.raw if name.lower().decode() not in _DROPPED]


def _log_mistake(exc: Exception) -> None:
    """Where it happened, but not the exception's text, which may quote the request."""
    logger.error("%s\n%s", type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
