"""Scriptable asyncio model server on loopback. It holds many streams at once inside the test's own event loop.

A test passes ``answer``, a coroutine function that gets one ``Call`` and decides what goes over the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any


def delta(**fields: Any) -> dict[str, Any]:
    """One chat completion chunk."""
    return {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": fields}]}


def finish(reason: str = "stop") -> dict[str, Any]:
    return {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}


class Call:
    """One request and the means to answer it."""

    def __init__(self, path: str, headers: dict[str, str], body: Any, writer: asyncio.StreamWriter) -> None:
        self.path = path
        self.headers = headers
        self.body = body
        self.closed = asyncio.Event()  # the relay hung up before the answer was complete
        self._writer = writer

    @property
    def model(self) -> str:
        """The config name: the tests use model ids such as org/nemotron."""
        return self.body["model"].removeprefix("org/")

    async def raw(self, data: bytes) -> None:
        self._writer.write(data)
        with contextlib.suppress(ConnectionError):
            await self._writer.drain()

    async def reply(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        lines = {"content-type": "application/json", "content-length": len(payload), "connection": "close"}
        await self.raw(_head(status, {**lines, **(headers or {})}) + payload)

    async def start(self, headers: dict[str, str] | None = None) -> None:
        """Begin a stream that ends by closing the connection properly."""
        lines = {"content-type": "text/event-stream", "transfer-encoding": "chunked", "connection": "close"}
        await self.raw(_head(200, {**lines, **(headers or {})}))

    async def chunk(self, data: bytes) -> None:
        await self.raw(b"%x\r\n%s\r\n" % (len(data), data))

    async def event(self, data: dict[str, Any]) -> None:
        await self.chunk(b"data: " + json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n\n")

    async def end(self) -> None:
        await self.chunk(b"data: [DONE]\n\n")
        await self.raw(b"0\r\n\r\n")

    async def text(self, *parts: str) -> None:
        """A complete stream."""
        await self.start()
        await self.event(delta(role="assistant", content=""))
        for part in parts:
            await self.event(delta(content=part))
        await self.event(finish())
        await self.event({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": len(parts)}})
        await self.end()

    def drop(self) -> None:
        """Cut the connection in the middle of the answer."""
        self._writer.transport.abort()


def _head(status: int, headers: dict[str, Any]) -> bytes:
    lines = "".join("%s: %s\r\n" % item for item in headers.items())
    return ("HTTP/1.1 %d Status\r\n%s\r\n" % (status, lines)).encode("latin-1")


async def answer_ok(call: Call) -> None:
    """Say which model was reached, as a stream or as one JSON object."""
    if call.body.get("stream"):
        await call.text("from ", call.model)
        return
    message = {"role": "assistant", "content": "from " + call.model}
    await call.reply(200, {"choices": [{"index": 0, "message": message}], "usage": {"completion_tokens": 7}})


async def stay_silent(call: Call) -> None:
    await call.closed.wait()


class FakeModelServer:
    def __init__(self, answer: Callable[[Call], Awaitable[None]] = answer_ok) -> None:
        self.answer = answer
        self.calls: list[Call] = []
        self.running: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()
        self.base_url = ""
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def models_called(self) -> list[str]:
        return [call.model for call in self.calls]

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=2**27)
        self.base_url = "http://127.0.0.1:%d/v1" % self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
                await self._serve(reader, writer)
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in head[1:]) if name}
        raw = await reader.readexactly(int(headers.get("content-length", "0")))
        call = Call(head[0].split(" ")[1], headers, json.loads(raw) if raw else None, writer)
        self.calls.append(call)
        self.running[call.model] += 1
        self.peak[call.model] = max(self.peak[call.model], self.running[call.model])
        watcher = asyncio.create_task(self._watch(reader, call))
        try:
            await self.answer(call)
        finally:
            self.running[call.model] -= 1
            watcher.cancel()

    async def _watch(self, reader: asyncio.StreamReader, call: Call) -> None:
        with contextlib.suppress(ConnectionError):
            await reader.read(1)
        call.closed.set()
