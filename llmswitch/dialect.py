"""What differs between the API formats. The exchange treats all of them alike."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from llmswitch import thinking
from llmswitch.config import ModelSpec
from llmswitch.translate.common import KEEPALIVE, SseEvent, sse_event
from llmswitch.translate.messages import inject_instruction, is_structured_request

_OUTPUT_FIELDS = ("content", "reasoning", "reasoning_content", "tool_calls", "function_call", "refusal")
_COMPLETION_TOKENS_RE = re.compile(rb'"completion_tokens"\s*:\s*(\d+)')
_FINISHED_RE = re.compile(rb'"finish_reason"\s*:\s*"')  # a quoted one inside a text would have backslashes
_CUT_RE = re.compile(rb'"finish_reason"\s*:\s*"length"')
_DONE_RE = re.compile(rb"^data:\s*\[DONE\]", re.MULTILINE)
_ERROR_EVENT_RE = re.compile(rb'^data:\s*\{\s*"error"\s*:(?!\s*null)', re.MULTILINE)
_NO_HEADERS: Mapping[str, str] = {}


@dataclass(frozen=True)
class UpstreamRequest:
    url: str
    headers: dict[str, str] = field(repr=False)  # hold the key
    content: bytes = field(repr=False)
    limit: int = 0  # the longest answer it allows, in tokens; 0 when it names none


class BadRequest(ValueError):
    """The tool's request is not what its format says. The text is Korean and for the tool."""


class Dialect(Protocol):
    """The format a tool speaks, and what a model server has to get and to say for it."""

    @property
    def keepalive(self) -> bytes:
        """An event without meaning, for times of silence."""
        ...

    @property
    def moves_texts(self) -> bool:
        """Whether ``request`` sends the texts in other messages than the tool did."""
        ...

    def model_name(self, requested: str) -> str:
        """The name in config.toml, without what the tool itself adds to it."""
        ...

    def to_view(self, body: dict[str, Any]) -> dict[str, Any]:
        """The request as the translation functions know it: OpenAI messages, at the same places as in ``body``."""
        ...

    def apply_view(self, body: dict[str, Any], view: dict[str, Any]) -> dict[str, Any]:
        """``body`` with the user texts of ``view``."""
        ...

    def inject_system(self, body: dict[str, Any], text: str) -> dict[str, Any]:
        """``body`` with ``text`` at the end of its instructions."""
        ...

    def answer_can_be_checked(self, body: dict[str, Any]) -> bool:
        """Whether the answer is one text in the OpenAI format, and not data for a program."""
        ...

    def request(self, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str]) -> UpstreamRequest:
        """What to send for one candidate. ``body`` is the tool's own and must not be changed, ``sent`` its headers."""
        ...

    def events(self, chunks: AsyncIterator[bytes], requested: str) -> AsyncIterator[bytes]:
        """A streamed answer of the server in the tool's format. ``requested`` is the model name the tool used."""
        ...

    def answer(self, content: bytes, requested: str) -> tuple[int, bytes]:
        """A whole answer in the tool's format. The number is 0, or the status it should have had as an error."""
        ...

    def error_body(self, status: int, body: bytes) -> bytes:
        """An error of the server in the tool's format, with the server's words."""
        ...

    def has_output(self, event: SseEvent) -> bool:
        """Whether the answer has begun with this event, so that no other model may take over."""
        ...

    def error_status(self, event: SseEvent) -> int | None:
        """The HTTP status an error event stands for, None for any other event."""
        ...

    def output_tokens(self, data: bytes) -> int:
        """The last token count found in the end of a stream or in a whole answer, else 0."""
        ...

    def is_complete(self, data: bytes) -> bool:
        """Whether the end of a stream holds the closing event."""
        ...

    def is_finished(self, data: bytes) -> bool:
        """Whether the model said in the end of a stream that it had no more to say."""
        ...

    def is_cut(self, data: bytes) -> bool:
        """Whether the end of a stream or a whole answer says that the longest answer was reached."""
        ...

    def ends_in_error(self, data: bytes) -> bool:
        """Whether the end of a stream holds an error event."""
        ...

    def error(self, status: int, message: str) -> bytes:
        """An error answer of the relay."""
        ...

    def error_event(self, message: str) -> bytes:
        """An error of the relay inside a stream that has started."""
        ...


