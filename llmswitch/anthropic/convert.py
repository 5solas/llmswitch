"""Anthropic Messages <-> OpenAI chat completions, for servers that only speak the OpenAI format.

Pure functions on dicts: no I/O, inputs are never mutated. Requests are rebuilt field by field, so everything an
OpenAI server may reject (``metadata``, ``thinking``, ``context_management``, ``cache_control``...) stays behind.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from llmswitch.translate.common import SseEvent

_SAME_FIELDS = ("model", "max_tokens", "temperature", "top_p", "stream")
_CUT_SHORT = {"length": "max_tokens", "content_filter": "refusal"}
_FINISHED = (None, "stop", "tool_calls", "function_call")  # None: some servers never say why they stopped
_ERROR_TYPES = {
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    503: "overloaded_error",
    504: "timeout_error",
    529: "overloaded_error",
}
# 529 and not 503 for an overload: that is what the Messages API uses.
_STATUSES = {"invalid_request_error": 400} | {kind: status for status, kind in _ERROR_TYPES.items()}


# ---------------------------------------------------------------- request


def request_to_openai(body: dict[str, Any]) -> dict[str, Any]:
    """The chat completions request for a Messages API request."""
    result: dict[str, Any] = {name: body[name] for name in _SAME_FIELDS if name in body}
    if body.get("stream"):
        result["stream_options"] = {"include_usage": True}
    if body.get("stop_sequences"):
        result["stop"] = list(body["stop_sequences"])
    tools = [_function(tool) for tool in body.get("tools") or [] if tool.get("type") in (None, "custom")]
    if tools:  # server-side tools cannot be converted; tool_choice without tools is an error
        result["tools"] = tools
        choice = _tool_choice(body.get("tool_choice") or {}, {tool["function"]["name"] for tool in tools})
        if choice is not None:
            result["tool_choice"] = choice
        if (body.get("tool_choice") or {}).get("disable_parallel_tool_use"):
            result["parallel_tool_calls"] = False

    messages: list[dict[str, Any]] = []
    system = _join(_texts(_blocks(body.get("system"))))
    if system:
        messages.append({"role": "system", "content": system})
    for role, blocks in _turns(body.get("messages") or []):
        if role == "assistant":
            messages.append(_assistant_message(blocks))
        else:
            messages.extend(_user_messages(blocks))
    result["messages"] = messages
    return result


def _function(tool: dict[str, Any]) -> dict[str, Any]:
    function: dict[str, Any] = {"name": tool["name"]}
    if tool.get("description"):
        function["description"] = tool["description"]
    function["parameters"] = tool.get("input_schema") or {"type": "object", "properties": {}}
    return {"type": "function", "function": function}


def _tool_choice(choice: dict[str, Any], names: set[str]) -> str | dict[str, Any] | None:
    kind = choice.get("type")
    if kind == "tool" and choice.get("name") in names:
        return {"type": "function", "function": {"name": choice["name"]}}
    return {"none": "none", "auto": "auto", "any": "required"}.get(kind or "")


def _turns(messages: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Neighbouring messages of one side as one turn, like the Messages API reads them.

    ``system`` entries count as user text. Many chat templates behind OpenAI servers insist on alternating roles and
    on tool results right after the call, so the turns must not be split again later.
    """
    turns: list[tuple[str, list[dict[str, Any]]]] = []
    for message in messages:
        role = "assistant" if message.get("role") == "assistant" else "user"
        if not turns or turns[-1][0] != role:
            turns.append((role, []))
        turns[-1][1].extend(_blocks(message.get("content")))
    return turns


def _assistant_message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    calls = [
        {
            "id": block["id"],
            "type": "function",
            "function": {
                "name": block["name"],
                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
            },
        }
        for block in blocks
        if block.get("type") == "tool_use"
    ]
    content = _join(_texts(blocks))
    message: dict[str, Any] = {"role": "assistant", "content": content or (None if calls else "")}
    reasoning = _join([block.get("thinking") or "" for block in blocks if block.get("type") == "thinking"])
    if reasoning:
        message["reasoning_content"] = reasoning
    if calls:
        message["tool_calls"] = calls
    return message


