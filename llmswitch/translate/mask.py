"""Placeholder masking and chunk splitting for translation (standard library only)."""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

from llmswitch.translate.common import Direction

PLACEHOLDER = "⟦{}⟧"

_PLACEHOLDER_RE = re.compile(r"⟦(\d+)⟧")
_PLACEHOLDER_BLOCK_RE = re.compile(r"⟦[^⟦⟧]*⟧")

_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)$")
_INDENTED_CODE_LINE_RE = re.compile(r"^(?: {4,}|\t)\S")

_MODEL_MARKUP_RE = re.compile(
    r"<think>.*?</think>|<tool_call>.*?</tool_call>|<\|channel>.*?<channel\|>",
    re.DOTALL,
)

# Stack-trace frames require leading whitespace and full-line shape so prose like "at main.py:42 is..." is skipped.
_LOG_LINE_RE = re.compile(
    r"^(?:"
    r"[ \t]*(?:"
    r"\[?(?:\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)\]?(?:[\s:\]|-]|$)"
    r"|Traceback\b"
    r"|(?:\[ERROR\]|ERROR(?::|\b)|[Ee]rror(?:\[[^\]]+\])?:)"
    r")"
    r'|[ \t]+File "[^"\r\n]+", line \d+'
    r"|[ \t]+at[ \t]+(?:[^\s(]+[ \t]*\([^\s():]+(?:[/\\][^\s():]*|\.[A-Za-z0-9]{1,5}):\d+(?::\d+)?\)"
    r"|[^\s():]+(?:[/\\][^\s():]*|\.[A-Za-z0-9]{1,5}):\d+(?::\d+)?)[ \t]*$"
    r")"
)

_INLINE_CODE_RE = re.compile(r"(`+)(?!`)([^\r\n]+?)(?<!`)\1(?!`)")

# Combined so whichever opening quote appears first wins over nested quotes.
_QUOTE_RE = re.compile(
    r'"(?:[^"\\\r\n]|\\.)[^"\\\r\n]*(?:\\.[^"\\\r\n]*)*"'
    r"|(?<![A-Za-z0-9_])'(?:[^'\\\r\n]|\\.|(?<=[A-Za-z])'(?=[A-Za-z]))+'(?![A-Za-z0-9_])"
    r"|“[^“”\r\n]+”"
    r"|‘(?:[^‘’\r\n]|(?<=[A-Za-z])’(?=[A-Za-z]))+’"
    r"|「[^「」\r\n]+」"
    r"|『[^『』\r\n]+』"
)

_URL_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s)\]>\"'`]+")
_SLASH_CMD_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_:-]*(?=$|[\s,.;:!?)\]}>])", re.MULTILINE)

# Split unclaimed text into delimiter-bounded tokens first so path/filename matching stays O(n).
_TOKEN_RE = re.compile(r"[^\s()\[\]{}<>\"'`,;!?=]+")

_ASCII_SEG = r"[A-Za-z0-9._~+@%-]+"
_NONASCII_SEG = r"[^\x00-\x7f\s()\[\]{}<>\"'`,;!?/\\]+(?:\.[A-Za-z0-9]{1,5})?"
_PATH_SEG = rf"(?:{_ASCII_SEG}|{_NONASCII_SEG})"

# Anchored with .match() at token start so non-path prefixes (e.g. Hangul in "입력/출력/결과") never match mid-token.
_PATH_RE = re.compile(
    rf"[A-Za-z]:[/\\]{_PATH_SEG}(?:[/\\]{_PATH_SEG})*[/\\]?"
    rf"|\\\\{_PATH_SEG}\\{_PATH_SEG}(?:\\{_PATH_SEG})*\\?"
    rf"|~[/\\]{_PATH_SEG}(?:[/\\]{_PATH_SEG})*[/\\]?"
    rf"|\.\.?[/\\]{_PATH_SEG}(?:[/\\]{_PATH_SEG})*[/\\]?"
    rf"|/(?:{_PATH_SEG}/)+{_PATH_SEG}/?"
    rf"|{_ASCII_SEG}(?:\\{_PATH_SEG})+\\?"
    rf"|{_ASCII_SEG}(?:/{_ASCII_SEG}){{2,}}/?"
    rf"|{_ASCII_SEG}/{_ASCII_SEG}\.[A-Za-z][A-Za-z0-9]{{0,4}}(?![A-Za-z0-9_./\\-])"
)

