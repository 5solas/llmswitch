"""Finds the values in a YAML settings file. A small subset: enough to look for addresses, not to edit.

The runtime has no YAML package. Hermes writes its file in block style, which this covers; a value written on
one line as ``{...}`` or ``[...]`` is returned as that text.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

_KEY_RE = re.compile(r"""("[^"]*"|'[^']*'|[^\s"'#\[{&*!|>%@`][^#]*?)\s*:(?:\s+(.*))?$""")
_ITEM_RE = re.compile(r"-(\s+|$)")
_BLOCK_RE = re.compile(r"[|>][-+0-9]*(\s+#.*)?$")


@dataclass
class _Level:
    indent: int
    name: str
    number: int = -1  # position of a list item; -1 for a key


def scalars(text: str) -> Iterator[tuple[tuple[str, ...], str]]:
    """``(path, value)`` of every key with a value; list items appear in the path as 0, 1, 2..."""
    levels: list[_Level] = []
    block: int | None = None  # indent of the key whose text block is being skipped
    for line in text.splitlines():
        rest = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if not rest or (block is not None and indent > block):
            continue
        block = None
        if rest.startswith(("#", "---", "...")):
            continue
        while item := _ITEM_RE.match(rest):
            # A list may stand at the same indent as the key it belongs to.
            number = 0
            while levels and (levels[-1].indent > indent or (levels[-1].indent == indent and levels[-1].number >= 0)):
                last = levels.pop()
                number = last.number + 1 if last.indent == indent else 0
            levels.append(_Level(indent, str(number), number))
            indent += item.end()
            rest = rest[item.end() :]
        match = _KEY_RE.match(rest)
        if not match:
            continue
        while levels and levels[-1].indent >= indent:
            levels.pop()
        levels.append(_Level(indent, _plain(match[1])))
        value = match[2] or ""
        if _BLOCK_RE.match(value):
            block = indent
        elif value := _plain(value):
            yield tuple(level.name for level in levels), value


def _plain(value: str) -> str:
    """The text of a quoted or plain value, without a comment behind it."""
    if value[:1] in ("'", '"'):
        return value[1:].split(value[0])[0]
    return "" if value.startswith("#") else re.split(r"\s#", value)[0].strip()
