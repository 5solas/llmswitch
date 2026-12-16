"""Reads and writes the part of YAML that settings files use, because no YAML library may be a dependency.

Supported: block and flow mappings and lists, comments, quoted strings, one-line plain values and block text with
| or >. Everything else (anchors, tags, other values continued on the next line, several documents) raises
``YamlError``, so a file is never half understood. ``dumps(loads(text))`` keeps every value, and block text line by
line as it was; comments and layout are lost.
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

_QUOTED_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\'')
_NEWLINE_RE = re.compile(r"\r\n|\r|\n")
_INT_RE = re.compile(r"0|-?[1-9][0-9]*")
_SAFE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./-]*")
_WORDS = {"true": True, "false": False, "null": None, "~": None}
_AMBIGUOUS = {"true", "false", "null", "yes", "no", "on", "off", "y", "n"}
_RESERVED = "&*!|>%@`"
_BLOCK_RE = re.compile(r"[|>](?:[+-]?[1-9]?|[1-9][+-])")
_ESCAPE_RE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|(.))", re.DOTALL)
_ESCAPES = dict(zip('0abt\tnvfre "/\\N_LP', '\0\a\b\t\t\n\v\f\r\x1b "/\\\x85\xa0\u2028\u2029', strict=True))
_UNSAFE_RE = re.compile(
    "[\x7f-\x9f\u2028\u2029\ud800-\udfff\ufeff]"
)  # in YAML some are line breaks; JSON leaves them alone


class YamlError(ValueError):
    """``lineno`` is where the text stops being understood, as in ``json.JSONDecodeError``."""

    def __init__(self, message: str, lineno: int) -> None:
        super().__init__(message)
        self.lineno = lineno


class Plain(str):
    """An unquoted value kept as written: YAML versions disagree about the type of words such as ``off``."""


class Block(str):
    """Text written below its name with | or >. It is written back from ``header`` and ``lines``, not from its value."""

    header: str
    lines: list[str]  # without the indentation


class _Line(NamedTuple):
    number: int
    indent: int
    text: str


def loads(text: str) -> Any:
    """The document as dicts, lists and scalars; ``None`` when it is empty. Raises ``YamlError``."""
    return _Reader(text).document()


def dumps(value: dict[Any, Any]) -> str:
    """Block style with two spaces per level."""
    return "\n".join(_emit(value)) + "\n" if value else "{}\n"


def has_comments(text: str) -> bool:
    """For a text that ``loads`` accepts."""
    return _Reader(text).comments


def _fail(reason: str, number: int) -> YamlError:
    return YamlError("%s (line %d)" % (reason, number), number)


def _without_comment(line: str, number: int) -> str:
    """Cuts a comment, leaving alone every # that is inside quotes or part of a word."""
    index = 0
    previous = ""  # last character that is not a space
    while index < len(line):
        char = line[index]
        if char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index]
        starts_value = index == 0 or line[index - 1] in " \t[{,:"
        if char in "\"'" and starts_value and previous in ("", ":", ",", "[", "{", "-"):
            match = _QUOTED_RE.match(line, index)
            if match is None:
                raise _fail("text in quotes must end on the same line", number)
            index = match.end()
            previous = char
            continue
        if not char.isspace():
            previous = char
        index += 1
    return line


