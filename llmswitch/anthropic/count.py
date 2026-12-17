"""/messages/count_tokens, which tells Claude Code how full the context window is."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import Response

from llmswitch import network
from llmswitch.anthropic.dialect import ANTHROPIC
from llmswitch.config import ModelSpec
from llmswitch.exchange import MAX_BODY, TOO_LARGE
from llmswitch.keys import KeyProblem, usable_key
from llmswitch.relay import Relay
from llmswitch.router import UnknownModel, resolve

COUNT_S = 10.0
BYTES_PER_TOKEN = 3


async def count_tokens(request: Request) -> Response:
    """The server's own count, or an estimate when it has none. Not recorded, because no model answers."""
    relay: Relay = request.app.state.relay
    try:
        content = bytearray()
        async for chunk in request.stream():
            content += chunk
            if len(content) > MAX_BODY:
                return _reply(413, ANTHROPIC.error(413, TOO_LARGE))
        body = json.loads(content)
        requested = ANTHROPIC.model_name(body["model"])
    except ValueError, RecursionError, KeyError, TypeError:
        return _reply(400, ANTHROPIC.error(400, "요청에 모델 이름(model)이 없거나 JSON 형식이 아닙니다."))
    relay.reload_if_changed()
    try:
        route = resolve(requested, relay.cfg, relay.state, relay.health, time.monotonic())
    except UnknownModel as exc:
        return _reply(404, ANTHROPIC.error(404, str(exc)))
    spec = relay.cfg.models[route.candidates[0]]
    counted = None
    if relay.messages_support.expected(spec.provider):
        counted = await _ask(relay, spec, body, request)
    return counted or _reply(200, json.dumps({"input_tokens": estimate(body)}).encode("ascii"))


async def _ask(relay: Relay, spec: ModelSpec, body: dict[str, Any], request: Request) -> Response | None:
    """The server's answer: a count, or what is wrong with the request. None when it cannot count."""
    try:
        key = usable_key(spec)
        ready = ANTHROPIC.count_request(body, spec, key, request.headers)
        outgoing = relay.client.build_request("POST", ready.url, content=ready.content, headers=ready.headers)
        async with asyncio.timeout(COUNT_S):
            response = await network.send(relay.client, outgoing)
    except KeyProblem, httpx.HTTPError, OSError:  # a TimeoutError is an OSError
        return None
    if response.is_success and b'"input_tokens"' in response.content:
        return _reply(200, response.content)
    if response.status_code in (400, 413):
        content = response.content.replace(key.encode("ascii"), b"***") if key else response.content
        return _reply(response.status_code, ANTHROPIC.error_body(response.status_code, content))
    return None


def estimate(body: dict[str, Any]) -> int:
    """An ESTIMATE, not a count: the UTF-8 bytes of all texts and tools divided by three. Images are left out."""
    texts = [_content_text(body.get("system"))]
    messages = body.get("messages")
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict):
            texts.append(_content_text(message.get("content")))
    if body.get("tools"):
        texts.append(json.dumps(body["tools"], ensure_ascii=False))
    return len("".join(texts).encode("utf-8", "surrogatepass")) // BYTES_PER_TOKEN + 1


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(_block_text(block) for block in content if isinstance(block, dict))


def _block_text(block: dict[str, Any]) -> str:
    match block.get("type"):
        case "text" | "thinking" as kind:
            return str(block.get(kind) or "")
        case "tool_use":
            return "%s%s" % (block.get("name"), json.dumps(block.get("input"), ensure_ascii=False))
        case "tool_result":
            return _content_text(block.get("content"))
    return ""


def _reply(status: int, content: bytes) -> Response:
    return Response(content, status, media_type="application/json")