def _user_messages(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool results first, then at most one user message with everything else."""
    tools: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "tool_result":
            message, images = _tool_message(block)
            tools.append(message)
            parts.extend(images)
        else:
            parts.append(_part(block))
    parts = [part for part in parts if part != {"type": "text", "text": ""}]
    if any(part["type"] != "text" for part in parts):
        return [*tools, {"role": "user", "content": parts}]
    if parts or not tools:
        return [*tools, {"role": "user", "content": _join(_texts(parts))}]
    return tools


def _tool_message(block: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The ``tool`` message, and the images it cannot hold as parts for the following user message."""
    call_id = block["tool_use_id"]
    texts = ["[tool error]"] if block.get("is_error") else []
    images: list[dict[str, Any]] = []
    for part in map(_part, _blocks(block.get("content"))):
        if part["type"] == "text":
            texts.append(part["text"])
        else:
            texts.append("[image: see the next user message]")
            images += [{"type": "text", "text": "[image from tool call %s]" % call_id}, part]
    return {"role": "tool", "tool_call_id": call_id, "content": _join(texts)}, images


def _part(block: dict[str, Any]) -> dict[str, Any]:
    """An OpenAI content part. What has no counterpart leaves a note, so the model does not guess the content."""
    kind = block.get("type")
    source = block.get("source") or {}
    if kind == "text":
        return {"type": "text", "text": block.get("text") or ""}
    if kind == "image" and source.get("type") == "base64":
        url = "data:%s;base64,%s" % (source["media_type"], source["data"])
        return {"type": "image_url", "image_url": {"url": url}}
    if kind == "image" and source.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    if kind == "document" and source.get("type") == "text":
        return {"type": "text", "text": source["data"]}
    return {"type": "text", "text": "[%s omitted: not supported by this server]" % kind}


def _blocks(content: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])


def _texts(blocks: list[dict[str, Any]]) -> list[str]:
    return [block.get("text") or "" for block in blocks if block.get("type") == "text"]


def _join(texts: list[str]) -> str:
    return "\n\n".join(text for text in texts if text)


# --------------------------------------------------------------- response


def response_to_anthropic(data: dict[str, Any], requested: str) -> dict[str, Any]:
    """The Messages API answer for a whole chat completion. ``requested`` is the model name the client asked for.

    An error body when ``data`` is one, or when the answer in it is not whole.
    """
    if not data.get("choices"):
        return _upstream_error(data) or error_to_anthropic(502, "모델 서버가 답 없이 응답했습니다.")
    choice = _first_choice(data)
    reason = choice.get("finish_reason") or None
    if not _is_answer(reason):
        return _given_up(reason)
    message = choice.get("message") or {}
    content: list[dict[str, Any]] = []
    reasoning = _reasoning(message)
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning, "signature": ""})
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    calls = message.get("tool_calls") or []
    for call in calls:
        function = call.get("function") or {}
        name = function.get("name") or ""
        arguments = _arguments(function.get("arguments"))
        if arguments is None:
            if reason == "length":
                continue  # the token limit cut it off, and the stop reason says so
            return error_to_anthropic(502, "모델이 %s 도구를 잘못된 형식으로 불렀습니다." % name)
        content.append({"type": "tool_use", "id": call.get("id") or _new_id("toolu"), "name": name, "input": arguments})
    result = _message(data.get("id"), requested, data.get("usage"))
    result["content"] = content
    result["stop_reason"] = _stop_reason(reason, bool(calls))
    return result


def error_to_anthropic(status: int, text: str) -> dict[str, Any]:
    """The Messages API error body. ``text`` is a plain message or an OpenAI-style JSON error body."""
    try:
        message = _error_message(json.loads(text))
    except ValueError:
        message = None
    kind = _ERROR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")
    return {"type": "error", "error": {"type": kind, "message": text if message is None else message}}


def error_status(data: dict[str, Any]) -> int | None:
    """The HTTP status that an error body or event of either format stands for, None when it is no error."""
    if not data.get("error") and data.get("object") != "error":
        return None
    error = data.get("error") or data
    if not isinstance(error, dict):
        return 500
    code = str(error.get("code"))
    return int(code) if re.fullmatch("[45][0-9][0-9]", code) else _STATUSES.get(str(error.get("type")), 500)


