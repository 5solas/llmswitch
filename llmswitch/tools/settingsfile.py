"""Reads a tool's settings file without ever guessing, and turns the new content into a ``Change``."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from llmswitch.errors import InstallError
from llmswitch.install import jsonc
from llmswitch.install.apply import KIND_FILE, Change
from llmswitch.install.jsonmerge import json_equal
from llmswitch.tools import UNREADABLE_MARK, miniyaml

_JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')


@dataclass(frozen=True)
class Source:
    """What a settings file holds now. A missing file is ``text=None`` with empty ``data``."""

    path: Path
    data: dict[str, Any]
    text: str | None = None
    comments: bool = False


def read_json(path: Path) -> Source:
    """A JSON or JSONC file. Raises a Korean ``InstallError`` naming a file that cannot be read or understood."""
    return _read(path, jsonc.loads, lambda text: re.search(r"//|/\*", _JSON_STRING_RE.sub("", text)) is not None)


def read_yaml(path: Path) -> Source:
    return _read(path, miniyaml.loads, miniyaml.has_comments)


def _read(path: Path, parse: Callable[[str], Any], has_comments: Callable[[str], bool]) -> Source:
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        return Source(path, {})
    except OSError:
        raise InstallError(
            "설정 파일을 읽을 수 없습니다: %s. 파일을 연 프로그램을 닫고 다시 실행하세요." % path
        ) from None
    except UnicodeDecodeError:
        raise _invalid(path, "글자 형식이 UTF-8이 아닙니다") from None
    try:
        data = parse(text)
        # NaN and broken characters are read by Python but not by the tools.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as error:
        line = getattr(error, "lineno", 0)
        raise _invalid(path, "%d번째 줄 근처를 이해할 수 없습니다" % line if line else "내용이 깨졌습니다") from None
    if data is None and parse is miniyaml.loads:
        data = {}
    if not isinstance(data, dict):
        raise _invalid(path, "맨 바깥이 '이름: 값' 모양이 아닙니다")
    return Source(path, data, text, has_comments(text))


def _invalid(path: Path, reason: str) -> InstallError:
    return InstallError(
        "설정 파일의 내용이 잘못되어 바꾸지 않았습니다: %s (%s). 파일을 고치거나 다른 이름으로 옮긴 뒤 다시 실행하세요."
        % (path, reason)
    )


def installed_data(
    path: Path, read: Callable[[Path], Source], label: str, found: list[tuple[str, bool]]
) -> dict[str, Any]:
    """What ``routes`` examines. A file that cannot be read becomes an item that does not reach the relay."""
    try:
        return read(path).data
    except InstallError:
        found.append(("%s %s" % (label, UNREADABLE_MARK), False))
        return {}


def section[T: (dict, list)](source: Source, key: str, kind: type[T]) -> T:
    """The value of a key that this program extends instead of replacing; empty when it is not there."""
    value = source.data.get(key)
    if value is None:
        return kind()
    if not isinstance(value, kind):
        raise _invalid(source.path, "%s 항목의 모양이 다릅니다" % key)
    return value


def file_change(
    tool: str, source: Source, data: dict[str, Any], dumps: Callable[[Any], str], notes: list[str]
) -> Change:
    """The whole new file. ``notes`` come after the warnings that apply to every file."""
    before: list[str] = []
    if source.text and "llmmanager-fingerprint" in source.text:
        before.append(
            "%s: 예전 프로그램 llmmanager가 만든 파일입니다. 이제 llmswitch 설정으로 바뀝니다." % source.path.name
        )
    if source.comments:
        before.append("%s: 파일 안의 설명(주석)은 사라집니다. 원본은 백업에 남습니다." % source.path.name)
    return Change(
        tool=tool,
        path=source.path,
        kind=KIND_FILE,
        keys=changed_keys(source.data, data),
        content=dumps(data).encode("utf-8"),
        notes=before + notes,
    )


def changed_keys(old: dict[str, Any], new: dict[str, Any], prefix: str = "") -> list[str]:
    """Dotted names that differ, without values. A key added or removed as a whole is named once."""
    names: list[str] = []
    for key in dict.fromkeys([*old, *new]):
        name = prefix + str(key)
        before, after = old.get(key), new.get(key)
        if key in old and key in new and isinstance(before, dict) and isinstance(after, dict):
            names += changed_keys(before, after, name + ".")
        elif key not in old or key not in new or not _same(before, after):
            names.append(name)
    return names


def _same(left: Any, right: Any) -> bool:
    return json_equal(_plain(left), _plain(right))


def _plain(value: Any) -> Any:
    """YAML words as ordinary strings, because ``json_equal`` compares types."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return str(value) if isinstance(value, str) else value
