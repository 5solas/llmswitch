"""JSONC parser and formatter supporting comments, trailing commas, and UTF-8 BOM."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any


def _strip_comments(text: str) -> str:
    """Remove // and /* */ comments outside JSON string literals."""
    output: list[str] = []
    index = 0
    length = len(text)
    in_string = False

    while index < length:
        char = text[index]
        if in_string:
            output.append(char)
            if char == "\\":
                if index + 1 < length:
                    output.append(text[index + 1])
                    index += 2
                    continue
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                index += 2
                while index < length and text[index] not in ("\n", "\r"):
                    index += 1
                continue
            if next_char == "*":
                index += 2
                closed = False
                while index + 1 < length:
                    if text[index] == "*" and text[index + 1] == "/":
                        index += 2
                        closed = True
                        break
                    if text[index] in ("\n", "\r"):
                        output.append(text[index])
                    index += 1
                if not closed:
                    raise ValueError("unterminated block comment in JSONC")
                output.append(" ")
                continue

        output.append(char)
        index += 1

    return "".join(output)


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before '}' or ']' outside JSON string literals."""
    output: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    previous_non_whitespace = ""

    while index < length:
        char = text[index]
        if in_string:
            output.append(char)
            if char == "\\":
                if index + 1 < length:
                    output.append(text[index + 1])
                    index += 2
                    continue
            elif char == '"':
                in_string = False
                previous_non_whitespace = '"'
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(char)
            index += 1
            continue

        if char == "," and previous_non_whitespace not in ("", "[", "{", ","):
            lookahead = index + 1
            while lookahead < length and text[lookahead] in (" ", "\t", "\r", "\n"):
                lookahead += 1
            if lookahead < length and text[lookahead] in ("}", "]"):
                index += 1
                continue

        output.append(char)
        if char not in (" ", "\t", "\r", "\n"):
            previous_non_whitespace = char
        index += 1

    return "".join(output)


def loads(text: str) -> Any:
    """Parse JSONC text with comments, trailing commas, and optional UTF-8 BOM."""
    if not isinstance(text, str):
        raise ValueError("JSONC input must be a string")
    cleaned = text[1:] if text.startswith("\ufeff") else text
    without_comments = _strip_comments(cleaned)
    without_trailing = _strip_trailing_commas(without_comments)
    return json.loads(without_trailing)


def dumps(obj: Any, header_lines: Sequence[str] = ()) -> str:
    """Format an object as indented JSON preceded by optional '// ' header comment lines."""
    body = json.dumps(obj, indent=2, ensure_ascii=False)
    prefix_lines: list[str] = []
    for raw_line in header_lines:
        split_lines = str(raw_line).splitlines() or [""]
        for line in split_lines:
            prefix_lines.append("// %s" % line if line else "//")
    if prefix_lines:
        return "\n".join(prefix_lines) + "\n" + body + "\n"
    return body + "\n"


def extract_header_lines(text: str) -> list[str]:
    """Extract leading '//' comment lines from JSONC text without their '// ' prefix."""
    cleaned = text[1:] if text.startswith("\ufeff") else text
    headers: list[str] = []
    for line in cleaned.splitlines():
        if line.startswith("// "):
            headers.append(line[3:])
        elif line.startswith("//"):
            headers.append(line[2:])
        else:
            break
    return headers