class OpenAIDialect:
    """/chat/completions"""

    keepalive = KEEPALIVE.raw
    moves_texts = False

    def model_name(self, requested: str) -> str:
        return requested

    def to_view(self, body: dict[str, Any]) -> dict[str, Any]:
        return body

    def apply_view(self, body: dict[str, Any], view: dict[str, Any]) -> dict[str, Any]:
        return view

    def inject_system(self, body: dict[str, Any], text: str) -> dict[str, Any]:
        return inject_instruction(body, text)

    def answer_can_be_checked(self, body: dict[str, Any]) -> bool:
        return body.get("n") in (None, 1) and not is_structured_request(body)

    def request(
        self, body: dict[str, Any], spec: ModelSpec, key: str, sent: Mapping[str, str] = _NO_HEADERS
    ) -> UpstreamRequest:
        out = thinking.apply_openai({**spec.sampling, **body}, spec)
        out["model"] = spec.model_id
        if isinstance(out.get("messages"), list):
            out["messages"] = [_with_known_role(message) for message in out["messages"]]
        limits = []
        for name in ("max_tokens", "max_completion_tokens"):
            if isinstance(out.get(name), int):
                out[name] = min(out[name], spec.output)
                limits.append(out[name])
        headers = {"content-type": "application/json", "accept": "*/*", "accept-encoding": "identity"}
        if key:
            headers["authorization"] = "Bearer " + key
        # Escaped to ASCII, because a tool may send half of a surrogate pair, which UTF-8 cannot hold.
        content = json.dumps(out).encode("ascii")
        return UpstreamRequest(spec.provider.base_url + "/chat/completions", headers, content, min(limits, default=0))

    def events(self, chunks: AsyncIterator[bytes], requested: str) -> AsyncIterator[bytes]:
        return chunks

    def answer(self, content: bytes, requested: str) -> tuple[int, bytes]:
        return 0, content

    def error_body(self, status: int, body: bytes) -> bytes:
        return body

    def has_output(self, event: SseEvent) -> bool:
        choices = event.data.get("choices") if event.data else None
        return isinstance(choices, list) and any(_has_output(choice) for choice in choices)

    def error_status(self, event: SseEvent) -> int | None:
        error = event.data.get("error") if event.data else None
        if not error:
            return None
        code = str(error.get("code")) if isinstance(error, dict) else ""
        return int(code) if re.fullmatch("[45][0-9][0-9]", code) else 500

    def output_tokens(self, data: bytes) -> int:
        counts = _COMPLETION_TOKENS_RE.findall(data)
        return int(counts[-1]) if counts else 0

    def is_complete(self, data: bytes) -> bool:
        return b"[DONE]" in data and _DONE_RE.search(data) is not None

    def is_finished(self, data: bytes) -> bool:
        return _FINISHED_RE.search(data) is not None

    def is_cut(self, data: bytes) -> bool:
        return _CUT_RE.search(data) is not None

    def ends_in_error(self, data: bytes) -> bool:
        return _ERROR_EVENT_RE.search(data) is not None

    def error(self, status: int, message: str) -> bytes:
        return json.dumps(_error(status, message), ensure_ascii=False).encode("utf-8", "backslashreplace")

    def error_event(self, message: str) -> bytes:
        return sse_event(_error(502, message)).raw


def _with_known_role(message: Any) -> Any:
    """Many servers know "system" but not its newer name "developer"."""
    if isinstance(message, dict) and message.get("role") == "developer":
        return {**message, "role": "system"}
    return message


def _has_output(choice: Any) -> bool:
    if not isinstance(choice, dict):
        return False
    delta = choice.get("delta")
    return bool(choice.get("finish_reason")) or (
        isinstance(delta, dict) and any(delta.get(name) for name in _OUTPUT_FIELDS)
    )


def _error(status: int, message: str) -> dict[str, Any]:
    kind = "server_error" if status >= 500 else "invalid_request_error"
    return {"error": {"message": message, "type": kind, "param": None, "code": status}}


OPENAI = OpenAIDialect()
