"""Tests for starting and stopping the hidden relay. A tiny health server stands in for the relay."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from llmswitch import daemon
from llmswitch.config import HOST, data_dir
from llmswitch.errors import LlmSwitchError

REPO = Path(__file__).resolve().parent.parent

# Run as ``python -S``: the site import and http.server cost far more than the answer is worth.
# argv: port, folder for launch markers, seconds to wait before listening, optional file that has to exist first
FAKE_RELAY = """
import os, socket, sys, time

port, marks, delay = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
open(os.path.join(marks, "launch-%d" % os.getpid()), "w").close()
print("가짜 중계기 준비", flush=True)
time.sleep(delay)
while len(sys.argv) > 4 and not os.path.exists(sys.argv[4]):
    time.sleep(0.02)
window = 0
if os.name == "nt" and "FAKE_RELAY_WINDOW" in os.environ:  # ctypes costs 50 ms
    import ctypes
    window = ctypes.windll.kernel32.GetConsoleWindow()

body = ('{"app": "llmswitch", "version": "9.9", "pid": %d, "config_path": "c.toml", "window": %d, "utf8": %d}'
        % (os.getpid(), window, sys.flags.utf8_mode)).encode()
server = socket.create_server(("127.0.0.1", port))
while True:
    try:
        connection, _ = server.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Length: %d\\r\\n\\r\\n" % len(body) + body)
    except OSError:  # the client gave up; http.server goes on too
        pass
"""

# The system python without the virtual environment's launcher: the helper programs need only the standard library.
PYTHON = getattr(sys, "_base_executable", sys.executable)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def answering(body: bytes) -> Generator[int]:
    """An HTTP server of another program that answers every GET with ``body``."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer((HOST, 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def wait_for(check: Callable[[], bool], timeout: float = 10) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


class FastClock:
    """The ``time`` module as daemon.py sees it, with short sleeps. ``monotonic`` can be replaced per test."""

    def __init__(self) -> None:
        self.monotonic = time.monotonic

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds / 5)

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