class _Reader:
    def __init__(self, text: str) -> None:
        self.lines: list[_Line] = []
        self.blocks: dict[int, Block] = {}  # by the number of the line with the | or >
        self.comments = False
        self.at = 0
        started = False
        source = _NEWLINE_RE.split(text.removeprefix("\ufeff"))
        number = 0
        while number < len(source):
            raw = source[number]
            number += 1
            content = _without_comment(raw, number)
            self.comments |= content != raw
            content = content.rstrip()
            if not content:
                continue
            if content == "---" and not started:
                started = True
                continue
            started = True
            body = content.lstrip(" ")
            if body.startswith("\t"):
                raise _fail("tab used as indentation", number)
            indent = len(content) - len(body)
            if indent == 0 and (body.startswith(("%", "--- ", "... ")) or body in ("---", "...")):
                raise _fail("unsupported document marker", number)
            self.lines.append(_Line(number, indent, body))
            if found := _block_header(body, number):
                column, header = found
                self.blocks[number], number = _read_block(source, number, header, indent + column)

    def document(self) -> Any:
        if not self.lines:
            return None
        value = self._block(self.lines[0].indent)
        if self.at < len(self.lines):
            raise _fail("unexpected indentation", self.lines[self.at].number)
        return value

    def _peek(self) -> _Line | None:
        return self.lines[self.at] if self.at < len(self.lines) else None

    def _block(self, indent: int) -> Any:
        line = self.lines[self.at]
        if _is_item(line.text):
            return self._list(indent)
        if _split_key(line.text, line.number) is not None:
            return self._mapping(indent)
        self.at += 1
        return self._inline(line.text, line.number)

    def _list(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while (line := self._peek()) and line.indent == indent and _is_item(line.text):
            rest = line.text[1:].lstrip(" ")
            if rest:
                inner = indent + len(line.text) - len(rest)
                self.lines[self.at] = _Line(line.number, inner, rest)
                items.append(self._block(inner))
            else:
                self.at += 1
                items.append(self._nested(indent, same_level_list=False))
        return items

    def _mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while (line := self._peek()) and line.indent == indent:
            pair = None if _is_item(line.text) else _split_key(line.text, line.number)
            if pair is None:
                raise _fail("expected 'name: value'", line.number)
            key, rest = pair
            if key in result:
                raise _fail("the same name appears twice", line.number)
            self.at += 1
            result[key] = (
                self._inline(rest, line.number, indent) if rest else self._nested(indent, same_level_list=True)
            )
        return result

    def _nested(self, indent: int, *, same_level_list: bool) -> Any:
        line = self._peek()
        if line and (line.indent > indent or (same_level_list and line.indent == indent and _is_item(line.text))):
            return self._block(line.indent)
        return None

    def _inline(self, text: str, number: int, indent: int = -1) -> Any:
        """A value that starts on the line of its key. Only flow collections and block text go on over further lines."""
        if text[0] in "|>" and number in self.blocks:
            return self.blocks[number]
        if text[0] in "[{":
            flow = _Flow(text, number, self._next_text)
            value = flow.value()
            flow.end()
            return value
        following = self._peek()
        if following and 0 <= indent < following.indent:
            raise _fail("a value continued on the next line is not supported", following.number)
        if text[0] in "\"'":
            match = _QUOTED_RE.fullmatch(text)
            if match is None:
                raise _fail("unexpected text after the closing quote", number)
            return _unquote(text, number)
        if ": " in text or text.endswith(":"):
            raise _fail("unexpected ':'", number)
        return _scalar(text, number)

    def _next_text(self) -> str | None:
        line = self._peek()
        self.at += 1
        return line.text if line else None


class _Flow:
    """Reads ``[a, b]`` and ``{a: b}``, pulling further lines as long as a bracket is open."""

    def __init__(self, text: str, number: int, pull: Any) -> None:
        self.text = text
        self.number = number
        self.pull = pull
        self.at = 0

    def _char(self) -> str:
        while True:
            while self.at < len(self.text) and self.text[self.at].isspace():
                self.at += 1
            if self.at < len(self.text):
                return self.text[self.at]
            more = self.pull()
            if more is None:
                raise _fail("a bracket is never closed", self.number)
            self.text += " " + more

    def end(self) -> None:
        if self.text[self.at :].strip():
            raise _fail("unexpected text after the closing bracket", self.number)

    def value(self) -> Any:
        char = self._char()
        if char == "[":
            return self._list()
        if char == "{":
            return self._mapping()
        if char in "\"'":
            return self._quoted()
        return _scalar(self._plain(), self.number)

    def _quoted(self) -> str:
        match = _QUOTED_RE.match(self.text, self.at)
        if match is None:
            raise _fail("text in quotes must end on the same line", self.number)
        self.at = match.end()
        return _unquote(match.group(), self.number)

    def _plain(self) -> str:
        start = self.at
        while self.at < len(self.text):
            char = self.text[self.at]
            following = self.text[self.at + 1 : self.at + 2]
            if char in ",[]{}" or (char == ":" and (not following or following in " ,[]{}")):
                break
            self.at += 1
        return self.text[start : self.at].strip()

    def _separator(self, closing: str) -> bool:
        """Consumes a comma or the closing bracket; True when the collection ended."""
        char = self._char()
        if char not in (",", closing):
            raise _fail("expected ',' or '%s'" % closing, self.number)
        self.at += 1
        return char == closing

    def _list(self) -> list[Any]:
        self.at += 1
        items: list[Any] = []
        while self._char() != "]":
            items.append(self.value())
            if self._separator("]"):
                return items
        self.at += 1
        return items

    def _mapping(self) -> dict[str, Any]:
        self.at += 1
        result: dict[str, Any] = {}
        while (char := self._char()) != "}":
            key = self._quoted() if char in "\"'" else _key(self._plain(), self.number)
            if key in result:
                raise _fail("the same name appears twice", self.number)
            value = None
            if self._char() == ":":
                self.at += 1
                if self._char() not in ",}":
                    value = self.value()
            result[key] = value
            if self._separator("}"):
                return result
        self.at += 1
        return result


def _block_header(body: str, number: int) -> tuple[int, str] | None:
    """For a line that ends with | or >: the column of the name or "-" the text belongs to, and the header."""
    column, rest = -1, body
    while _is_item(rest):
        column = len(body) - len(rest)
        rest = rest[1:].lstrip(" ")
    if rest and rest[0] not in "|>":
        try:
            pair = _split_key(rest, number)
        except YamlError:  # reported when the line is read, if it is no part of something else
            return None
        if pair is None:
            return None
        column, rest = len(body) - len(rest), pair[1]
    return (column, rest) if column >= 0 and _BLOCK_RE.fullmatch(rest) else None


def _read_block(source: list[str], start: int, header: str, parent: int) -> tuple[Block, int]:
    """The text that begins at ``source[start]``, and the index of the first line after it."""
    digit = next((int(char) for char in header if char.isdigit()), 0)
    indent = parent + digit if digit else 0  # 0: the first line with text decides
    end = start
    while end < len(source):
        depth = len(source[end]) - len(source[end].lstrip(" "))
        if depth < len(source[end]):
            if not indent and depth > parent:
                indent = depth
                if any(len(line) > indent for line in source[start:end]):
                    raise _fail("an empty line before the text is indented deeper than the text", start + 1)
            if not indent or depth < indent:
                break
        end += 1
    lines = [line[indent:] if indent else "" for line in source[start:end]]
    chomp = header.strip("|>123456789")
    if end == len(source) and lines:
        if lines[-1]:
            chomp = "-"  # the file ends without a line break, and so does the text
        else:
            lines.pop()  # only what follows the last line break of the file
    block = Block(_block_text(lines, header[0] == ">", chomp))
    block.header = header[0] + ("2" if digit else "") + chomp
    block.lines = lines
    return block, end


def _block_text(lines: list[str], folded: bool, chomp: str) -> str:
    """What the lines mean: > joins lines with a space, except around empty and further indented ones."""
    text, empty, previous = "", 0, ""
    for line in lines:
        if not line:
            empty += 1
            continue
        if not previous:
            text = "\n" * empty
        elif folded and previous[0] not in " \t" and line[0] not in " \t":
            text += "\n" * empty or " "
        else:
            text += "\n" * (empty + 1)
        text += line
        empty, previous = 0, line
    if previous and chomp != "-":
        text += "\n"
    return text + "\n" * empty if chomp == "+" else text


def _is_item(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _split_key(text: str, number: int) -> tuple[str, str] | None:
    """``name: value`` as (name, value), or ``None`` when the line is something else."""
    if text[0] in "\"'":
        match = _QUOTED_RE.match(text)
        rest = text[match.end() :].lstrip(" ") if match else ""
        if match is None or not (rest == ":" or rest.startswith(": ")):
            return None
        return _unquote(match.group(), number), rest[1:].strip()
    if text[0] in "[{":
        return None
    match = re.search(r":(?= |$)", text)
    return (_key(text[: match.start()].rstrip(), number), text[match.end() :].strip()) if match else None


def _key(text: str, number: int) -> str:
    if not text or text[0] in _RESERVED + "?" or text == "<<":
        raise _fail("unsupported name", number)
    return Plain(text)


def _scalar(text: str, number: int) -> Any:
    if not text or text[0] in _RESERVED + ",]}" or text in ("-", "?") or text.startswith(("- ", "? ")):
        raise _fail("unsupported value", number)
    if text in _WORDS:
        return _WORDS[text]
    return int(text) if _INT_RE.fullmatch(text) else Plain(text)


def _unquote(text: str, number: int) -> str:
    if text[0] == "'":
        return text[1:-1].replace("''", "'")

    def meaning(found: re.Match[str]) -> str:
        code = found[1] or found[2] or found[3]
        return chr(int(code, 16)) if code else _ESCAPES[found[4]]

    try:
        value = _ESCAPE_RE.sub(meaning, text[1:-1])
    except KeyError, ValueError:
        raise _fail("unsupported escape in quotes", number) from None
    # JSON writes a character such as an emoji as a pair.
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _emit(value: Any) -> list[str]:
    """The lines of a mapping or list, without indentation of their own."""
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = _text(key)
            if isinstance(item, Block):
                lines += ["%s: %s" % (name, item.header), *_indented(item.lines)]
            elif isinstance(item, dict | list) and item:
                lines.append("%s:" % name)
                lines += _indented(_emit(item))
            else:
                lines.append("%s: %s" % (name, _text(item)))
        return lines
    for item in value:
        if isinstance(item, Block):
            nested = [item.header, *item.lines]
        else:
            nested = _emit(item) if isinstance(item, dict | list) and item else [_text(item)]
        lines.append("- " + nested[0])
        lines += _indented(nested[1:])
    return lines


def _indented(lines: list[str]) -> list[str]:
    return ["  " + line if line else "" for line in lines]


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dict | list):
        return "{}" if isinstance(value, dict) else "[]"
    if isinstance(value, Plain) or (_SAFE_RE.fullmatch(value) and value.lower() not in _AMBIGUOUS):
        return value
    return _UNSAFE_RE.sub(lambda found: "\\u%04x" % ord(found[0]), json.dumps(value, ensure_ascii=False))
