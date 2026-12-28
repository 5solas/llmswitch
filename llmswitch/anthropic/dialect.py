"""The Messages API of Claude Code, for servers that know it and for servers that only know /chat/completions."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from typing import Any

from llmswitch import thinking
from llmswitch.anthropic.convert import (
    StreamConverter,
    error_status,
    error_to_anthropic,
    frame,
    request_to_openai,
    response_to_anthropic,
)
from llmswitch.anthropic.view import apply_view, inject_system, strip_thinking, to_view
from llmswitch.config import ModelSpec
from llmswitch.dialect import OPENAI, BadRequest, UpstreamRequest
from llmswitch.translate.common import SseEvent
from llmswitch.translate.sse import parse_sse

_VERSION = "2023-06-01"
_SUFFIX_RE = re.compile(r"\[[^\[\]]*\]$")  # "lead[1m]": Claude Code notes the size of the context window like this
_OUTPUT_TOKENS_RE = re.compile(rb'"output_tokens"\s*:\s*(\d+)')
_STOP_REASON_RE = re.compile(rb'"stop_reason"\s*:\s*"')  # a quoted one inside a text would have backslashes
_CUT_RE = re.compile(rb'"stop_reason"\s*:\s*"max_tokens"')
_LAST_RE = re.compile(
    rb'^(?:event:\s*(?:message_stop|error)\s*$|data:\s*\{\s*"type"\s*:\s*"(?:message_stop|error)")', re.MULTILINE
)
_ERROR_RE = re.compile(rb'^(?:event:\s*error\s*$|data:\s*\{\s*"type"\s*:\s*"error")', re.MULTILINE)
# A refusal of the thinking in earlier answers, such as "Invalid `signature` in `thinking` block".
_HISTORY_RE = re.compile(r"signature|\bmessages\b.*thinking|thinking\W+blocks?\b", re.IGNORECASE | re.DOTALL)
# A refusal of the request's own ``thinking`` setting. Claude Code answers that with another form of it.
_SETTING_RE = re.compile(
    r"\bthinking\W+(?:type|adaptive|enabled|disabled|budget_tokens)\b|adaptive thinking", re.IGNORECASE
)


class AnthropicDialect:
    """/messages"""

    keepalive = frame("ping")
    moves_texts = False

    def model_name(self, requested: str) -> str:
        return _SUFFIX_RE.sub("", requested)

    def to_view(self, body: dict[str, Any]) -> dict[str, Any]:
        return to_view(body)

    def apply_view(self, body: dict[str, Any], view: dict[str, Any]) -> dict[str, Any]:
        return apply_view(body, view)

    def inject_system(self, body: dict[str, Any], text: str) -> dict[str, Any]:
        return inject_system(body, text)

    def answer_can_be_checked(self, body: dict[str, Any]) -> bool:
        return False

    def request(self, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str]) -> UpstreamRequest:
        out = thinking.apply_anthropic({**spec.sampling, **body}, spec)
        out["model"] = spec.model_id
        limit = 0
        if isinstance(out.get("max_tokens"), int):
            limit = out["max_tokens"] = min(out["max_tokens"], spec.output)
            setting = out.get("thinking")
            if isinstance(setting, dict) and isinstance(setting.get("budget_tokens"), int):
                out["thinking"] = {**setting, "budget_tokens": min(setting["budget_tokens"], limit - 1)}
        return replace(_post("/messages", out, spec, key, sent), limit=limit)

    def count_request(
        self, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str]
    ) -> UpstreamRequest:
        """For /messages/count_tokens. That address refuses fields such as ``max_tokens``, so nothing is added."""
        return _post("/messages/count_tokens", {**body, "model": spec.model_id}, spec, key, sent)

    def without_refused_thinking(self, body: dict[str, Any], refusal: bytes) -> dict[str, Any] | None:
        """``body`` for one more try after a 400 about the thinking in earlier answers, None for any other 400."""
        text = refusal.decode("utf-8", "replace")
        if _HISTORY_RE.search(text) is None or _SETTING_RE.search(text) is not None:
            return None
        stripped = strip_thinking(body)
        return None if stripped == body else stripped

    def events(self, chunks: AsyncIterator[bytes], requested: str) -> AsyncIterator[bytes]:
        return chunks

    def answer(self, content: bytes, requested: str) -> tuple[int, bytes]:
        data = _load(content)
        return (502 if data is None else error_status(data) or 0), content

    def error_body(self, status: int, body: bytes) -> bytes:
        data = _load(body)
        if data is not None and data.get("type") == "error" and isinstance(data.get("error"), dict):
            return body
        return _dump(error_to_anthropic(status, body.decode("utf-8", "replace")))

    def has_output(self, event: SseEvent) -> bool:
        data = event.data or {}
        match data.get("type"):
            case "content_block_delta":
                return True
            case "content_block_start":
                block = data.get("content_block")
                return isinstance(block, dict) and any(block.get(name) for name in ("text", "thinking", "data", "name"))
            case "message_delta":  # an answer may be empty
                delta = data.get("delta")
                return isinstance(delta, dict) and bool(delta.get("stop_reason"))
        return False

    def error_status(self, event: SseEvent) -> int | None:
        return error_status(event.data) if event.data else None

    def output_tokens(self, data: bytes) -> int:
        counts = _OUTPUT_TOKENS_RE.findall(data)
        return int(counts[-1]) if counts else 0

    def is_complete(self, data: bytes) -> bool:
        return _LAST_RE.search(data) is not None

    def is_finished(self, data: bytes) -> bool:
        return _STOP_REASON_RE.search(data) is not None

    def is_cut(self, data: bytes) -> bool:
        return _CUT_RE.search(data) is not None

    def ends_in_error(self, data: bytes) -> bool:
        return _ERROR_RE.search(data) is not None

    def error(self, status: int, message: str) -> bytes:
        return _dump(error_to_anthropic(status, message))

    def error_event(self, message: str) -> bytes:
        return frame("error", error=error_to_anthropic(502, message)["error"])


class ConvertingDialect(AnthropicDialect):
    """The Messages API for the tool, /chat/completions for the server."""

    moves_texts = True

    def request(self, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str]) -> UpstreamRequest:
        try:
            converted = request_to_openai(body)
        except (KeyError, TypeError, AttributeError) as exc:
            # A server that speaks the Messages API says 400 itself. A 500 would make the tool try again.
            raise BadRequest("요청이 Claude Code가 쓰는 Messages API 형식에 맞지 않습니다.") from exc
        return OPENAI.request(converted, spec, key, sent)

    async def events(self, chunks: AsyncIterator[bytes], requested: str) -> AsyncIterator[bytes]:
        converter = StreamConverter(requested)
        async for event in parse_sse(chunks):  # to the very end, or the connection could not be used again
            frames = converter.feed(event)
            if event.done:
                frames += converter.finish()
            if frames:
                yield b"".join(frames)
        if frames := converter.finish():
            yield b"".join(frames)

    def answer(self, content: bytes, requested: str) -> tuple[int, bytes]:
        data = _load(content)
        if data is None:
            return 502, content
        message = response_to_anthropic(data, requested)
        return error_status(message) or 0, _dump(message)


def _post(path: str, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str]) -> UpstreamRequest:
    headers = {
        "content-type": "application/json",
        "accept": "*/*",
        "accept-encoding": "identity",
        "anthropic-version": sent.get("anthropic-version") or _VERSION,
    }
    beta = sent.get("anthropic-beta")
    if beta:
        headers["anthropic-beta"] = beta
    if key:  # servers differ in which of the two they read
        headers |= {"x-api-key": key, "authorization": "Bearer " + key}
    url = (spec.provider.anthropic_url or spec.provider.base_url) + path
    # Escaped to ASCII, because a tool may send half of a surrogate pair, which UTF-8 cannot hold.
    return UpstreamRequest(url, headers, json.dumps(body).encode("ascii"))


def _load(content: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(content)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _dump(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8", "backslashreplace")


ANTHROPIC = AnthropicDialect()
CONVERTING = ConvertingDialect()