_FILENAME_TOKEN_RE = re.compile(
    r"([^\s()\[\]{}<>\"'`@,;!?/\\:]*[^\s()\[\]{}<>\"'`@,;!?/\\:.])"
    r"\.([A-Za-z0-9]{1,5})"
    r"(?=$|\.$|:|[^\x00-\x7f])"
)
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_CANARY_RE = re.compile(r"LLMSWITCH-TEST-[0-9A-Fa-f]+")  # `llm test` looks for it in what a tool really sends


@dataclass(frozen=True)
class Masked:
    text: str
    spans: tuple[str, ...]


def _overlaps(occupied: list[tuple[int, int]], start: int, end: int) -> bool:
    position = bisect.bisect_left(occupied, (start, end))
    if position > 0 and occupied[position - 1][1] > start:
        return True
    if position < len(occupied) and occupied[position][0] < end:
        return True
    return False


def _claim(occupied: list[tuple[int, int]], start: int, end: int) -> bool:
    if end <= start or _overlaps(occupied, start, end):
        return False
    bisect.insort(occupied, (start, end))
    return True


def _iter_unclaimed(text_length: int, occupied: list[tuple[int, int]]) -> list[tuple[int, int]]:
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for start, end in occupied:
        if start > cursor:
            gaps.append((cursor, start))
        cursor = end
    if cursor < text_length:
        gaps.append((cursor, text_length))
    return gaps


def _iter_lines(text: str) -> list[tuple[int, int, str]]:
    lines: list[tuple[int, int, str]] = []
    offset = 0
    for raw_line in text.splitlines(keepends=True):
        body = raw_line.rstrip("\r\n")
        lines.append((offset, offset + len(body), body))
        offset += len(raw_line)
    return lines


def _claim_code_fences(text: str, lines: list[tuple[int, int, str]], occupied: list[tuple[int, int]]) -> None:
    fence_start: int | None = None
    fence_char = ""
    fence_len = 0

    for line_start, line_end, body in lines:
        if fence_start is None:
            match = _FENCE_OPEN_RE.match(body)
            if match is None:
                continue
            marker = match.group(1)
            info = match.group(2)
            # CommonMark forbids backticks in a backtick fence info string; treat as inline code instead.
            if marker[0] == "`" and "`" in info:
                continue
            fence_start = line_start
            fence_char = marker[0]
            fence_len = len(marker)
        else:
            trimmed = body.strip(" \t")
            if len(trimmed) >= fence_len and set(trimmed) == {fence_char}:
                _claim(occupied, fence_start, line_end)
                fence_start = None

    if fence_start is not None:
        _claim(occupied, fence_start, len(text))


def _claim_diff_hunks(lines: list[tuple[int, int, str]], occupied: list[tuple[int, int]]) -> None:
    hunk_start: int | None = None
    hunk_end = 0

    for line_start, line_end, body in lines:
        if _overlaps(occupied, line_start, max(line_end, line_start + 1)):
            if hunk_start is not None:
                _claim(occupied, hunk_start, hunk_end)
                hunk_start = None
            continue

        if body.startswith("@@ "):
            if hunk_start is not None:
                _claim(occupied, hunk_start, hunk_end)
            hunk_start = line_start
            hunk_end = line_end
        elif hunk_start is not None:
            if body.startswith(("+", "-", " ")) or body.startswith("\\ No newline"):
                hunk_end = line_end
            else:
                _claim(occupied, hunk_start, hunk_end)
                hunk_start = None

    if hunk_start is not None:
        _claim(occupied, hunk_start, hunk_end)


