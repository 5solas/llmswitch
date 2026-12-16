"""Streaming and whole-text answer judge for Korean enforcement (standard library only)."""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Literal

from llmswitch.translate.common import DONE, NOTICE_TEXT, SseEvent, sse_event
from llmswitch.translate.hangul import hangul_share

Label = str

_EventKind = Literal["error", "meta", "done", "tool", "finish", "content", "reasoning", "other"]
_State = Literal["start", "hold", "buffer", "passthrough"]

_DEFAULT_HOLD_CHARS = 200
_DEFAULT_HOLD_MAX_S = 2.0
_DEFAULT_HOLD_EXTEND_S = 10.0
_DEFAULT_MIN_LETTERS = 20
_DEFAULT_MIN_HANGUL_SHARE = 0.3
_DEFAULT_REMEDY = "translate"

_MARKUP_MARKERS: tuple[str, ...] = ("<think>", "</think>", "<tool_call>", "<|channel>")
_TOOL_JSON_PREFIX_RE = re.compile(r'^(?:\[\s*)?\{\s*"name"\s*:')
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_HEADER_KEYS: tuple[str, ...] = ("id", "object", "created", "model")


def _has_markup_leak(text: str) -> bool:
    for marker in _MARKUP_MARKERS:
        if marker in text:
            return True
    return _TOOL_JSON_PREFIX_RE.match(text.lstrip()) is not None


