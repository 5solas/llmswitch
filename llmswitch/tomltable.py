"""Reading a TOML file that people edit: every mistake becomes one Korean line and reading goes on.

A problem names the place ("models.gemma.context") and what to write there. It never repeats the value found,
because that value may be a secret pasted into the wrong line.
"""

from __future__ import annotations

import difflib
import math
import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from llmswitch.errors import ConfigError

# Names of company servers are looser than the DNS rules: "llm_gateway", "회사.한국", and one dot may end the name.
_HOST_RE = re.compile(r"[A-Za-z0-9_\-\u0080-\U0010ffff]+(\.[A-Za-z0-9_\-\u0080-\U0010ffff]+)*\.?")
_SINGULAR_PROVIDER_RE = re.compile(r"[ \t]*\[[ \t]*provider[ \t]*[.\]]")
SINGULAR_PROVIDER = "[provider.이름]이 아니라 [providers.이름]으로 적어야 합니다. providers 끝의 s를 붙이세요."
_REPEATED = ("Cannot overwrite", "Cannot declare", "Cannot mutate", "Duplicate")  # how tomllib words it


def read_toml(path: Path) -> dict[str, Any]:
    """The parsed file. Raises ``ConfigError`` when it is missing, unreadable or not TOML."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        raise ConfigError(
            "설정 파일이 없습니다: %s. config.example.toml을 복사해 이 이름으로 저장하세요." % path
        ) from None
    except OSError as exc:
        raise ConfigError("설정 파일을 읽을 수 없습니다: %s (%s)" % (path, exc.strerror)) from None
    except UnicodeDecodeError:
        raise ConfigError(
            "%s: 글자 저장 방식이 UTF-8이 아닙니다. 메모장의 [다른 이름으로 저장]에서 인코딩을 UTF-8로 고르세요."
            % path.name
        ) from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        if not exc.msg.startswith(_REPEATED):
            advice = "적는 법이 틀렸습니다. 따옴표, 대괄호, = 기호가 빠지지 않았는지 이 줄과 바로 윗줄을 확인하세요."
        elif _SINGULAR_PROVIDER_RE.match(text.split("\n")[exc.lineno - 1]):  # it collides with provider = "..."
            advice = SINGULAR_PROVIDER
        else:
            advice = "같은 항목이나 [묶음]이 두 번 적혀 있습니다. 하나만 남기세요."
        raise ConfigError("%s %d번째 줄: %s" % (path.name, exc.lineno, advice)) from None
    except ValueError, RecursionError:  # a number with thousands of digits, or brackets nested without end
        raise unreadable_value(path) from None


def unreadable_value(path: Path) -> ConfigError:
    return ConfigError(
        "%s: 읽을 수 없는 값이 있습니다. 숫자가 너무 길거나 대괄호가 너무 깊게 겹쳐 있지 않은지 확인하세요." % path.name
    )


def _is_usable(number: float) -> bool:
    try:
        return math.isfinite(number)
    except OverflowError:  # an integer with hundreds of digits
        return False


def _is_address(url: str) -> bool:
    if any(char.isspace() for char in url) or "?" in url or "#" in url:
        return False
    if "\\" in url or "//" in url.partition("://")[2]:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError when it is not a number or out of range
        host = httpx.URL(url).host  # raises for what cannot be called, such as "999.1.1.1" or a symbol in a name
    except ValueError, httpx.InvalidURL:
        return False
    if parts.scheme not in ("http", "https") or "@" in parts.netloc:
        return False
    if parts.netloc.endswith(":") or port == 0:  # "host:" with the number forgotten
        return False
    if ":" in host:  # an IPv6 address, checked by httpx
        return True
    return _HOST_RE.fullmatch(host) is not None


class Table:
    """One ``[table]``. Each getter returns a usable value and adds a problem when the written one is wrong.

    A key without a ``default`` is required.
    """

    def __init__(self, data: Mapping[str, Any], path: str, keys: Sequence[str], problems: list[str]) -> None:
        self.data = data
        self.path = path
        self._problems = problems
        for key in data:
            if key not in keys:
                self.problem(key, _unknown_key_advice(key, keys))

    def problem(self, key: str, advice: str) -> None:
        self._problems.append("%s: %s" % (self._full(key), advice))

    def _full(self, key: str) -> str:
        return "%s.%s" % (self.path, key) if self.path else key

    def table(self, key: str, keys: Sequence[str]) -> Table:
        """The table under ``key``; an absent one reads as empty."""
        value = self.data.get(key, {})
        if not isinstance(value, dict):
            self.problem(key, "[%s] 줄 아래에 항목을 적으세요." % self._full(key))
            value = {}
        return Table(value, self._full(key), keys, self._problems)

    def named_tables(self, key: str, keys: Sequence[str]) -> dict[str, Table]:
        """The tables ``[key.<name>]`` by name; at least one must exist.

        A name with an unquoted dot is reported once and then used as it was meant, so that nothing else in the file
        looks wrong because of it.
        """
        value = self.data.get(key)
        if not isinstance(value, dict) or not value:
            self.problem(key, "[%s.이름] 묶음이 하나 이상 있어야 합니다. config.example.toml을 참고하세요." % key)
            return {}
        blocks: dict[str, Any] = {}
        for written, block in value.items():
            for name, part in _split_block(written, block, keys):
                if name != written:
                    self.problem(
                        "%s.%s" % (key, name),
                        '점(.)이 든 이름은 따옴표로 감싸야 합니다. 이 이름이 나오는 대괄호 줄마다 [%s."%s"]처럼 고치세요.'
                        % (key, name),
                    )
                known = blocks.get(name)
                blocks[name] = {**known, **part} if isinstance(known, dict) and isinstance(part, dict) else part
        parent = Table(blocks, key, list(blocks), self._problems)
        return {name: parent.table(name, keys) for name in blocks}

    def text(self, key: str, advice: str) -> str:
        """A required text."""
        value = self.data.get(key)
        if not isinstance(value, str) or not value.strip():
            self.problem(key, advice)
            return ""
        return value.strip()

    def choice(self, key: str, options: Iterable[str], default: str | None = None) -> str:
        options = list(options)
        value = self.data.get(key, default)
        if not isinstance(value, str) or value not in options:
            self.problem(key, "다음 중 하나를 따옴표 안에 적으세요: %s" % _listed(options))
            return default or ""
        return value

    def choices(self, key: str, options: Iterable[str]) -> list[str]:
        """A list of options; an absent one is empty."""
        options = list(options)
        value = self.data.get(key, [])
        if not isinstance(value, list) or any(item not in options for item in value):
            self.problem(key, '["이름", "이름"] 모양으로 적으세요. 쓸 수 있는 이름: %s' % _listed(options))
            return []
        return value

    def integer(self, key: str, default: int, low: int, high: int) -> int:
        value = self.data.get(key, default)
        if type(value) is not int or not low <= value <= high:
            self.problem(key, "%d부터 %d 사이의 정수를 따옴표 없이 적으세요. 예: %d" % (low, high, default))
            return default
        return value

    def seconds(self, key: str, default: float) -> float:
        value = self.data.get(key, default)
        if type(value) not in (int, float) or not _is_usable(value) or value <= 0:
            self.problem(key, "0보다 큰 초 단위 숫자를 따옴표 없이 적으세요. 예: %g" % default)
            return default
        return value

    def flag(self, key: str, default: bool) -> bool:
        value = self.data.get(key, default)
        if not isinstance(value, bool):
            self.problem(key, "true 또는 false를 따옴표 없이 적으세요.")
            return default
        return value

    def address(self, key: str, *, required: bool) -> str:
        """An http(s) address without trailing slashes, or "" when it is absent or wrong."""
        value = self.data.get(key, "")
        if not required and value == "":
            return ""
        url = value.strip().rstrip("/") if isinstance(value, str) else ""
        if not _is_address(url):
            self.problem(
                key, '"http://서버주소:8000/v1" 모양으로 적으세요. 아이디, 비밀번호, ? 뒤의 값은 넣지 않습니다.'
            )
            return ""
        return url


def _split_block(name: str, block: Any, keys: Sequence[str]) -> Iterator[tuple[str, Any]]:
    """The blocks written as ``[<name>]`` or ``[<name>.<more>]``, by full name.

    TOML reads ``[models.qwen3.5]`` as a table "5" inside "qwen3".
    """
    inner = {}
    if isinstance(block, dict):
        inner = {key: value for key, value in block.items() if key not in keys and _is_block(value, keys)}
        block = {key: value for key, value in block.items() if key not in inner}
    if block or not inner:
        yield name, block
    for key, value in inner.items():
        yield from _split_block("%s.%s" % (name, key), value, keys)


def _is_block(value: Any, keys: Sequence[str]) -> bool:
    """Whether ``value`` is a block of its own, not a misspelled setting such as ``samplng = { top_p = 0.9 }``."""
    if not isinstance(value, dict):
        return False
    return not value or any(key in keys or _is_block(item, keys) for key, item in value.items())


def _listed(names: Sequence[str]) -> str:
    return ", ".join(names) or "(아직 없음)"


def _unknown_key_advice(key: str, keys: Sequence[str]) -> str:
    close = difflib.get_close_matches(key.casefold(), keys, n=1)
    if close:
        return '모르는 이름입니다. 혹시 "%s" 아닌가요? 이름을 고치거나 지우세요.' % close[0]
    return "모르는 이름입니다. 지우거나 다음 중 하나로 고치세요: %s" % _listed(keys)
