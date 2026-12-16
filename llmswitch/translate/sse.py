"""Splitting a streamed response into server-sent events."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator

from llmswitch.translate.common import SseEvent

_LINE_END_RE = re.compile(rb"\r\n|\r|\n")


def _event_from_lines(raw: bytes, lines: list[bytes]) -> SseEvent:
    data_lines: list[bytes] = []
    only_comments = True
    for line in lines:
        if line.startswith(b":"):
            continue
        only_comments = False
        field, sep, value = line.partition(b":")
        if not sep:
            value = b""
        elif value.startswith(b" "):
            value = value[1:]
        if field == b"data":
            data_lines.append(value)
    if only_comments:
        return SseEvent(raw=raw, data=None, comment=True)
    if not data_lines:
        return SseEvent(raw=raw, data=None)
    payload = b"\n".join(data_lines)
    if payload.strip() == b"[DONE]":
        return SseEvent(raw=raw, data=None, done=True)
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except ValueError:
        return SseEvent(raw=raw, data=None)
    return SseEvent(raw=raw, data=parsed if isinstance(parsed, dict) else None)


def split_events(data: bytes) -> list[SseEvent]:
    """The events in ``data``, which ends where an event ends. Joined, their ``raw`` parts give ``data`` back.

    Only the end of a stream may lack its blank line; the last event gets one then.
    """
    events: list[SseEvent] = []
    lines: list[bytes] = []
    start = 0  # of the event
    pos = 0  # of the line
    for match in _LINE_END_RE.finditer(data):
        if match.start() > pos:
            lines.append(data[pos : match.start()])
        elif lines:
            events.append(_event_from_lines(data[start : match.end()], lines))
            lines = []
            start = match.end()
        pos = match.end()
    if pos < len(data):
        lines.append(data[pos:])
    if lines:
        events.append(_event_from_lines(data[start:] + b"\n\n", lines))
    elif start < len(data):  # blank lines
        events.append(SseEvent(raw=data[start:], data=None))
    return events


async def parse_sse(chunks: AsyncIterator[bytes]) -> AsyncIterator[SseEvent]:
    """Split a byte stream into SSE events at any chunk boundary; ``raw`` keeps the original bytes.

    Accepts ``\\n``, ``\\r\\n`` and ``\\r`` line ends and ``data:`` with or without a space. A final event
    without its blank line is closed with one so later events cannot run into it.
    """
    buf = b""
    pos = 0
    lines: list[bytes] = []
    async for chunk in chunks:
        if not chunk:
            continue
        buf += chunk
        while True:
            match = _LINE_END_RE.search(buf, pos)
            if match is None or (match.group() == b"\r" and match.end() == len(buf)):
                break  # a lone trailing CR may be the first half of CRLF
            line = buf[pos : match.start()]
            pos = match.end()
            if line:
                lines.append(line)
                continue
            if lines:
                yield _event_from_lines(buf[:pos], lines)
                buf = buf[pos:]
                pos = 0
                lines = []
            # a blank line with no event stays in buf and travels with the next event's raw bytes
    if pos < len(buf):
        tail = buf[pos:].rstrip(b"\r\n")
        if tail:
            lines.append(tail)
    if lines:
        raw = buf
        if not raw.endswith((b"\n\n", b"\r\n\r\n", b"\r\r")):
            raw += b"\n" if raw.endswith((b"\n", b"\r")) else b"\n\n"
        yield _event_from_lines(raw, lines)
