"""How the `llm` command sees and changes the switches: through the running relay, else in the state file."""

from __future__ import annotations

import http.client
import json
from collections.abc import Callable
from typing import Any

from llmswitch import daemon
from llmswitch.advice import short_roles
from llmswitch.config import HOST, PORT, Config, data_dir
from llmswitch.errors import LlmSwitchError
from llmswitch.state import State

ANSWER_S = 15.0


def ask(method: str, path: str, values: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The relay's JSON answer, or None when the relay is off. Raises its Korean words when it refuses."""
    connection = http.client.HTTPConnection(HOST, PORT, timeout=daemon.CONNECT_TIMEOUT_S)
    try:
        try:
            connection.connect()
        except OSError:
            return None
        connection.sock.settimeout(ANSWER_S)
        body = None if values is None else json.dumps(values)
        connection.request(method, path, body, {"X-LLMSwitch": "1"})
        response = connection.getresponse()
        answer = json.loads(response.read())
    except OSError, http.client.HTTPException, ValueError:
        raise LlmSwitchError(_no_answer()) from None
    finally:
        connection.close()
    if response.status == 200 and isinstance(answer, dict):
        return answer
    error = answer.get("error") if isinstance(answer, dict) else None
    raise LlmSwitchError(error if isinstance(error, str) else _no_answer())


class Controls:
    """``status`` is the answer of /api/status. While the relay is off it holds only the switches."""

    def __init__(self, config: Callable[[], Config]) -> None:
        """``config`` is only called when the relay is off."""
        status = ask("GET", "/api/status")
        self.running = status is not None
        if status is None:
            self._state = State.load(data_dir() / "state.json", config())
            status = _saved_status(self._state)
        elif not isinstance(status.get("roles"), dict):
            raise LlmSwitchError(_no_answer())
        self.status = status

    def use_preset(self, name: str) -> None:
        self._change("preset", {"name": name}, lambda state: state.use_preset(name))

    def set_role(self, role: str, model: str) -> None:
        self._change("roles", {"role": role, "model": model}, lambda state: state.set_role(role, model))

    def set_limit(self, model: str, n: int) -> None:
        self._change("limit", {"model": model, "parallel": n}, lambda state: state.set_parallel(model, n))

    def set_translation(self, model: str, on: bool) -> None:
        self._change("translation", {"model": model, "on": on}, lambda state: state.set_translate(model, on))

    def _change(self, name: str, values: dict[str, Any], change: Callable[[State], None]) -> None:
        if not self.running:
            change(self._state)
            self.status = _saved_status(self._state)
            return
        status = ask("POST", "/api/" + name, values)
        if status is None:
            raise LlmSwitchError("중계기가 방금 꺼져서 바꾸지 못했습니다. 명령을 다시 실행하세요.")
        self.status = status


def _saved_status(state: State) -> dict[str, Any]:
    return {
        "roles": state.roles,
        "short_roles": short_roles(state.cfg, state.roles),
        "preset": state.preset,
        "preset_modified": state.modified(state.cfg),
        "presets": state.cfg.presets,
        "models": [{"name": name} for name in state.cfg.models],
    }


def _no_answer() -> str:
    """Why whatever listens on the port gave no usable answer."""
    status = daemon.status(port=PORT)
    if not status.running:
        return status.message
    return "중계기가 이 명령에 답하지 못했습니다. 다음 명령을 차례로 실행해 다시 켜세요.\n  llm stop\n  llm start"
