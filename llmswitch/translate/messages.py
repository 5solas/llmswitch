"""Pure request-message planning and rewriting for Korean input translation (standard library only)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from llmswitch.translate.common import HANGUL_RANGES, OPT_OUT_MARKER
from llmswitch.translate.hangul import hangul_share

PAYLOAD_MARKERS: tuple[str, ...] = (
    "<file",
    "</file>",
    "Called the Read tool",
    "<system-reminder>",
)

# "<file" matches only the tag forms "<file>" and "<file ..."; "<filename>" is ordinary prose.
_PAYLOAD_RE = re.compile(
    "|".join(r"<file[ >]" if marker == "<file" else re.escape(marker) for marker in PAYLOAD_MARKERS)
)
# Marker blocks that may span blank lines: opening pattern -> closing tag.
_SPANNING_TAGS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<system-reminder>"), "</system-reminder>"),
    (re.compile(r"<file[ >]"), "</file>"),
)

_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
# One of the things that tools may write before the first words of the user. Repeating it inside the pattern would take
# exponential time, because whitespace could belong to either of two neighbours.
_FRONT_RE = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*|LLMSWITCH-TEST-[0-9A-Fa-f]+\s+)", re.DOTALL)
_HANGUL_RE = re.compile("[%s]" % "".join("%s-%s" % (chr(low), chr(high)) for low, high in HANGUL_RANGES))

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_LINE_NUMBER_RE = re.compile(r"^[ \t]*\d+[\t|:→]")
_STRUCTURED_KEYS: tuple[str, ...] = (
    "guided_json",
    "guided_regex",
    "guided_choice",
    "guided_grammar",
    "structured_outputs",
)


@dataclass(frozen=True)
class Segment:
    msg_index: int
    part_index: int | None
    start: int
    end: int
    text: str
    latest: bool


@dataclass
class SegmentPlan:
    segments: list[Segment]
    korean_turn: bool
    parts_skipped_payload: int
    korean_kept: int = 0  # pieces of the latest user message that hold Korean and are not translated on purpose


def _last_user_index(messages: list[Any]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, Mapping) and message.get("role") == "user":
            return index
    return None


def last_message_is_user(body: dict[str, Any]) -> bool:
    """Return whether the final entry in ``body['messages']`` has ``role == 'user'``."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last_message = messages[-1]
    return isinstance(last_message, Mapping) and last_message.get("role") == "user"


def _front_end(text: str) -> int:
    """Where the first words of the user begin."""
    end = 0
    while match := _FRONT_RE.match(text, end):
        end = match.end()
    return end


def _without_marker(text: str) -> str | None:
    """``text`` without the marker at its beginning; None when there is no marker."""
    front = _front_end(text)
    if not text.startswith(OPT_OUT_MARKER, front):
        return None
    return text[:front] + text[front + len(OPT_OUT_MARKER) :]


