"""Environment variables saved in Windows, for a process that was started before they were set."""

from __future__ import annotations

import sys
from collections.abc import Callable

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
