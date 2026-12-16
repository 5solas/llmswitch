"""Environment variables saved in Windows, for a process that was started before they were set."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping

# Where a variable can be set, as shown to the user.
HERE, USER, MACHINE = "이 터미널(명령 창)", "Windows에 저장된 사용자 환경 변수", "Windows에 저장된 시스템 환경 변수"

# Hive and key of the user's variables, then of the machine's.
_PLACES = (
    ("HKEY_CURRENT_USER", "Environment"),
    ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
)


def _read_registry(hive: str, path: str, name: str) -> str:
    """One registry value as text, or "" when it is missing, unreadable or not text."""
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(getattr(winreg, hive), path) as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return ""
    if not isinstance(value, str):
        return ""
    return winreg.ExpandEnvironmentStrings(value) if kind == winreg.REG_EXPAND_SZ else value


def saved_env(name: str, read: Callable[[str, str, str], str] = _read_registry) -> tuple[str, str]:
    """The user's saved value of ``name`` and the machine's, "" where there is none. May be secrets, as below."""
    user, machine = (read(hive, path, name) for hive, path in _PLACES)
    return user, machine


def stored_env(name: str, read: Callable[[str, str, str], str] = _read_registry) -> str:
    """The saved value of ``name``: the user's, then the machine's, else "". May be a secret, so never log it."""
    for hive, path in _PLACES:
        value = read(hive, path, name)
        if value.strip():
            return value
    return ""


class Variables:
    """Environment variables of this terminal and those saved in Windows. The values may be secret.

    A given ``env`` is the only place unless ``stored`` or ``saved`` is given too, as in ``ModelSpec.api_key``.
    ``saved`` gives the user's and the machine's value, like ``saved_env``.
    """

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        stored: Callable[[str], str] | None = None,
        saved: Callable[[str], tuple[str, str]] | None = None,
    ) -> None:
        if env is None:
            env = os.environ
            saved = saved or (saved_env if stored is None else None)
            stored = stored or stored_env
        self._env = env
        self._stored = stored or (lambda name: "")
        self._saved = saved or (lambda name: (self._stored(name), ""))

    def here(self, name: str) -> str:
        """The value in this terminal; proxy variables are often written in lower case."""
        return (self._env.get(name) or self._env.get(name.lower()) or "").strip()

    def places(self, name: str) -> list[tuple[str, str]]:
        """Where ``name`` is saved in Windows, and its values. Programs get the first one: the user's comes first."""
        user, machine = self._saved(name)
        return [(place, value.strip()) for place, value in ((USER, user), (MACHINE, machine)) if value.strip()]

    def saved(self, name: str) -> str:
        """The value that programs started from a new terminal get."""
        return next((value for _, value in self.places(name)), "")