def _claim_indented_code(lines: list[tuple[int, int, str]], occupied: list[tuple[int, int]]) -> None:
    block_start: int | None = None
    block_end = 0
    previous_was_blank = True

    for line_start, line_end, body in lines:
        if _overlaps(occupied, line_start, max(line_end, line_start + 1)):
            if block_start is not None:
                _claim(occupied, block_start, block_end)
                block_start = None
            previous_was_blank = False
            continue

        is_blank = body.strip() == ""
        is_indented = bool(_INDENTED_CODE_LINE_RE.match(body))

        if block_start is None:
            if is_indented and previous_was_blank:
                block_start = line_start
                block_end = line_end
        else:
            if is_indented:
                block_end = line_end
            elif not is_blank:
                _claim(occupied, block_start, block_end)
                block_start = None

        previous_was_blank = is_blank

    if block_start is not None:
        _claim(occupied, block_start, block_end)


def _claim_log_lines(lines: list[tuple[int, int, str]], occupied: list[tuple[int, int]]) -> None:
    for line_start, line_end, body in lines:
        if line_end <= line_start or _overlaps(occupied, line_start, line_end):
            continue
        if _LOG_LINE_RE.match(body):
            _claim(occupied, line_start, line_end)


def _claim_regex(
    text: str,
    pattern: re.Pattern[str],
    occupied: list[tuple[int, int]],
) -> None:
    for gap_start, gap_end in _iter_unclaimed(len(text), occupied):
        for match in pattern.finditer(text, gap_start, gap_end):
            start, end = match.span()
            _claim(occupied, start, end)


def _claim_urls(text: str, occupied: list[tuple[int, int]]) -> None:
    for gap_start, gap_end in _iter_unclaimed(len(text), occupied):
        if text.find("://", gap_start, gap_end) == -1:
            continue
        for match in _URL_RE.finditer(text, gap_start, gap_end):
            start, end = match.span()
            scheme_sep = text.find("://", start, end)
            min_end = scheme_sep + 3 if scheme_sep != -1 else start
            while end > min_end and text[end - 1] in ".,;:!?":
                end -= 1
            if end > min_end:
                _claim(occupied, start, end)


def _claim_paths(text: str, occupied: list[tuple[int, int]]) -> None:
    for gap_start, gap_end in _iter_unclaimed(len(text), occupied):
        for token_match in _TOKEN_RE.finditer(text, gap_start, gap_end):
            token = token_match.group(0)
            if "/" not in token and "\\" not in token:
                continue
            path_match = _PATH_RE.match(token)
            if path_match is None:
                continue
            start = token_match.start()
            end = start + path_match.end()
            while end > start and text[end - 1] in ".:":
                if text[end - 1] == "." and end - 2 >= start and text[end - 2] == ".":
                    break
                end -= 1
            _claim(occupied, start, end)


def _claim_filenames(text: str, occupied: list[tuple[int, int]]) -> None:
    for gap_start, gap_end in _iter_unclaimed(len(text), occupied):
        for token_match in _TOKEN_RE.finditer(text, gap_start, gap_end):
            token = token_match.group(0)
            if "." not in token or "@" in token or "/" in token or "\\" in token:
                continue
            name_match = _FILENAME_TOKEN_RE.match(token)
            if name_match is None:
                continue
            extension = name_match.group(2)
            if not _ASCII_LETTER_RE.search(extension):
                continue
            start = token_match.start()
            end = start + name_match.end()
            # Avoid abbreviations like "e.g." or "i.e." where a 1-letter suffix is followed by a period.
            if len(extension) == 1 and end < len(text) and text[end] == ".":
                continue
            _claim(occupied, start, end)