def _is_json_answer(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return False
    return isinstance(parsed, (dict, list))


def _split_paragraphs(text: str) -> list[str]:
    paragraphs: list[str] = []
    current_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    for raw_line in text.splitlines(keepends=True):
        body = raw_line.rstrip("\r\n")
        if fence_char:
            current_lines.append(raw_line)
            stripped = body.lstrip(" ")
            leading_spaces = len(body) - len(stripped)
            if leading_spaces <= 3 and stripped:
                trimmed = stripped.rstrip(" \t")
                if len(trimmed) >= fence_len and set(trimmed) == {fence_char}:
                    fence_char = ""
                    fence_len = 0
            continue

        match = _FENCE_OPEN_RE.match(body)
        if match is not None:
            marker = match.group(1)
            info = match.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                current_lines.append(raw_line)
                continue

        if body.strip() == "":
            if current_lines:
                paragraphs.append("".join(current_lines))
                current_lines = []
        else:
            current_lines.append(raw_line)

    if current_lines:
        paragraphs.append("".join(current_lines))
    return paragraphs


_INLINE_CODE_RE = re.compile(r"`+[^`\r\n]*`+")


def _prose_outside_code(text: str) -> str:
    """Return ``text`` without fenced code blocks (an unclosed fence runs to the end) and inline code."""
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for raw_line in text.splitlines(keepends=True):
        body = raw_line.rstrip("\r\n")
        if fence_char:
            stripped = body.lstrip(" ")
            if len(body) - len(stripped) <= 3 and stripped:
                trimmed = stripped.rstrip(" \t")
                if len(trimmed) >= fence_len and set(trimmed) == {fence_char}:
                    fence_char = ""
                    fence_len = 0
            continue
        match = _FENCE_OPEN_RE.match(body)
        if match is not None:
            marker = match.group(1)
            if not (marker[0] == "`" and "`" in match.group(2)):
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        kept.append(raw_line)
    return _INLINE_CODE_RE.sub("", "".join(kept))


def _prose_ready(prose: str, hold_chars: int, min_letters: int) -> bool:
    """Ruling R12 (a) and (b): enough prose after code, or a paragraph break after enough letters."""
    if len(prose.strip()) >= hold_chars:
        return True
    start = 0
    while True:
        index = prose.find("\n\n", start)
        if index < 0:
            return False
        if hangul_share(prose[:index], "en-ko")[1] >= min_letters:
            return True
        start = index + 2


def judge_text(text: str, answer: dict[str, Any]) -> tuple[Label, float, int]:
    """Judge a complete answer text, including markup leak, JSON, and few-letters checks."""
    share, letters = hangul_share(text, "en-ko")
    if _has_markup_leak(text):
        return ("markup-leak", share, letters)
    # Check JSON before min_letters because en-ko masking strips double-quoted JSON strings.
    if _is_json_answer(text):
        return ("not-judged:structured", share, letters)
    min_letters = int(answer.get("min_letters", _DEFAULT_MIN_LETTERS))
    min_share = float(answer.get("min_hangul_share", _DEFAULT_MIN_HANGUL_SHARE))
    if letters < min_letters:
        return ("none-few-letters", share, letters)
    if share >= min_share:
        return ("korean", share, letters)
    return ("english", share, letters)


def mid_switch(text: str, answer: dict[str, Any]) -> bool:
    """Return True if ``text`` starts in Korean and later contains an English paragraph."""
    min_letters = int(answer.get("min_letters", _DEFAULT_MIN_LETTERS))
    min_share = float(answer.get("min_hangul_share", _DEFAULT_MIN_HANGUL_SHARE))
    saw_korean_start = False

    for paragraph in _split_paragraphs(text):
        share, letters = hangul_share(paragraph, "en-ko")
        if letters == 0:
            continue
        if not saw_korean_start:
            if share >= min_share:
                saw_korean_start = True
                continue
            return False
        if letters >= min_letters and share < min_share:
            return True
    return False


def _classify_event(event: SseEvent) -> tuple[_EventKind, str]:
    if event.done:
        return ("done", "")
    data = event.data
    if not isinstance(data, dict):
        return ("other", "")
    if data.get("error") is not None:
        return ("error", "")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ("meta", "")
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        return ("meta", "")
    raw_delta = first_choice.get("delta")
    delta = raw_delta if isinstance(raw_delta, dict) else {}
    raw_content = delta.get("content")
    content = raw_content if isinstance(raw_content, str) else ""
    if delta.get("tool_calls"):
        return ("tool", content)
    if first_choice.get("finish_reason") is not None:
        return ("finish", content)
    if content:
        return ("content", content)
    if delta.get("reasoning") or delta.get("reasoning_content"):
        return ("reasoning", "")
    return ("other", "")


def _strip_finish_content(event: SseEvent) -> SseEvent:
    if not isinstance(event.data, dict):
        return event
    choices = event.data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return event
    delta = choices[0].get("delta")
    if not isinstance(delta, dict) or "content" not in delta:
        return event
    cleaned = copy.deepcopy(event.data)
    del cleaned["choices"][0]["delta"]["content"]
    return sse_event(cleaned)


class AnswerJudge:
    """State machine for streaming Korean answer enforcement (no network, no clock).

    Labels ``markup-leak`` and ``not-judged:structured`` get no failure notice: the choice stays
    untouched and the text is relayed as is, so a notice would only corrupt tool markup or JSON.
    ``not-judged:n>1`` (a chunk with a choice index other than 0) switches to passthrough as well.
    """

    def __init__(self, answer: dict[str, Any], *, notice: bool, now: float) -> None:
        self._answer = answer
        self._notice = notice
        self._created_at = now
        self._state: _State = "start"

        self._hold_started_at: float | None = None
        self._held: list[tuple[SseEvent, _EventKind]] = []
        self._all_content: list[str] = []
        self._first_chunk_meta: dict[str, Any] = {}

        self._saw_finish = False
        self._saw_done = False
        self._saw_tool = False
        self._done_emitted = False
        self._notice_emitted = False
        self._extended = False

        self.label: Label | None = None
        self.share: float | None = None
        self.hold_ms: int | None = None
        self.mid_switch: bool = False
        self.english_preface_tool_turn: bool = False
        self.error: str | None = None

    def _record_meta(self, data: dict[str, Any] | None) -> None:
        if not isinstance(data, dict):
            return
        for key in _HEADER_KEYS:
            if key not in self._first_chunk_meta and key in data:
                self._first_chunk_meta[key] = data[key]

    def _synth_content_chunk(self, text: str) -> SseEvent:
        payload: dict[str, Any] = {}
        for key in _HEADER_KEYS:
            if key in self._first_chunk_meta:
                payload[key] = self._first_chunk_meta[key]
        payload["choices"] = [{"index": 0, "delta": {"content": text}, "finish_reason": None}]
        return sse_event(payload)

    def _set_hold_ms(self, now: float) -> None:
        if self.hold_ms is None and self._hold_started_at is not None:
            self.hold_ms = max(0, int(round((now - self._hold_started_at) * 1000)))

    def _flush_held(self, *, prepend_notice: bool) -> list[SseEvent]:
        output: list[SseEvent] = []
        if prepend_notice and self._notice and not self._notice_emitted:
            output.append(self._synth_content_chunk(NOTICE_TEXT))
            self._notice_emitted = True
        for held_event, held_kind in self._held:
            output.append(held_event)
            if held_kind == "done":
                self._done_emitted = True
        self._held.clear()
        return output

    def _update_mid_switch(self) -> None:
        if self._saw_tool or self.error is not None or self.label in ("tool", "markup-leak", "not-judged:structured"):
            return
        if not self._all_content:
            return
        if mid_switch("".join(self._all_content), self._answer):
            self.mid_switch = True

    def _maybe_judge(self, now: float, *, stream_ended: bool) -> list[SseEvent]:
        text = "".join(self._all_content)
        if _has_markup_leak(text):
            self.label = "markup-leak"
            self._set_hold_ms(now)
            output = self._flush_held(prepend_notice=False)
            self._state = "passthrough"
            return output

        hold_chars = int(self._answer.get("hold_chars", _DEFAULT_HOLD_CHARS))
        hold_max_s = float(self._answer.get("hold_max_s", _DEFAULT_HOLD_MAX_S))
        hold_extend_s = float(self._answer.get("hold_extend_s", _DEFAULT_HOLD_EXTEND_S))
        min_letters = int(self._answer.get("min_letters", _DEFAULT_MIN_LETTERS))
        min_share = float(self._answer.get("min_hangul_share", _DEFAULT_MIN_HANGUL_SHARE))
        remedy = str(self._answer.get("remedy", _DEFAULT_REMEDY))

        elapsed = 0.0 if self._hold_started_at is None else now - self._hold_started_at

        if not self._extended and not stream_ended and len(text) < hold_chars and elapsed < hold_max_s:
            return []

        share, letters = hangul_share(text, "en-ko")

        # After a code-first extension, judge only the prose that follows the code (Ruling R12):
        # an English identifier at the start of a Korean answer must not decide the verdict.
        if (
            self._extended
            and not stream_ended
            and elapsed < hold_extend_s
            and letters >= min_letters
            and not _prose_ready(_prose_outside_code(text), hold_chars, min_letters)
        ):
            return []

        if stream_ended and _is_json_answer(text):
            self.label = "not-judged:structured"
            self.share = share
            self._set_hold_ms(now)
            output = self._flush_held(prepend_notice=False)
            self._state = "passthrough"
            return output

        if letters < min_letters:
            if not stream_ended and elapsed < hold_extend_s:
                self._extended = True
                return []
            self.label = "none-few-letters"
            self.share = share
            self._set_hold_ms(now)
            output = self._flush_held(prepend_notice=True)
            self._state = "passthrough"
            return output

        if share >= min_share:
            self.label = "korean"
            self.share = share
            self._set_hold_ms(now)
            output = self._flush_held(prepend_notice=True)
            self._state = "passthrough"
            if stream_ended:
                self._update_mid_switch()
            return output

        self.label = "english"
        self.share = share
        self._set_hold_ms(now)
        if remedy == "none":
            output = self._flush_held(prepend_notice=True)
            self._state = "passthrough"
            return output

        self._state = "buffer"
        return []

    @staticmethod
    def _has_extra_choice(ev: SseEvent) -> bool:
        data = ev.data
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
            return False
        for choice in data["choices"]:
            if isinstance(choice, dict) and choice.get("index", 0) not in (0, None):
                return True
        return False

    def feed(self, ev: SseEvent, now: float) -> list[SseEvent]:
        """Feed one parsed SSE event and return events to emit immediately."""
        kind, content = _classify_event(ev)

        if kind == "error":
            self.error = "upstream-event"
            if self._state in ("hold", "buffer"):
                output = self._flush_held(prepend_notice=False)
                output.append(ev)
                self._state = "passthrough"
                return output
            self._state = "passthrough"
            return [ev]

        if self._has_extra_choice(ev):
            # n>1: the judge reads choices[0] only, so it cannot judge several answers; pass everything through.
            self.label = "not-judged:n>1"
            self._set_hold_ms(now)
            output = self._flush_held(prepend_notice=False)
            output.append(ev)
            self._state = "passthrough"
            return output

        self._record_meta(ev.data)

        if self._state == "start":
            if kind == "tool":
                self._saw_tool = True
                self.label = "tool"
                self._state = "passthrough"
                return [ev]
            if kind == "content":
                self._state = "hold"
                self._hold_started_at = now
                self._held.append((ev, kind))
                self._all_content.append(content)
                return self._maybe_judge(now, stream_ended=False)
            if kind == "finish":
                self._saw_finish = True
                if content:
                    self._state = "hold"
                    self._hold_started_at = now
                    self._held.append((ev, kind))
                    self._all_content.append(content)
                    return self._maybe_judge(now, stream_ended=True)
                self._state = "passthrough"
                return [ev]
            if kind == "done":
                self._saw_done = True
                self._done_emitted = True
                self._state = "passthrough"
                return [ev]
            return [ev]

        if self._state == "hold":
            if kind == "tool":
                self._saw_tool = True
                self.label = "tool"
                self._set_hold_ms(now)
                output = self._flush_held(prepend_notice=False)
                output.append(ev)
                self._state = "passthrough"
                return output
            self._held.append((ev, kind))
            if content:
                self._all_content.append(content)
            if kind == "finish":
                self._saw_finish = True
                return self._maybe_judge(now, stream_ended=True)
            if kind == "done":
                self._saw_done = True
                return self._maybe_judge(now, stream_ended=True)
            return self._maybe_judge(now, stream_ended=False)

        if self._state == "buffer":
            if kind == "tool":
                self._saw_tool = True
                self.label = "tool"
                self.english_preface_tool_turn = True
                output = self._flush_held(prepend_notice=False)
                output.append(ev)
                self._state = "passthrough"
                return output
            self._held.append((ev, kind))
            if content:
                self._all_content.append(content)
            if kind == "finish":
                self._saw_finish = True
                if _is_json_answer("".join(self._all_content)):
                    self.label = "not-judged:structured"
                    output = self._flush_held(prepend_notice=False)
                    self._state = "passthrough"
                    return output
                return []
            if kind == "done":
                self._saw_done = True
                if _is_json_answer("".join(self._all_content)):
                    self.label = "not-judged:structured"
                    output = self._flush_held(prepend_notice=False)
                    self._state = "passthrough"
                    return output
                return []
            return []

        # passthrough
        if kind == "done":
            if self._done_emitted:
                return []
            self._saw_done = True
            self._done_emitted = True
            self._update_mid_switch()
            return [ev]
        if kind == "tool":
            self._saw_tool = True
            return [ev]
        if content:
            self._all_content.append(content)
        if kind == "finish":
            self._saw_finish = True
            self._update_mid_switch()
        return [ev]

    def tick(self, now: float) -> list[SseEvent]:
        """Advance clock-dependent hold thresholds (``hold_max_s`` and ``hold_extend_s``)."""
        if self._state != "hold":
            return []
        return self._maybe_judge(now, stream_ended=False)

    @property
    def decided(self) -> bool:
        """True once everything that follows is passed on as it comes."""
        return self._state == "passthrough"

    @property
    def wants_remedy(self) -> bool:
        """True once an English answer is buffered and ``[DONE]`` has been fed.

        Chunks fed between the finish chunk and ``[DONE]`` (the include_usage chunk) stay held and
        ``finish_remedy`` emits them in their original order before ``[DONE]``.
        """
        return self._state == "buffer" and self._saw_done

    def remedy_text(self) -> str:
        """Return the complete buffered English text, including any finish-chunk content."""
        return "".join(self._all_content)

    def finish_remedy(self, corrected: str | None) -> list[SseEvent]:
        """Emit either the corrected Korean answer or the original buffered events on failure."""
        if self._state != "buffer":
            return []

        if corrected is None:
            output = self._flush_held(prepend_notice=True)
            self._state = "passthrough"
            return output

        output: list[SseEvent] = []
        if self._notice and not self._notice_emitted:
            output.append(self._synth_content_chunk(NOTICE_TEXT))
            self._notice_emitted = True

        output.append(self._synth_content_chunk(corrected))

        done_event: SseEvent | None = None
        for held_event, held_kind in self._held:
            if held_kind == "content":
                continue
            if held_kind == "done":
                done_event = held_event
            elif held_kind == "finish":
                output.append(_strip_finish_content(held_event))
            else:
                output.append(held_event)

        output.append(DONE if done_event is None else done_event)
        self._done_emitted = True
        self._held.clear()
        self._state = "passthrough"
        return output

    def is_holding(self) -> bool:
        """Return True while chunks are withheld in ``hold`` or ``buffer`` state."""
        return self._state in ("hold", "buffer")
