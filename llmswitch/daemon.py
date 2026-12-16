"""Runs the relay in the background: start, stop, status, and start at Windows sign-in."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from llmswitch.config import HOME_ENV, HOST, PORT, data_dir, default_config_path, home_dir
from llmswitch.errors import LlmSwitchError

AUTOSTART_NAME = "llmswitch.cmd"
AUTOSTART_MARK = "rem Made by llmswitch"  # only a file with this line is replaced or removed
CONNECT_TIMEOUT_S = 0.5  # on loopback the system answers at once; Windows needs 2 s to report a closed port
ANSWER_TIMEOUT_S = 3.0
SIGN_IN_TIMEOUT_S = 120.0  # everything is slow right after signing in
LOG_TAIL_LINES = 8
LOG_MAX_BYTES = 5 * 1024 * 1024  # a longer relay.log is moved to relay.log.1 when the relay starts


@dataclass(frozen=True)
class RelayStatus:
    """What is known about the relay. ``message`` is the Korean line shown to the user."""

    running: bool
    message: str
    pid: int | None = None
    version: str = ""
    config_path: str = ""
    port_taken: bool = False  # something else listens on the port, or the relay does not answer


class _PortTaken(Exception):
    """Something listens on the port, but it is not the relay."""


def pid_path() -> Path:
    return data_dir() / "llmswitch.pid"


def log_path() -> Path:
    return data_dir() / "logs" / "relay.log"


def server_command(config_path: Path) -> list[str]:
    return [_windowless_python(), "-m", "llmswitch.server", "--config", str(Path(config_path).absolute())]


def start(
    config_path: Path, *, port: int = PORT, command: Sequence[str] | None = None, timeout: float = 30
) -> RelayStatus:
    """Run the relay hidden and wait until it answers. A relay that already runs is left as it is."""
    try:
        health = read_health(port)
    except _PortTaken:
        raise LlmSwitchError(_taken_message(port)) from None
    if health is not None:
        return _running(health, "중계기가 이미 실행 중입니다.")

    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    _rotate(log)
    log_start = log.stat().st_size if log.exists() else 0
    try:
        process = _launch(list(command or server_command(config_path)), log)
    except OSError as exc:
        raise LlmSwitchError("중계기를 시작하지 못했습니다: %s" % exc) from exc
    try:
        health = _wait_until_up(process, port, timeout, log, log_start)
        # Taken from the answer: a virtual environment's python.exe runs the relay in a child process.
        pid_path().write_text("%d\n" % health["pid"], encoding="utf-8")
    except BaseException:
        process.kill()
        process.wait()
        raise
    process.returncode = 0  # it is meant to keep running; without this Popen warns when dropped
    return _running(health, "중계기를 시작했습니다.")


def stop(*, port: int = PORT, timeout: float = 10) -> RelayStatus:
    """End the relay, but only the one that start() recorded and that answers right now."""
    try:
        health = read_health(port)
    except _PortTaken:
        raise LlmSwitchError("아무것도 멈추지 않았습니다. %s" % _taken_message(port)) from None
    if health is None:
        pid_path().unlink(missing_ok=True)
        return RelayStatus(False, "중계기가 실행 중이 아닙니다.")
    pid = health["pid"]
    if _recorded_pid() != pid:
        raise LlmSwitchError(
            "이 중계기(프로세스 번호 %d)는 llm start로 켠 것이 아니라서 멈추지 않았습니다. "
            "직접 실행한 창에서 Ctrl+C를 누르거나 작업 관리자에서 이 번호의 프로세스를 끝내세요." % pid
        )
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        raise LlmSwitchError("중계기(프로세스 번호 %d)를 멈추지 못했습니다: %s" % (pid, exc)) from exc
    end = time.monotonic() + timeout
    while _answers(port, pid):
        if time.monotonic() > end:
            raise LlmSwitchError("중계기(프로세스 번호 %d)가 %d초 안에 멈추지 않았습니다." % (pid, timeout))
        time.sleep(0.1)
    pid_path().unlink(missing_ok=True)
    return RelayStatus(False, "중계기를 멈췄습니다.")


def status(*, port: int = PORT) -> RelayStatus:
    try:
        health = read_health(port)
    except _PortTaken:
        return RelayStatus(False, _taken_message(port), port_taken=True)
    if health is None:
        return RelayStatus(False, "중계기가 꺼져 있습니다. 켜려면 llm start를 실행하세요.")
    return _running(health, "중계기가 실행 중입니다.")


def set_autostart(
    on: bool,
    *,
    config_path: Path | None = None,
    startup_dir: Path | None = None,
    command: Sequence[str] | None = None,
) -> Path:
    """Write or remove the one file in the Startup folder that starts the relay at sign-in. Returns its path."""
    path = (startup_dir or startup_folder()) / AUTOSTART_NAME
    if path.exists() and AUTOSTART_MARK.encode() not in path.read_bytes():
        raise LlmSwitchError("%s 파일은 llmswitch가 만든 것이 아니라서 그대로 두었습니다. 직접 확인하세요." % path)
    if not on:
        path.unlink(missing_ok=True)
        return path
    if command is None:
        config = Path(config_path or default_config_path()).absolute()
        command = [_windowless_python(), "-m", "llmswitch.daemon", str(config)]
    # cmd.exe reads the file line by line, so the UTF-8 switch covers the paths after it.
    quoted = " ".join('"%s"' % part.replace("%", "%%") for part in command)
    lines = ["@echo off", AUTOSTART_MARK, "chcp 65001 >nul", 'start "" %s' % quoted, ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("\r\n".join(lines).encode("utf-8"))
    return path


def startup_folder() -> Path:
    if os.name != "nt":
        raise LlmSwitchError("자동 시작은 Windows에서만 쓸 수 있습니다.")
    roaming = "" if os.environ.get(HOME_ENV) else os.environ.get("APPDATA", "")
    base = Path(roaming) if roaming else home_dir() / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def read_health(port: int = PORT) -> dict[str, Any] | None:
    """The relay's /health answer, or None when nothing listens. Raises when another program does."""
    # http.client knows nothing of HTTP_PROXY, which must not apply to loopback.
    connection = http.client.HTTPConnection(HOST, port, timeout=CONNECT_TIMEOUT_S)
    try:
        try:
            connection.connect()
        except OSError:
            return None
        connection.sock.settimeout(ANSWER_TIMEOUT_S)
        try:
            connection.request("GET", "/health")
            answer = json.loads(connection.getresponse().read(65536))
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise _PortTaken from exc
    finally:
        connection.close()
    if not isinstance(answer, dict) or answer.get("app") != "llmswitch" or type(answer.get("pid")) is not int:
        raise _PortTaken
    return answer


