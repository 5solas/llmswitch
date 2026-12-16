"""Apply Hermes settings through ``hermes config set`` and remove dropped ones with ``hermes config unset``."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from llmswitch.contracts import HermesSetting, ProcResult, RunCommand


@dataclass
class SetResult:
    """Outcome of a single ``hermes config set`` or ``hermes config unset`` call."""

    key: str
    ok: bool
    message: str = ""
    answered: bool = True  # False when hermes could not be started or timed out


def format_value(value: Any) -> str:
    """Format a Hermes setting value for ``hermes config set``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return "null"
    return str(value)


def is_available(
    run: RunCommand,
    hermes_cmd: str = "hermes",
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when the ``hermes`` CLI can be started (``ProcResult.error`` empty)."""
    result = run([hermes_cmd, "--version"], timeout=15, env=env)
    return not result.error and not result.timed_out


def _outcome(key: str, result: ProcResult) -> SetResult:
    if result.ok:
        return SetResult(key=key, ok=True, message=result.stdout.strip())
    if result.error:
        return SetResult(key=key, ok=False, message=result.error, answered=False)
    if result.timed_out:
        return SetResult(key=key, ok=False, message="timed out", answered=False)
    reason = result.stderr.strip() or result.stdout.strip() or ("exit code %s" % result.returncode)
    return SetResult(key=key, ok=False, message=reason)


def apply_settings(
    settings: Sequence[HermesSetting],
    run: RunCommand,
    *,
    hermes_cmd: str = "hermes",
    env: dict[str, str] | None = None,
) -> list[SetResult]:
    """Run ``hermes config set <key> <value>`` for each setting without stopping on refusal."""
    outcomes: list[SetResult] = []
    for setting in settings:
        argv = [hermes_cmd, "config", "set", setting.key, format_value(setting.value)]
        outcomes.append(_outcome(setting.key, run(argv, timeout=30, env=env)))
    return outcomes


def unset_keys(
    keys: Sequence[str],
    run: RunCommand,
    *,
    hermes_cmd: str = "hermes",
    env: dict[str, str] | None = None,
) -> list[SetResult]:
    """Run ``hermes config unset <key>`` for each key without stopping on refusal."""
    outcomes: list[SetResult] = []
    for key in keys:
        outcomes.append(_outcome(key, run([hermes_cmd, "config", "unset", key], timeout=30, env=env)))
    return outcomes


def run_config_check(
    run: RunCommand,
    *,
    hermes_cmd: str = "hermes",
    env: dict[str, str] | None = None,
) -> ProcResult:
    """Run ``hermes config check`` and return its process result."""
    return run([hermes_cmd, "config", "check"], timeout=30, env=env)
