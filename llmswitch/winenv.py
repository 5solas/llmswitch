"""Environment variables saved in Windows, for a process that was started before they were set."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping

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


def stored_env(name: str, read: Callable[[str, str, str], str] = _read_registry) -> str:
    """The saved value of ``name``: the user's, then the machine's, else "". May be a secret, so never log it."""
    for hive, path in _PLACES:
        value = read(hive, path, name)
        if value.strip():
            return value
    return ""


class Variables:
    """Environment variables of this terminal and those saved in Windows. The values may be secret.

    A given ``env`` is the only place unless ``stored`` is given too, as in ``ModelSpec.api_key``.
    """

    def __init__(self, env: Mapping[str, str] | None = None, stored: Callable[[str], str] | None = None) -> None:
        if env is None:
            env = os.environ
            stored = stored or stored_env
        self._env = env
        self._stored = stored or (lambda name: "")

    def here(self, name: str) -> str:
        """The value in this terminal; proxy variables are often written in lower case."""
        return (self._env.get(name) or self._env.get(name.lower()) or "").strip()

    def saved(self, name: str) -> str:
        return self._stored(name).strip()
