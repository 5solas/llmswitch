"""One request of a tool: find its models, wait for a slot, ask one model after the other, pass on the answer."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from starlette.types import Receive, Scope, Send

from llmswitch import network
from llmswitch.config import Config, ModelSpec
from llmswitch.dialect import Dialect, UpstreamRequest
from llmswitch.feed import Feed
from llmswitch.keys import KeyProblem, usable_key
from llmswitch.limiter import LimitTimeout
from llmswitch.records import Record
from llmswitch.relay import Relay
from llmswitch.router import UnknownModel, resolve
from llmswitch.translate.common import KEEPALIVE
from llmswitch.translate.sse import split_events

MAX_BODY = 64 * 2**20
WHOLE_ANSWER_S = 600.0  # waiting and all attempts together, for an answer that is not streamed
KEEPALIVE_S = 15.0
WRITE_S = 600.0  # a paused terminal window may stop a tool from reading for minutes
LINGER_S = 0.2  # for what a server sends after the closing event
RETRY_AFTER_S = 10
TAIL = 8192  # bytes at the end of a stream that are searched for the token count and for how it ended
MAX_NAME = 100  # characters of an unknown model name that are recorded

_EVENT_ENDS = (b"\n\n", b"\r\n\r\n", b"\r\r")
_BROKEN = (httpx.HTTPError, OSError)  # no connection, or one that was cut
_CANARY_RE = re.compile(rb"LLMSWITCH-TEST-[0-9A-Fa-f]{1,64}")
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


class _Refused(Exception):
    """The request cannot be served, whichever model is asked."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Exchange:
    def __init__(self, relay: Relay, dialect: Dialect, tool: str, scope: Scope, receive: Receive, send: Send) -> None:
        self._relay = relay
        self._dialect = dialect
        self._receive = receive
        self._send = send
        self._arrived = time.monotonic()
        self._started = False  # the tool has got a status line
        self._complete = False  # it has got a whole stream; whoever hangs up now does no harm
        self._ended = False
        self._stopped_by = "중계기를 멈췄습니다."
        self._rec = Record(ts=time.time(), id=uuid.uuid4().hex[:12], tool=tool)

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
                raise _Refused(413, "요청이 너무 큽니다. 한 번에 %dMB까지 보낼 수 있습니다." % (MAX_BODY // 2**20))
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
        return Reply(status, self._dialect.error(status, message), headers, error or message, failed)

    # ---- choosing the model

    async def _answer(self, raw: bytes) -> Reply | None:
        """Ask the candidates in turn. None when the answer has been sent already."""
        body = _parse(raw)
        canaries = _CANARY_RE.findall(raw)
        if canaries:  # the newest message comes last
            self._rec.canary = canaries[-1].decode("ascii")
        requested = body.get("model")
        if not isinstance(requested, str):
            raise _Refused(400, "요청에 모델 이름(model)이 없습니다.")
        # Half a surrogate pair could not be written to the record.
        self._rec.requested = requested[:MAX_NAME].encode("utf-8", "replace").decode("utf-8")

        relay = self._relay
        relay.reload_if_changed()
        cfg = relay.cfg  # a config saved from here on is for the next request
        if requested not in cfg.models:
            requested = self._rec.requested  # a name this long cannot be right, and the answer repeats it
        try:
            route = resolve(requested, cfg, relay.state, relay.health, time.monotonic())
        except UnknownModel as exc:
            raise _Refused(404, str(exc)) from None
        self._rec.role = route.role
        assigned = relay.state.roles[route.role] if route.role else requested
        streaming = body.get("stream") is True
        deadline = self._arrived + (cfg.total_wait_s if streaming else WHOLE_ANSWER_S)

        reply = None
        missing = ""
        for name in route.candidates:
            spec = cfg.models[name]
            try:
                key = usable_key(spec)
            except KeyProblem as exc:
                missing = missing or str(exc)
                if name != assigned:
                    continue  # nobody asked for this model by name, so its key is no news
                self._asking(spec, None)
                raise _Refused(401, str(exc)) from None
            self._asking(spec, assigned if name != assigned else None)
            queued = time.monotonic()
            try:
                ticket = await relay.limiter.acquire(name, route.role, deadline)
            except LimitTimeout as exc:
                return self._own_reply(503, "%s 잠시 뒤 다시 시도하세요." % exc)
            finally:
                self._rec.wait_ms += int((time.monotonic() - queued) * 1000)
            try:
                request = self._dialect.request(body, spec, key)
                if streaming:
                    reply = await self._stream(cfg, spec, key, request, deadline)
                else:
                    reply = await self._whole(spec, key, request, deadline)
            finally:
                ticket.release()  # before the next model's slot is asked for
            if reply is None or not reply.failed:
                return reply
            relay.health.record(name, False, None, time.monotonic())
        if reply is None:
            raise _Refused(401, missing)
        return reply

    def _asking(self, spec: ModelSpec, fallback_from: str | None) -> None:
        self._rec.model = spec.name
        self._rec.upstream_model = spec.model_id
        self._rec.fallback_from = fallback_from

    # ---- one attempt

    async def _whole(self, spec: ModelSpec, key: str, request: UpstreamRequest, deadline: float) -> Reply:
        client = self._relay.client
        outgoing = client.build_request("POST", request.url, content=request.content, headers=request.headers)
        try:
            async with asyncio.timeout(deadline - time.monotonic()):
                response = await network.send(client, outgoing)
        except TimeoutError:
            return self._too_late(deadline)
        except _BROKEN as exc:
            return self._unreachable(spec, exc)
        if not response.is_success:
            return self._error_reply(spec, key, response)
        self._relay.health.record(spec.name, True, None, time.monotonic())
        self._rec.first_ms = self._ms()
        self._rec.out_tokens = self._dialect.output_tokens(response.content)
        return Reply(response.status_code, response.content, _passed_on(response))

    async def _stream(
        self, cfg: Config, spec: ModelSpec, key: str, request: UpstreamRequest, deadline: float
    ) -> Reply | None:
        """Wait for the first output, then pass everything on. Only before that may another model take over."""
        client = self._relay.client
        outgoing = client.build_request("POST", request.url, content=request.content, headers=request.headers)
        began = time.monotonic()
        until = min(began + cfg.first_output_timeout_s, deadline)
        response: httpx.Response | None = None
        reading: asyncio.Task[None] | None = None
        try:
            try:
                async with asyncio.timeout(until - began):
                    response = await network.send(client, outgoing, stream=True)
                    if not response.is_success:
                        return self._error_reply(spec, key, response)
                    feed = Feed(response.aiter_bytes())
                    reading = asyncio.create_task(feed.fill())
                    head, problem = await self._first_output(spec, key, feed)
            except TimeoutError:
                if until == deadline:  # the model did not get its full time
                    return self._too_late(deadline)
                message = "%s 모델이 %g초 안에 답을 시작하지 않았습니다." % (spec.name, cfg.first_output_timeout_s)
                return self._own_reply(503, message, failed=True)
            except _BROKEN as exc:
                return self._unreachable(spec, exc)
            if problem is not None:
                return problem
            now = time.monotonic()
            self._relay.health.record(spec.name, True, int((now - began) * 1000), now)
            self._rec.first_ms = self._ms()
            await self._start(response.status_code, _passed_on(response))
            await self._pass_on(feed, head)
            return None
        finally:
            if response is not None and reading is not None:
                network.release(response, reading, LINGER_S if self._complete else 0)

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

    async def _pass_on(self, feed: Feed, head: bytes) -> None:
        """Relay the answer to its closing event, whether or not the server then hangs up."""
        events: bytes | None = head
        end = b""
        try:
            while events is not None and not self._complete:
                if events:
                    end = events if len(events) > TAIL else (end + events)[-TAIL:]
                    self._complete = self._dialect.is_complete(events)
                await self._write(events or KEEPALIVE.raw)
                if not self._complete:
                    events = await feed.take(KEEPALIVE_S)
        finally:
            self._rec.out_tokens = self._dialect.output_tokens(end)
        if self._dialect.ends_in_error(end):
            self._rec.error = "답이 나오던 도중 모델 서버가 오류를 보냈습니다."
        elif not self._complete and (feed.failure is not None or not self._dialect.is_finished(end)):
            message = "답이 나오던 도중 모델 서버와 연결이 끊겼습니다. 다시 시도하세요."
            self._rec.error = message
            gap = b"" if end.endswith(_EVENT_ENDS) else b"\n\n"  # the server stopped inside an event
            await self._write(gap + self._dialect.error_event(message))

    # ---- what went wrong

    def _too_late(self, deadline: float) -> Reply:
        seconds = deadline - self._arrived
        return self._own_reply(
            503, "%g초 안에 답을 시작한 모델이 없습니다. 잠시 뒤 다시 시도하세요." % round(seconds, 1)
        )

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
        """The server's own error, unchanged unless it is about the key."""
        if key:  # some servers repeat the key they refuse
            body = body.replace(key.encode("ascii"), b"***")
        if status in (401, 403):
            hint = _key_hint(spec, status)
            text = body[:2000].decode("utf-8", "replace")
            return self._own_reply(status, "%s 서버의 답: %s" % (hint, text), error=hint)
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
