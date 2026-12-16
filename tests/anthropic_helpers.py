"""A relay for Claude Code whose fake server speaks the Messages API, for the tests of the /claude addresses."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from tests.fakes.fake_model_server import Call
from tests.translation_helpers import TranslationCase

MESSAGES = "/v1/messages"
CHAT = "/v1/chat/completions"


def ask(model: str = "build", text: Any = "hello", *, stream: bool = True, **fields: Any) -> dict[str, Any]:
    question = {"role": "user", "content": text}
    return {"model": model, "max_tokens": 100, "stream": stream, "messages": [question], **fields}


def frame(kind: str, **fields: Any) -> bytes:
    return ("event: %s\ndata: %s\n\n" % (kind, json.dumps({"type": kind, **fields}, ensure_ascii=False))).encode()


def opening() -> bytes:
    message = {"id": "m1", "type": "message", "role": "assistant", "content": [], "stop_reason": None}
    return frame("message_start", message={**message, "usage": {"input_tokens": 3, "output_tokens": 1}})


def block(kind: str = "text", **fields: Any) -> bytes:
    content = {"text": ""} if kind == "text" else {}
    return frame("content_block_start", index=0, content_block={"type": kind, **content, **fields})


def piece(text: str) -> bytes:
    return frame("content_block_delta", index=0, delta={"type": "text_delta", "text": text})


def closing() -> bytes:
    delta = {"stop_reason": "end_turn", "stop_sequence": None}
    end = frame("message_delta", delta=delta, usage={"output_tokens": 5})
    return frame("content_block_stop", index=0) + end + frame("message_stop")


def whole(text: str) -> dict[str, Any]:
    content = [{"type": "text", "text": text}]
    usage = {"input_tokens": 3, "output_tokens": 5}
    message = {"id": "m1", "type": "message", "role": "assistant", "content": content}
    return {**message, "stop_reason": "end_turn", "usage": usage}


def error(kind: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": message}}


def events_of(payload: bytes) -> list[dict[str, Any]]:
    """The events of a stream. Fails when one is not whole or has a name that differs from its type."""
    events = []
    for part in payload.decode("utf-8").removesuffix("\n\n").split("\n\n"):
        name, data = part.split("\n")
        events.append(json.loads(data.removeprefix("data: ")))
        assert name == "event: " + events[-1]["type"], part
    return events


def text_of(payload: bytes) -> str:
    return "".join(event.get("delta", {}).get("text", "") for event in events_of(payload))


async def start(call: Call, *parts: bytes) -> None:
    await call.start()
    for part in parts:
        await call.chunk(part)


async def end(call: Call, *parts: bytes) -> None:
    for part in parts:
        await call.chunk(part)
    await call.raw(b"0\r\n\r\n")


async def answer_messages(call: Call) -> None:
    """Say which model was reached."""
    text = "from " + call.model
    if call.body.get("stream"):
        await start(call, opening(), block(), piece(text))
        await end(call, closing())
    else:
        await call.reply(200, whole(text))


class ClaudeCase(TranslationCase):
    """``anthropic`` and ``anthropic_url`` are settings of the provider."""

    anthropic = "native"
    anthropic_url = ""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.answer = answer_messages

    def write_config(self, **values: Any) -> None:
        super().write_config(**values)
        lines = 'anthropic = "%s"\nanthropic_url = "%s"\n' % (self.anthropic, self.anthropic_url)
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(text.replace("[models.nemotron]", lines + "[models.nemotron]"), encoding="utf-8")

    async def ask(self, body: Any, **kwargs: Any) -> httpx.Response:
        self.sent += 1
        return await self.client.post("/claude/v1/messages?beta=true", json=body, **kwargs)

    @contextlib.asynccontextmanager
    async def open_stream(self, body: dict[str, Any]) -> AsyncGenerator[httpx.Response]:
        self.sent += 1
        async with self.client.stream("POST", "/claude/v1/messages", json=body) as response:
            yield response

    async def count(self, body: Any, **kwargs: Any) -> httpx.Response:
        return await self.client.post("/claude/v1/messages/count_tokens?beta=true", json=body, **kwargs)

    def paths(self) -> list[str]:
        """Where the models were reached, without the translator's calls."""
        return [call.path for call in self.asked]