def _upstream_error(data: dict[str, Any]) -> dict[str, Any] | None:
    """The Messages API error body for an error a server sent with status 200, None for anything else."""
    status = error_status(data)
    return None if status is None else error_to_anthropic(status, _error_message(data) or json.dumps(data))


def _given_up(reason: str | None) -> dict[str, Any]:
    return error_to_anthropic(502, "모델 서버가 답을 끝까지 만들지 못했습니다(finish_reason: %s)." % reason)


def _error_message(data: Any) -> str | None:
    error = (data.get("error") or data) if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else error
    return message if isinstance(message, str) else None


def _message(message_id: str | None, requested: str, usage: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "id": message_id or _new_id("msg"),
        "type": "message",
        "role": "assistant",
        "model": requested,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": _usage(usage),
    }


def _usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """OpenAI counts cached tokens inside ``prompt_tokens``, the Messages API next to ``input_tokens``."""
    usage = usage or {}
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return {
        "input_tokens": max((usage.get("prompt_tokens") or 0) - cached, 0),
        "output_tokens": usage.get("completion_tokens") or 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
    }


def _is_answer(finish_reason: str | None) -> bool:
    """False for reasons such as "abort": what came before is only a part of the answer."""
    return finish_reason in _FINISHED or finish_reason in _CUT_SHORT


def _stop_reason(finish_reason: str | None, has_calls: bool) -> str:
    """Trusts the answer over ``finish_reason``: servers report "stop" after tool calls, or nothing at all."""
    return _CUT_SHORT.get(finish_reason or "") or ("tool_use" if has_calls else "end_turn")