def _answers(port: int, pid: int) -> bool:
    try:
        health = read_health(port)
    except _PortTaken:  # cut off in the middle of an answer
        return False
    return health is not None and health["pid"] == pid


def _running(health: dict[str, Any], text: str) -> RelayStatus:
    return RelayStatus(True, text, health["pid"], str(health.get("version", "")), str(health.get("config_path", "")))


def _recorded_pid() -> int | None:
    try:
        return int(pid_path().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


def _taken_message(port: int) -> str:
    # Without LISTENING the list also holds the tools connected to the port, and the user would end one of those.
    text = (
        "다른 프로그램이 포트 %d번을 쓰고 있거나 중계기가 응답하지 않습니다. 누가 쓰는지 보려면 다음 명령을 실행하세요.\n"
        "  netstat -ano | findstr LISTENING | findstr :%d\n"
        "나온 줄 맨 끝의 번호가 이 포트를 잡고 있는 프로그램의 번호입니다. " % (port, port)
    )
    pid = _recorded_pid()
    if pid is None:
        return text + "작업 관리자에서 그 번호가 어떤 프로그램인지 확인한 뒤 종료하세요."
    return text + (
        "llm start로 켠 중계기의 번호는 %d입니다. 두 번호가 같으면 중계기가 응답하지 않는 것이니 작업 관리자에서 그 번호를 "
        "종료하고 llm start를 다시 실행하세요. 다르면 다른 프로그램이니 무엇인지 확인한 뒤 종료하세요." % pid
    )


def _windowless_python() -> str:
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate) if candidate.is_file() else sys.executable


def _rotate(log: Path) -> None:
    """Keep the log from growing for ever: one old file besides the current one."""
    try:
        if log.stat().st_size > LOG_MAX_BYTES:
            os.replace(log, log.with_name(log.name + ".1"))
    except OSError:  # missing, or still held by another program: a long log is better than a failed start
        pass


def _launch(command: list[str], log: Path) -> subprocess.Popen[bytes]:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}
    with log.open("ab") as output:

        def run(flags: int) -> subprocess.Popen[bytes]:
            return subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=data_dir(),  # it would otherwise lock the folder llm start was called in
                creationflags=flags,
                start_new_session=True,
            )

        if sys.platform != "win32":
            return run(0)
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            # Some terminals end every process of their job when they close.
            return run(flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except PermissionError:  # the job does not let processes leave
            return run(flags)


def _wait_until_up(
    process: subprocess.Popen[bytes], port: int, timeout: float, log: Path, log_start: int
) -> dict[str, Any]:
    end = time.monotonic() + timeout
    while True:
        with contextlib.suppress(_PortTaken):  # may still be settling; the limits below decide
            health = read_health(port)
            if health is not None:
                return health
        if process.poll() is not None:
            reason = "중계기가 시작하자마자 끝났습니다."
        elif time.monotonic() > end:
            reason = "중계기가 %g초 안에 응답하지 않아 시작을 취소했습니다." % timeout
        else:
            time.sleep(0.1)
            continue
        raise LlmSwitchError("%s 자세한 기록: %s%s" % (reason, log, _log_tail(log, log_start)))


def _log_tail(log: Path, log_start: int) -> str:
    """The last lines this start wrote, so the reason is visible without opening the file."""
    with log.open("rb") as file:
        file.seek(log_start)
        lines = file.read().decode("utf-8", "replace").splitlines()
    return "".join("\n  " + line for line in lines[-LOG_TAIL_LINES:])


def main(argv: Sequence[str]) -> int:
    """Started by the Startup folder file. There is no screen, so a failure goes to the log."""
    try:
        start(Path(argv[0]), timeout=SIGN_IN_TIMEOUT_S)
    except Exception as exc:  # no screen: whatever went wrong must reach the log
        reason = str(exc) if isinstance(exc, LlmSwitchError) else "%s: %s" % (type(exc).__name__, exc)
        with contextlib.suppress(OSError):
            log = log_path()
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as file:
                file.write("%s 자동 시작 실패: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), reason))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