def _find_spans(text: str, direction: Direction) -> list[tuple[int, int]]:
    if not text:
        return []

    occupied: list[tuple[int, int]] = []
    lines = _iter_lines(text)

    _claim_code_fences(text, lines, occupied)

    if direction == "en-ko":
        _claim_regex(text, _MODEL_MARKUP_RE, occupied)
        _claim_diff_hunks(lines, occupied)
        _claim_indented_code(lines, occupied)
        _claim_log_lines(lines, occupied)

    _claim_regex(text, _INLINE_CODE_RE, occupied)
    _claim_regex(text, _QUOTE_RE, occupied)
    _claim_urls(text, occupied)
    _claim_regex(text, _SLASH_CMD_RE, occupied)
    _claim_paths(text, occupied)
    _claim_filenames(text, occupied)
    _claim_regex(text, _CANARY_RE, occupied)
    # Claim remaining literal ⟦n⟧ tokens so unmask() always sees an exact one-to-one mapping.
    _claim_regex(text, _PLACEHOLDER_RE, occupied)

    return occupied


def mask(text: str, direction: Direction) -> Masked:
    """Replace non-translatable spans in ``text`` with ``⟦n⟧`` placeholders."""
    spans = _find_spans(text, direction)
    if not spans:
        return Masked(text=text, spans=())

    parts: list[str] = []
    extracted: list[str] = []
    cursor = 0
    for index, (start, end) in enumerate(spans):
        parts.append(text[cursor:start])
        parts.append(PLACEHOLDER.format(index))
        extracted.append(text[start:end])
        cursor = end
    parts.append(text[cursor:])
    return Masked(text="".join(parts), spans=tuple(extracted))


def unmask(text: str, masked: Masked) -> str | None:
    """Restore placeholders in ``text``; return ``None`` unless each placeholder occurs exactly once."""
    expected_count = len(masked.spans)
    seen: set[int] = set()

    for match in _PLACEHOLDER_RE.finditer(text):
        index = int(match.group(1))
        if index >= expected_count or match.group(0) != PLACEHOLDER.format(index):
            return None
        if index in seen:
            return None
        seen.add(index)

    if len(seen) != expected_count:
        return None
    if expected_count == 0:
        return text

    return _PLACEHOLDER_RE.sub(lambda match: masked.spans[int(match.group(1))], text)


def strip_masked(text: str, direction: Direction) -> str:
    """Return ``text`` with all maskable spans removed."""
    spans = _find_spans(text, direction)
    if not spans:
        return text

    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def split_chunks(masked_text: str, chunk_chars: int) -> list[str]:
    """Split ``masked_text`` into chunks at exact ``\\n\\n`` boundaries outside placeholders.

    The exact two-character ``\\n\\n`` split separator is omitted between chunks so that
    ``"\\n\\n".join(chunks) == masked_text`` holds verbatim (longer newline runs keep their
    extra newlines inside the neighbouring chunk). Segments are greedily packed to stay at
    or under ``chunk_chars`` when possible; a single segment longer than ``chunk_chars`` is
    kept whole and never cut.
    """
    segments: list[str] = []
    start = 0
    index = 0
    length = len(masked_text)

    while index < length:
        if masked_text[index] == "⟦":
            placeholder_match = _PLACEHOLDER_BLOCK_RE.match(masked_text, index)
            if placeholder_match is not None:
                index = placeholder_match.end()
                continue
        if masked_text[index : index + 2] == "\n\n":
            segments.append(masked_text[start:index])
            index += 2
            start = index
            continue
        index += 1
    segments.append(masked_text[start:])

    chunks: list[str] = []
    current = segments[0]
    for segment in segments[1:]:
        candidate = f"{current}\n\n{segment}"
        if len(candidate) <= chunk_chars:
            current = candidate
        else:
            chunks.append(current)
            current = segment
    chunks.append(current)
    return chunks