def _strip_opt_out_message(message: Mapping[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    content = message.get("content")
    if isinstance(content, str):
        stripped = _without_marker(content)
        if stripped is None:
            return (None, False)
        return ({**message, "content": stripped}, True)

    if isinstance(content, list):
        for part_index, part in enumerate(content):
            if not (isinstance(part, Mapping) and part.get("type") == "text"):
                continue
            text = part.get("text")
            if not isinstance(text, str):
                return (None, False)
            stripped = _without_marker(text)
            if stripped is None:
                if text.strip() and _front_end(text) == len(text):
                    continue
                return (None, False)
            new_part = dict(part)
            new_part["text"] = stripped
            new_parts = list(content)
            new_parts[part_index] = new_part
            updated = dict(message)
            updated["content"] = new_parts
            return (updated, True)

    return (None, False)


def strip_opt_out(body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Strip a leading ``OPT_OUT_MARKER`` from every user message. Reminders a tool put in front do not count.

    Returns ``(new_body, opt_out)`` where ``opt_out`` is True when the latest
    ``role == 'user'`` message started with the marker.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return (dict(body), False)

    last_user_idx = _last_user_index(messages)
    new_messages: list[Any] | None = None
    latest_had_marker = False

    for index, message in enumerate(messages):
        if not (isinstance(message, Mapping) and message.get("role") == "user"):
            continue
        updated, had_marker = _strip_opt_out_message(message)
        if had_marker:
            if new_messages is None:
                new_messages = list(messages)
            new_messages[index] = updated
            if index == last_user_idx:
                latest_had_marker = True

    new_body = dict(body)
    if new_messages is not None:
        new_body["messages"] = new_messages
    return (new_body, latest_had_marker)


def _has_line_numbered_block(text: str) -> bool:
    consecutive = 0
    for line in text.splitlines():
        if _LINE_NUMBER_RE.match(line):
            consecutive += 1
            if consecutive >= 3:
                return True
        else:
            consecutive = 0
    return False


def _is_payload_text(text: str) -> bool:
    if _PAYLOAD_RE.search(text) is not None:
        return True
    return _has_line_numbered_block(text)


def _tag_ranges(text: str, blocks: list[tuple[str, list[tuple[int, int, str]]]]) -> list[tuple[int, int]]:
    """Spans of tag-style payload: a reminder, or a file tag through the line holding its closing tag.

    An unclosed opening tag covers only its own block (paragraph). A closing tag inside a code fence still closes.
    """
    ranges: list[tuple[int, int]] = []
    pos = 0
    while True:
        best: tuple[re.Match[str], str] | None = None
        for opener, closer in _SPANNING_TAGS:
            match = opener.search(text, pos)
            if match is not None and (best is None or match.start() < best[0].start()):
                best = (match, closer)
        if best is None:
            return ranges
        match, closer = best
        close_at = text.find(closer, match.end())
        if close_at >= 0:
            span_end = close_at + len(closer)
            if closer != "</system-reminder>":
                newline = text.find("\n", span_end)
                span_end = len(text) if newline < 0 else newline
            ranges.append((match.start(), span_end))
            pos = span_end
            continue
        pos = match.end()
        for _, block_lines in blocks:
            block_start, block_end = block_lines[0][0], block_lines[-1][1]
            if block_start <= match.start() <= block_end:
                ranges.append((block_start, block_end))
                pos = block_end
                break


def _iter_lines(text: str) -> list[tuple[int, int, str]]:
    """The lines of ``text``. A reminder counts as a line of its own, because the question may follow it at once."""
    cuts = [0]
    for match in _REMINDER_RE.finditer(text):
        cuts += match.span()
    cuts.append(len(text))
    lines: list[tuple[int, int, str]] = []
    for offset, end in pairwise(cuts):
        for raw_line in text[offset:end].splitlines(keepends=True):
            body = raw_line.rstrip("\r\n")
            lines.append((offset, offset + len(body), body))
            offset += len(raw_line)
    return lines


def _is_closing_fence(body: str, fence_char: str, fence_length: int) -> bool:
    stripped = body.lstrip(" ")
    leading_spaces = len(body) - len(stripped)
    if leading_spaces > 3 or not stripped:
        return False
    trimmed = stripped.rstrip(" \t")
    return len(trimmed) >= fence_length and set(trimmed) == {fence_char}


def _split_blocks(text: str) -> list[tuple[str, list[tuple[int, int, str]]]]:
    blocks: list[tuple[str, list[tuple[int, int, str]]]] = []
    paragraph_lines: list[tuple[int, int, str]] = []
    fence_lines: list[tuple[int, int, str]] = []
    fence_char = ""
    fence_length = 0

    for line_start, line_end, body in _iter_lines(text):
        if fence_lines:
            fence_lines.append((line_start, line_end, body))
            if _is_closing_fence(body, fence_char, fence_length):
                blocks.append(("fence", fence_lines))
                fence_lines = []
            continue

        fence_match = _FENCE_OPEN_RE.match(body)
        if fence_match is not None:
            marker = fence_match.group(1)
            info = fence_match.group(2)
            # CommonMark forbids backticks in a backtick fence info string; treat as inline text.
            if not (marker[0] == "`" and "`" in info):
                if paragraph_lines:
                    blocks.append(("paragraph", paragraph_lines))
                    paragraph_lines = []
                fence_char = marker[0]
                fence_length = len(marker)
                fence_lines = [(line_start, line_end, body)]
                continue

        if body.strip() == "":
            if paragraph_lines:
                blocks.append(("paragraph", paragraph_lines))
                paragraph_lines = []
        else:
            paragraph_lines.append((line_start, line_end, body))

    if fence_lines:
        blocks.append(("fence", fence_lines))
    if paragraph_lines:
        blocks.append(("paragraph", paragraph_lines))
    return blocks


def _split_excluded(
    kind: str, block_lines: list[tuple[int, int, str]], ranges: list[tuple[int, int]]
) -> list[tuple[bool, str, list[tuple[int, int, str]]]]:
    """Split a block into (excluded, kind, lines) runs by overlap with tag ranges."""
    runs: list[tuple[bool, str, list[tuple[int, int, str]]]] = []
    for line in block_lines:
        excluded = any(line[0] < range_end and line[1] > range_start for range_start, range_end in ranges)
        if runs and runs[-1][0] == excluded:
            runs[-1][2].append(line)
        else:
            runs.append((excluded, kind, [line]))
    return runs


def _plan_text_spans(text: str, min_share: float) -> tuple[list[tuple[int, int]], bool, int]:
    """Return translatable spans, whether any payload was skipped, and how many other pieces hold Korean."""
    units: list[tuple[bool, int, int]] = []
    skipped = False

    blocks = _split_blocks(text)
    ranges = _tag_ranges(text, blocks)
    runs: list[tuple[bool, str, list[tuple[int, int, str]]]] = []
    for kind, block_lines in blocks:
        runs.extend(_split_excluded(kind, block_lines, ranges))

    for excluded, kind, block_lines in runs:
        block_start = block_lines[0][0]
        block_end = block_lines[-1][1]
        if excluded or _is_payload_text(text[block_start:block_end]):
            skipped = True
            units.append((False, block_start, block_end))
            continue
        if kind == "fence":
            units.append((False, block_start, block_end))
            continue

        paragraph_text = text[block_start:block_end]
        paragraph_share, paragraph_letters = hangul_share(paragraph_text, "ko-en")
        paragraph_qualifies = paragraph_letters >= 1 and paragraph_share >= min_share

        if len(block_lines) > 1:
            line_stats = [hangul_share(body, "ko-en") for _, _, body in block_lines]
            has_qualifying_line = any(
                line_letters >= 1 and line_share >= min_share for line_share, line_letters in line_stats
            )
            # Descend to line level both when a mostly-English paragraph hides a Korean line and when
            # a qualifying paragraph mixes pure non-Korean template lines (e.g. "Request:") with Korean.
            has_pure_non_korean_line = any(
                line_letters >= 1 and line_share == 0.0 and line_share < min_share
                for line_share, line_letters in line_stats
            )
            if (not paragraph_qualifies and has_qualifying_line) or (
                paragraph_qualifies and has_pure_non_korean_line and has_qualifying_line
            ):
                for (line_start, line_end, _), (line_share, line_letters) in zip(block_lines, line_stats, strict=True):
                    line_qualifies = line_letters >= 1 and line_share >= min_share
                    units.append((line_qualifies, line_start, line_end))
                continue

        units.append((paragraph_qualifies, block_start, block_end))

    merged: list[tuple[int, int]] = []
    current_start: int | None = None
    current_end = 0
    for qualifies, span_start, span_end in units:
        if qualifies:
            if current_start is None:
                current_start = span_start
            current_end = span_end
        elif current_start is not None:
            merged.append((current_start, current_end))
            current_start = None
    if current_start is not None:
        merged.append((current_start, current_end))
    kept = sum(not qualifies and _HANGUL_RE.search(text, start, end) is not None for qualifies, start, end in units)
    return (merged, skipped, kept)


_TextPlan = tuple[list[tuple[int, int]], bool, int]
_MAX_PLANS = 10_000
_plans: dict[tuple[bytes, float], _TextPlan] = {}


def _plan_text(text: str, min_share: float) -> _TextPlan:
    """``_plan_text_spans`` with a memory: every step of an agent sends the whole conversation again."""
    key = (hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest(), min_share)
    if key not in _plans:
        if len(_plans) >= _MAX_PLANS:
            _plans.clear()
        _plans[key] = _plan_text_spans(text, min_share)
    return _plans[key]


def plan_segments(body: dict[str, Any], min_share: float) -> SegmentPlan:
    """Select translatable Korean segments across all user messages without mutating ``body``."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return SegmentPlan(segments=[], korean_turn=False, parts_skipped_payload=0)

    last_user_idx = _last_user_index(messages)
    latest_msg_idx = len(messages) - 1 if last_message_is_user(body) else None

    segments: list[Segment] = []
    parts_skipped_payload = 0
    korean_kept = 0
    korean_turn = False

    for msg_index, message in enumerate(messages):
        if not (isinstance(message, Mapping) and message.get("role") == "user"):
            continue
        is_latest = msg_index == latest_msg_idx
        content = message.get("content")
        msg_had_segment = False
        msg_kept = 0

        if isinstance(content, str):
            spans, skipped, msg_kept = _plan_text(content, min_share)
            parts_skipped_payload += int(skipped)
            for span_start, span_end in spans:
                segments.append(
                    Segment(
                        msg_index=msg_index,
                        part_index=None,
                        start=span_start,
                        end=span_end,
                        text=content[span_start:span_end],
                        latest=is_latest,
                    )
                )
                msg_had_segment = True
        elif isinstance(content, list):
            # With several text parts a part with a marker other than a reminder is skipped whole; skipping single
            # paragraphs of it applies only to string content and to a list holding one text part.
            multi_text = sum(1 for item in content if isinstance(item, Mapping) and item.get("type") == "text") > 1
            for part_index, part in enumerate(content):
                if not (isinstance(part, Mapping) and part.get("type") == "text"):
                    continue
                text = part.get("text")
                if not isinstance(text, str):
                    continue
                if multi_text and _is_payload_text(_REMINDER_RE.sub("", text)):
                    parts_skipped_payload += 1
                    msg_kept += _HANGUL_RE.search(text) is not None
                    continue
                spans, skipped, kept = _plan_text(text, min_share)
                parts_skipped_payload += int(skipped)
                msg_kept += kept
                for span_start, span_end in spans:
                    segments.append(
                        Segment(
                            msg_index=msg_index,
                            part_index=part_index,
                            start=span_start,
                            end=span_end,
                            text=text[span_start:span_end],
                            latest=is_latest,
                        )
                    )
                    msg_had_segment = True

        if msg_index == last_user_idx:
            korean_turn = msg_had_segment
            korean_kept = msg_kept

    return SegmentPlan(
        segments=segments,
        korean_turn=korean_turn,
        parts_skipped_payload=parts_skipped_payload,
        korean_kept=korean_kept,
    )


def _replace_text_segments(text: str, segments: list[Segment], translations: Mapping[str, str]) -> str:
    pieces: list[str] = []
    cursor = 0
    for segment in sorted(segments, key=lambda item: item.start):
        pieces.append(text[cursor : segment.start])
        pieces.append(translations.get(segment.text, segment.text))
        cursor = segment.end
    pieces.append(text[cursor:])
    return "".join(pieces)


def apply_translations(body: dict[str, Any], plan: SegmentPlan, translations: Mapping[str, str]) -> dict[str, Any]:
    """Return a shallow-copied ``body`` with planned segments replaced via ``translations``."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not plan.segments or not translations:
        return dict(body)

    by_message: dict[int, dict[int | None, list[Segment]]] = {}
    for segment in plan.segments:
        by_message.setdefault(segment.msg_index, {}).setdefault(segment.part_index, []).append(segment)

    new_messages: list[Any] | None = None

    for msg_index, parts_map in by_message.items():
        if not (0 <= msg_index < len(messages)):
            continue
        message = messages[msg_index]
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")

        if None in parts_map and isinstance(content, str):
            new_content = _replace_text_segments(content, parts_map[None], translations)
            if new_content != content:
                if new_messages is None:
                    new_messages = list(messages)
                updated_message = dict(message)
                updated_message["content"] = new_content
                new_messages[msg_index] = updated_message
        elif isinstance(content, list):
            new_parts: list[Any] | None = None
            for part_index, part_segments in parts_map.items():
                if part_index is None or not (0 <= part_index < len(content)):
                    continue
                part = content[part_index]
                if not isinstance(part, Mapping):
                    continue
                text = part.get("text")
                if not isinstance(text, str):
                    continue
                new_text = _replace_text_segments(text, part_segments, translations)
                if new_text != text:
                    if new_parts is None:
                        new_parts = list(content)
                    updated_part = dict(part)
                    updated_part["text"] = new_text
                    new_parts[part_index] = updated_part
            if new_parts is not None:
                if new_messages is None:
                    new_messages = list(messages)
                updated_message = dict(message)
                updated_message["content"] = new_parts
                new_messages[msg_index] = updated_message

    new_body = dict(body)
    if new_messages is not None:
        new_body["messages"] = new_messages
    return new_body


def _instruction_present(messages: list[Any], text: str) -> bool:
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") not in ("system", "developer"):
            continue
        content = message.get("content")
        if isinstance(content, str) and text in content:
            return True
        if isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping) and part.get("type") == "text":
                    part_text = part.get("text")
                    if isinstance(part_text, str) and text in part_text:
                        return True
    return False


def inject_instruction(body: dict[str, Any], text: str) -> dict[str, Any]:
    """Append ``text`` to the leading system message or insert one when absent."""
    messages = body.get("messages")
    if not text or not isinstance(messages, list):
        return dict(body)
    if _instruction_present(messages, text):
        return dict(body)

    new_body = dict(body)
    if messages and isinstance(messages[0], Mapping) and messages[0].get("role") in ("system", "developer"):
        first = messages[0]
        content = first.get("content")
        updated_first = dict(first)
        if isinstance(content, str):
            updated_first["content"] = f"{content}\n\n{text}" if content else text
        elif isinstance(content, list):
            updated_first["content"] = [*content, {"type": "text", "text": text}]
        elif content is None:
            updated_first["content"] = text
        else:
            return new_body
        new_messages = list(messages)
        new_messages[0] = updated_first
        new_body["messages"] = new_messages
        return new_body

    new_body["messages"] = [{"role": "system", "content": text}, *messages]
    return new_body


def is_structured_request(body: dict[str, Any]) -> bool:
    """Return True when the request constrains output format or forces a tool call."""
    response_format = body.get("response_format")
    if isinstance(response_format, Mapping) and response_format.get("type") in ("json_object", "json_schema"):
        return True

    if any(bool(body.get(key)) for key in _STRUCTURED_KEYS):
        return True

    tool_choice = body.get("tool_choice")
    if tool_choice == "required":
        return True
    if isinstance(tool_choice, Mapping) and bool(tool_choice):
        return True

    return False