def _first_choice(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices") or [{}]
    return choices[0]


def _reasoning(message: dict[str, Any]) -> str:
    """Some servers send the same text under both names."""
    return message.get("reasoning_content") or message.get("reasoning") or ""


def _arguments(text: str | None) -> dict[str, Any] | None:
    """The input of a tool call, None when it cannot be read. A tool that needs no input may come without one."""
    return {} if (text or "").strip() in ("", "null") else _json_object(text)


def _json_object(text: str | None) -> dict[str, Any] | None:
    try:
        value = json.loads(text or "")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _new_id(prefix: str) -> str:
    return "%s_%s" % (prefix, uuid.uuid4().hex[:24])


# ----------------------------------------------------------------- stream

_Kind = Literal["thinking", "text", "tool_use"]
_DELTAS: dict[_Kind, tuple[str, str]] = {
    "thinking": ("thinking_delta", "thinking"),
    "text": ("text_delta", "text"),
    "tool_use": ("input_json_delta", "partial_json"),
}


@dataclass
class _Block:
    kind: _Kind
    index: int | None = None  # the upstream's tool call index
    id: str = ""
    name: str = ""
    parts: list[str] = field(default_factory=list)
    sent: int = 0  # how many of the parts the client has
    opened: bool = False

    def complete(self) -> bool:
        """Whether no more parts can follow once another block has begun."""
        if self.kind != "tool_use":
            return True
        last = self.parts[-1].rstrip() if self.parts else ""
        return last.endswith("}") and _json_object("".join(self.parts)) is not None  # parse only when it can be whole

    def start(self) -> dict[str, Any]:
        if self.kind == "tool_use":
            return {"type": "tool_use", "id": self.id or _new_id("toolu"), "name": self.name, "input": {}}
        if self.kind == "thinking":
            return {"type": "thinking", "thinking": "", "signature": ""}
        return {"type": "text", "text": ""}


class StreamConverter:
    """Turns chat completion chunks into Messages API frames.

    The Messages API has one open block at a time, while tool calls may arrive interleaved. Blocks therefore queue up:
    the first one streams, the others collect their parts until everything before them is complete.
    """

    def __init__(self, requested: str) -> None:
        self._requested = requested
        self._queue: deque[_Block] = deque()  # blocks the client has not received completely
        self._calls: list[_Block] = []
        self._next_index = 0
        self._started = False
        self._finished = False  # nothing may follow: the message has ended, or an error was sent
        self._done = False  # the upstream said [DONE]
        self._finish_reason: str | None = None
        self._usage: dict[str, Any] | None = None
        self._has_calls = False

    def feed(self, event: SseEvent) -> list[bytes]:
        """The frames one upstream event leads to, often none."""
        self._done = self._done or event.done
        data = event.data
        if self._finished or data is None:
            return []
        error = _upstream_error(data)
        if error is not None:
            self._finished = True
            return [frame("error", error=error["error"])]
        self._usage = data.get("usage") or self._usage
        choice = _first_choice(data)
        self._finish_reason = choice.get("finish_reason") or self._finish_reason
        delta = choice.get("delta") or {}
        self._add_text("thinking", _reasoning(delta))
        self._add_text("text", delta.get("content") or "")
        for part in delta.get("tool_calls") or []:
            self._add_call(part)
        return self._start(data.get("id")) + self._advance()

    def finish(self) -> list[bytes]:
        """Close what is open and end the message, or send the error that ended it. Further calls return nothing.

        An upstream that stopped without a finish reason or [DONE] was cut off. Nothing is sent then: an ending would
        make half an answer, or half a command, look complete. The caller reports the broken connection.
        """
        if self._finished or (self._finish_reason is None and not self._done):
            return []
        self._finished = True
        if not _is_answer(self._finish_reason):
            return [frame("error", error=_given_up(self._finish_reason)["error"])]
        frames = self._start(None) + self._advance(final=True)
        stop_reason = _stop_reason(self._finish_reason, self._has_calls)
        delta = {"stop_reason": stop_reason, "stop_sequence": None}
        frames.append(frame("message_delta", delta=delta, usage=_usage(self._usage)))
        frames.append(frame("message_stop"))
        return frames

    def _add_text(self, kind: _Kind, text: str) -> None:
        if not text:
            return
        if not self._queue or self._queue[-1].kind != kind:
            self._queue.append(_Block(kind))
        self._queue[-1].parts.append(text)

    def _add_call(self, part: dict[str, Any]) -> None:
        function = part.get("function") or {}
        call_id, name = part.get("id") or "", function.get("name") or ""
        call = self._find_call(part.get("index"), call_id, name, bool(function.get("arguments")))
        if call is None:
            call = _Block("tool_use", index=part.get("index"))
            self._calls.append(call)
            self._queue.append(call)
        call.id = call.id or call_id
        call.name = call.name or name
        if function.get("arguments"):
            call.parts.append(function["arguments"])

    def _find_call(self, index: int | None, call_id: str, name: str, has_arguments: bool) -> _Block | None:
        """The call a part belongs to, None for a new one.

        Parts normally carry the index. Some servers leave it out, or use 0 for every call; then a new id together
        with a name marks the next call. Without ids it is another name, or arguments after those that are complete.
        """
        if index is None and not call_id:
            return self._calls[-1] if self._calls and not name else None
        for call in reversed(self._calls):
            if index is None:
                if call.id == call_id:
                    return call
            elif call.index == index:
                if not name or not call.name:
                    return call
                if call_id and call.id:
                    return call if call_id == call.id else None
                return None if name != call.name or (has_arguments and call.complete()) else call
        return None

    def _start(self, message_id: str | None) -> list[bytes]:
        if self._started:
            return []
        self._started = True
        return [frame("message_start", message=_message(message_id, self._requested, self._usage))]

    def _advance(self, final: bool = False) -> list[bytes]:
        """Send everything that may go out now."""
        frames: list[bytes] = []
        while self._queue:
            block = self._queue[0]
            if block.kind == "tool_use" and not block.name:
                if not final:
                    break
                self._queue.popleft()  # a call that never got a name cannot be answered
                continue
            if not block.opened:
                block.opened = True
                self._has_calls = self._has_calls or block.kind == "tool_use"
                frames.append(frame("content_block_start", index=self._next_index, content_block=block.start()))
            delta_type, key = _DELTAS[block.kind]
            for part in block.parts[block.sent :]:
                delta = {"type": delta_type, key: part}
                frames.append(frame("content_block_delta", index=self._next_index, delta=delta))
            block.sent = len(block.parts)
            if not final and (len(self._queue) == 1 or not block.complete()):
                break
            frames.append(frame("content_block_stop", index=self._next_index))
            self._next_index += 1
            self._queue.popleft()
        return frames


def frame(kind: str, **fields: Any) -> bytes:
    # ASCII escapes: a character cut in half by the upstream (a lone surrogate) must not break the encoding.
    return ("event: %s\ndata: %s\n\n" % (kind, json.dumps({"type": kind, **fields}))).encode("ascii")