class DaemonCase(unittest.TestCase):
    def setUp(self) -> None:
        # A process that was just ended may hold its log file for a moment longer.
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.marks = self.tmp / "marks"
        self.marks.mkdir()
        self.script = self.tmp / "fake_relay.py"
        self.script.write_text(FAKE_RELAY, encoding="utf-8")
        self.config = self.tmp / "config.toml"
        patcher = mock.patch.dict(os.environ, {"LLMSWITCH_HOME": str(self.tmp / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)
        # A closed port is reported only after 2 s on Windows; the relay answers an open one at once.
        timeout = mock.patch.object(daemon, "CONNECT_TIMEOUT_S", 0.1)
        timeout.start()
        self.addCleanup(timeout.stop)
        # The polling loops of start() and stop() sleep 0.1 s between looks; the limits stay as they are.
        self.clock = FastClock()
        polling = mock.patch.object(daemon, "time", self.clock)
        polling.start()
        self.addCleanup(polling.stop)
        self.port = free_port()
        self.python = PYTHON
        self.addCleanup(self.end_relay)

    def end_relay(self) -> None:
        """End the fake relay whatever the pid file says, so that a failing test leaves nothing behind."""
        try:
            health = daemon.read_health(self.port)
        except Exception:  # another program of a finished test
            return
        # A test that runs at the same time may have got the port by now, and its relay tells the pid of that test.
        if health is not None and (self.marks / ("launch-%d" % health["pid"])).exists():
            with contextlib.suppress(OSError):
                os.kill(health["pid"], signal.SIGTERM)

    def command(self, delay: float = 0, *gate: Path) -> list[str]:
        return [self.python, "-S", str(self.script), str(self.port), str(self.marks), str(delay), *map(str, gate)]

    def start(self, delay: float = 0, timeout: float = 60, gate: Path | None = None) -> daemon.RelayStatus:
        command = self.command(delay, *([gate] if gate else []))
        return daemon.start(self.config, port=self.port, command=command, timeout=timeout)

    def launches(self) -> int:
        return len(list(self.marks.iterdir()))

    def pid_file(self) -> Path:
        return data_dir() / "llmswitch.pid"


class StartTest(DaemonCase):
    def test_start_waits_until_the_relay_answers(self) -> None:
        # The launcher of the virtual environment runs the relay in a child process: the recorded pid must be the answering one.
        self.python = sys.executable
        result = self.start(delay=0.2)
        self.assertTrue(result.running)
        health = daemon.read_health(self.port)
        assert health is not None
        self.assertEqual(result.pid, health["pid"])
        self.assertEqual(self.pid_file().read_text(encoding="utf-8").strip(), str(health["pid"]))
        self.assertEqual((result.version, result.config_path), ("9.9", "c.toml"))
        self.assertIn("시작했습니다", result.message)

    def test_output_goes_to_the_log_file_and_no_window_opens(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_RELAY_WINDOW": "1"}):
            self.start()
        health = daemon.read_health(self.port)
        assert health is not None
        self.assertEqual(health["window"], 0)
        self.assertEqual(health["utf8"], 1)
        log = (data_dir() / "logs" / "relay.log").read_text(encoding="utf-8")
        self.assertIn("가짜 중계기 준비", log)

    def test_a_big_log_is_rotated_keeping_one_old_file(self) -> None:
        log = data_dir() / "logs" / "relay.log"
        log.parent.mkdir(parents=True)
        old = log.with_name("relay.log.1")
        old.write_text("older", encoding="utf-8")
        log.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
        self.start()
        self.assertEqual(old.stat().st_size, 5 * 1024 * 1024 + 1)
        self.assertEqual(list(log.parent.glob("relay.log*")).__len__(), 2)
        self.assertLess(log.stat().st_size, 5 * 1024 * 1024)
        self.assertIn("가짜 중계기 준비", log.read_text(encoding="utf-8"))

    def test_a_small_log_is_kept(self) -> None:
        log = data_dir() / "logs" / "relay.log"
        log.parent.mkdir(parents=True)
        log.write_text("earlier line\n", encoding="utf-8")
        self.start()
        self.assertIn("earlier line", log.read_text(encoding="utf-8"))
        self.assertFalse(log.with_name("relay.log.1").exists())

    def test_second_start_does_not_launch_again(self) -> None:
        first = self.start()
        second = self.start()
        self.assertEqual(self.launches(), 1)
        self.assertEqual(second.pid, first.pid)
        self.assertTrue(second.running)
        self.assertIn("이미 실행 중", second.message)

    def test_port_held_by_another_program(self) -> None:
        for body in (b'{"app": "other", "pid": 1}', b"<html>hello</html>", b'["llmswitch"]', b'{"app": "llmswitch"}'):
            with self.subTest(body=body), answering(body) as port:
                self.port = port
                with self.assertRaises(LlmSwitchError) as caught:
                    self.start()
                self.assertIn("다른 프로그램", str(caught.exception))
                self.assertIn(str(port), str(caught.exception))
                self.assertEqual(self.launches(), 0)
                self.assertFalse(self.pid_file().exists())

    def test_port_held_by_a_program_that_never_answers(self) -> None:
        with socket.socket() as sock:
            sock.bind((HOST, self.port))
            sock.listen()
            with mock.patch.object(daemon, "ANSWER_TIMEOUT_S", 0.3), self.assertRaises(LlmSwitchError) as caught:
                self.start()
        self.assertIn("다른 프로그램", str(caught.exception))
        self.assertEqual(self.launches(), 0)

    def test_relay_that_ends_at_once_shows_the_last_log_lines(self) -> None:
        log = data_dir() / "logs" / "relay.log"
        log.parent.mkdir(parents=True)
        log.write_text("어제의 기록\n", encoding="utf-8")
        command = [PYTHON, "-S", "-c", "print('설정 파일이 없습니다'); raise SystemExit(3)"]
        with self.assertRaises(LlmSwitchError) as caught:
            daemon.start(self.config, port=self.port, command=command, timeout=60)
        text = str(caught.exception)
        self.assertIn("설정 파일이 없습니다", text)
        self.assertNotIn("어제의 기록", text)
        self.assertIn("relay.log", text)
        self.assertIn("어제의 기록", log.read_text(encoding="utf-8"))
        self.assertFalse(self.pid_file().exists())

    def test_relay_that_never_answers_is_ended(self) -> None:
        gate = self.tmp / "gate"  # the relay listens only after this file exists
        # The limit starts to run when the relay has started, however busy the PC is.
        began = time.monotonic()
        self.clock.monotonic = lambda: time.monotonic() if self.launches() else began
        launched: list[subprocess.Popen[bytes]] = []
        launch = daemon._launch

        def spy(command: list[str], log: Path) -> subprocess.Popen[bytes]:
            launched.append(launch(command, log))
            return launched[0]

        with mock.patch.object(daemon, "_launch", spy), self.assertRaises(LlmSwitchError) as caught:
            self.start(timeout=0.4, gate=gate)
        self.addCleanup(launched[0].kill)
        self.assertIsNotNone(launched[0].poll())  # ended by start(), not by luck or by the gate
        self.assertIn("relay.log", str(caught.exception))
        self.assertEqual(self.launches(), 1)
        self.assertFalse(self.pid_file().exists())
        gate.write_text("", encoding="utf-8")
        time.sleep(0.15)  # a relay that was not ended would be listening by now
        self.assertIsNone(daemon.read_health(self.port))

    def test_missing_program_is_explained(self) -> None:
        with self.assertRaises(LlmSwitchError) as caught:
            daemon.start(self.config, port=self.port, command=[str(self.tmp / "none.exe")], timeout=5)
        self.assertIn("시작하지 못했습니다", str(caught.exception))

    def test_relay_outlives_the_process_that_started_it(self) -> None:
        code = (
            "import sys; from pathlib import Path; from llmswitch import daemon;"
            "print(daemon.start(Path(sys.argv[1]), port=int(sys.argv[2]), command=sys.argv[3:]).pid)"
        )
        starter = subprocess.Popen(
            [sys.executable, "-c", code, str(self.config), str(self.port), *self.command()],
            stdout=subprocess.PIPE,
            cwd=REPO,
        )
        try:
            # Ends only when nobody holds the pipe any more, so the relay must not have inherited it.
            output, _ = starter.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("the relay holds the output of the process that started it")
        self.assertEqual(starter.returncode, 0)
        self.assertEqual(daemon.status(port=self.port).pid, int(output))

    def test_proxy_settings_are_ignored(self) -> None:
        proxy = "http://127.0.0.1:%d" % free_port()
        with mock.patch.dict(os.environ, {"HTTP_PROXY": proxy, "http_proxy": proxy, "ALL_PROXY": proxy}):
            self.assertTrue(self.start().running)

    def test_default_command(self) -> None:
        command = daemon.server_command(Path("some") / "config.toml")
        self.assertEqual(command[1:4], ["-m", "llmswitch.server", "--config"])
        self.assertEqual(command[4], str((Path("some") / "config.toml").absolute()))
        self.assertTrue(Path(command[0]).is_file())
        if os.name == "nt":
            self.assertEqual(Path(command[0]).name.lower(), "pythonw.exe")


class StopAndStatusTest(DaemonCase):
    def test_stop_ends_the_relay(self) -> None:
        self.start()
        result = daemon.stop(port=self.port)
        self.assertFalse(result.running)
        self.assertIn("멈췄습니다", result.message)
        self.assertIsNone(daemon.read_health(self.port))
        self.assertFalse(self.pid_file().exists())
        self.assertFalse(daemon.status(port=self.port).running)

    def bystander(self) -> subprocess.Popen[bytes]:
        process = subprocess.Popen([PYTHON, "-I", "-S", "-c", "import time; time.sleep(60)"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_old_pid_file_never_ends_an_unrelated_process(self) -> None:
        process = self.bystander()
        self.pid_file().parent.mkdir(parents=True)
        self.pid_file().write_text(str(process.pid), encoding="utf-8")
        result = daemon.stop(port=self.port)  # nothing listens
        self.assertIn("실행 중이 아닙니다", result.message)
        self.assertIsNone(process.poll())
        self.assertFalse(self.pid_file().exists())

    def test_stop_refuses_another_program_on_the_port(self) -> None:
        process = self.bystander()
        self.pid_file().parent.mkdir(parents=True)
        self.pid_file().write_text(str(process.pid), encoding="utf-8")
        body = json.dumps({"app": "other", "pid": process.pid}).encode()
        with answering(body) as port, self.assertRaises(LlmSwitchError) as caught:
            daemon.stop(port=port)
        self.assertIn("다른 프로그램", str(caught.exception))
        self.assertIsNone(process.poll())

    def test_stop_refuses_a_relay_with_another_pid(self) -> None:
        self.start()
        pid = self.pid_file().read_text(encoding="utf-8")
        for content in ("1", "", "not a number", None):
            with self.subTest(content=content):
                self.pid_file().unlink(missing_ok=True)
                if content is not None:
                    self.pid_file().write_text(content, encoding="utf-8")
                with self.assertRaises(LlmSwitchError):
                    daemon.stop(port=self.port)
                self.assertTrue(daemon.status(port=self.port).running)
        self.pid_file().write_text(pid, encoding="utf-8")

    def test_status(self) -> None:
        off = daemon.status(port=self.port)
        self.assertFalse(off.running)
        self.assertIsNone(off.pid)
        self.assertIn("llm start", off.message)
        started = self.start()
        on = daemon.status(port=self.port)
        self.assertTrue(on.running)
        self.assertEqual(on.pid, started.pid)
        self.assertIn("실행 중", on.message)
        with answering(b"{}") as port:
            other = daemon.status(port=port)
        self.assertFalse(other.running)
        self.assertIn("다른 프로그램", other.message)

    def test_port_advice_gives_the_recorded_relay_number(self) -> None:
        # A hung relay and another program look the same from outside; only this number tells them apart.
        with answering(b"{}") as port:
            self.assertNotIn("llm start로 켠 중계기", daemon.status(port=port).message)
            self.pid_file().parent.mkdir(parents=True)
            self.pid_file().write_text("54321", encoding="utf-8")
            messages = [daemon.status(port=port).message]
            for action in (lambda: daemon.start(self.config, port=port), lambda: daemon.stop(port=port)):
                with self.assertRaises(LlmSwitchError) as caught:
                    action()
                messages.append(str(caught.exception))
        for message in messages:
            self.assertIn("llm start로 켠 중계기의 번호는 54321", message)

    @unittest.skipUnless(os.name == "nt", "the advice names Windows commands")
    def test_port_advice_lists_only_the_program_that_holds_the_port(self) -> None:
        code = "import socket, sys; s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); print('up', flush=True); sys.stdin.read()"
        with answering(b"{}") as port:
            client = subprocess.Popen(
                [PYTHON, "-I", "-S", "-c", code, str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
            )
            self.addCleanup(client.communicate)
            assert client.stdout is not None
            self.assertEqual(client.stdout.readline().strip(), b"up")  # connected, so the system lists it
            advice = re.search(r"netstat -ano( \| findstr \S+)+", daemon.status(port=port).message)
            assert advice is not None
            # A test port such as 7402 is also the start of 74021; 8791 is not the start of any port.
            lines = [line for line in self.shell(advice[0]).splitlines() if ":%d " % port in line]
        self.assertEqual([line.split()[-1] for line in lines], [str(os.getpid())])

    def shell(self, command: str) -> str:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(command, shell=True, capture_output=True, timeout=30, creationflags=flags)
        return result.stdout.decode("ascii", "replace")


@unittest.skipUnless(os.name == "nt", "the Startup folder exists only on Windows")
class AutostartTest(DaemonCase):
    def setUp(self) -> None:
        super().setUp()
        self.startup = self.tmp / "Startup"

    def test_on_writes_one_file_and_off_removes_it(self) -> None:
        self.startup.mkdir()
        (self.startup / "other.lnk").write_bytes(b"keep")
        path = daemon.set_autostart(True, config_path=self.config, startup_dir=self.startup)
        self.assertEqual(sorted(self.startup.iterdir()), sorted([path, self.startup / "other.lnk"]))
        text = path.read_text(encoding="utf-8")
        self.assertIn("pythonw.exe", text)
        self.assertIn("llmswitch.daemon", text)
        self.assertIn(str(self.config), text)
        daemon.set_autostart(True, config_path=self.config, startup_dir=self.startup)  # again: same file
        daemon.set_autostart(False, startup_dir=self.startup)
        daemon.set_autostart(False, startup_dir=self.startup)  # again: nothing to do
        self.assertEqual(list(self.startup.iterdir()), [self.startup / "other.lnk"])

    def test_default_folder_is_under_the_replaced_home(self) -> None:
        path = daemon.set_autostart(True, config_path=self.config)
        self.assertTrue(path.is_relative_to(self.tmp / "home"))
        self.assertEqual(path.parent.name, "Startup")

    def test_real_startup_folder_comes_from_appdata(self) -> None:
        env = {"LLMSWITCH_HOME": "", "APPDATA": r"X:\Roaming"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(daemon.startup_folder(), Path(r"X:\Roaming\Microsoft\Windows\Start Menu\Programs\Startup"))

    def test_a_file_someone_else_made_is_left_alone(self) -> None:
        self.startup.mkdir()
        theirs = self.startup / daemon.AUTOSTART_NAME
        theirs.write_bytes(b"@echo mine\r\n")
        for on in (True, False):
            with self.subTest(on=on), self.assertRaises(LlmSwitchError):
                daemon.set_autostart(on, config_path=self.config, startup_dir=self.startup)
        self.assertEqual(theirs.read_bytes(), b"@echo mine\r\n")

    def test_the_file_really_runs_with_awkward_folder_names(self) -> None:
        folder = self.tmp / "한글 폴더 100% a&b (x)^"
        folder.mkdir()
        script = folder / "write args.py"
        script.write_text(
            "import json, pathlib, sys\n"
            "part = pathlib.Path(__file__).with_name('part')\n"
            "part.write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "part.rename(part.with_name('args.json'))\n",
            encoding="utf-8",
        )
        config = folder / "config.toml"
        path = daemon.set_autostart(True, startup_dir=self.startup, command=[sys.executable, str(script), str(config)])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(["cmd.exe", "/d", "/c", str(path)], check=True, timeout=30, creationflags=flags)
        result = folder / "args.json"
        self.assertTrue(wait_for(result.exists, timeout=30))
        self.assertEqual(json.loads(result.read_text(encoding="utf-8")), [str(config)])


class MainTest(DaemonCase):
    """`pythonw -m llmswitch.daemon` is what Windows runs at sign-in. It has no screen to print to."""

    def test_failure_is_written_to_the_log(self) -> None:
        with mock.patch.object(daemon, "start", side_effect=LlmSwitchError("포트가 막혔습니다")):
            self.assertEqual(daemon.main([str(self.config)]), 1)
        log = (data_dir() / "logs" / "relay.log").read_text(encoding="utf-8")
        self.assertIn("포트가 막혔습니다", log)

    def test_unexpected_failure_is_written_to_the_log(self) -> None:
        with mock.patch.object(daemon, "start", side_effect=RuntimeError("뜻밖의 오류 abc")):
            self.assertEqual(daemon.main([str(self.config)]), 1)
        log = (data_dir() / "logs" / "relay.log").read_text(encoding="utf-8")
        self.assertIn("RuntimeError", log)
        self.assertIn("뜻밖의 오류 abc", log)

    def test_starts_the_given_config(self) -> None:
        with mock.patch.object(daemon, "start") as start:
            self.assertEqual(daemon.main([str(self.config)]), 0)
        self.assertEqual(start.call_args.args, (self.config,))


if __name__ == "__main__":
    unittest.main()
