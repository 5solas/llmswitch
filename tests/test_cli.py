"""The `llm` command, with and without a running relay. No real tool, home folder or port 8791 is touched."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import types
import unittest
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest import mock

from llmswitch import advice, cli, control, daemon, remote, winenv
from llmswitch.config import HOME_ENV, data_dir
from llmswitch.contracts import Finding, ProcResult
from llmswitch.install.drift import Drift
from llmswitch.install.originals import Originals
from llmswitch.records import Record
from llmswitch.state import State
from llmswitch.translate import cache as cache_module
from llmswitch.translate import quality
from llmswitch.translate.cache import TranslationCache, cache_key
from tests.fakes.fake_hermes import FakeCommands
from tests.fakes.fake_provider import FakeModel, FakeProvider
from tests.helpers import temporary_home
from tests.server_helpers import CONFIG, KEY, KEY_ENV, RelayCase

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.toml"


@contextlib.contextmanager
def unused_port() -> Generator[int]:
    """A port nothing listens on, and that nobody else gets meanwhile."""
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        yield held.getsockname()[1]


def run(*args: str) -> tuple[int, str]:
    """The exit code and everything printed."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = cli.main(args)
    return code, out.getvalue()


def write_config(path: Path, base_url: str = "http://127.0.0.1:9/v1") -> None:
    values = {"base_url": base_url, "key_env": KEY_ENV, "first_output_timeout_s": 5, "total_wait_s": 10, "parallel": 24}
    path.write_text(CONFIG % values, encoding="utf-8")


class CliCase(unittest.TestCase):
    """The relay is off. Port 0 is refused at once, where a closed port takes Windows 2 s to report."""

    port = 0

    def setUp(self) -> None:
        self.home = self.enterContext(temporary_home(**{KEY_ENV: KEY, "PATH": ""}))
        self.cfg_path = self.home / "config.toml"
        self.enterContext(mock.patch.dict(os.environ, {"LLMSWITCH_CONFIG": str(self.cfg_path)}))
        self.enterContext(mock.patch.object(winenv, "stored_env", lambda name: ""))
        self.enterContext(mock.patch.object(winenv, "saved_env", lambda name: ("", "")))
        self.enterContext(mock.patch.object(remote, "PORT", self.port))
        write_config(self.cfg_path)
        self.program = self.enterContext(mock.patch.object(cli, "llm_command", return_value="llm"))

    def saved(self) -> dict[str, Any]:
        return json.loads((data_dir() / "state.json").read_text(encoding="utf-8"))

    def fails(self, *args: str, code: int = 2) -> str:
        found, out = run(*args)
        self.assertEqual(found, code, out)
        self.assertRegex(out, "[가-힣]")
        return out

    def works(self, *args: str) -> str:
        code, out = run(*args)
        self.assertEqual(code, 0, out)
        return out


class TestOverview(CliCase):
    def test_names_every_command_and_the_current_roles(self) -> None:
        out = self.works()
        for command in (
            "start",
            "stop",
            "status",
            "open",
            "use",
            "set",
            "limit",
            "translation",
            "translate",
            "cache clear",
            "models",
            "check",
            "test",
            "install",
            "restore",
            "autostart",
        ):
            self.assertIn("llm " + command, out)
        self.assertRegex(out, r"lead +주력 +nemotron")
        self.assertRegex(out, r"review +검토 +inkling")
        self.assertEqual(self.works("--help"), out)

    def test_help_of_one_command(self) -> None:
        out = self.works("set", "-h")
        self.assertIn("llm set 역할 모델", out)
        self.assertNotIn("usage:", out)

    def test_broken_config_still_shows_the_commands(self) -> None:
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        out = self.fails()
        self.assertIn("llm status", out)
        self.assertIn("config.toml", out)
        self.assertIn("1번째 줄", out)

    def test_starts_fast(self) -> None:
        code = (
            "import sys, llmswitch.cli\n"
            "slow = ['starlette', 'uvicorn', 'asyncio', 'llmswitch.check', 'llmswitch.install', 'sqlite3']\n"
            "print([name for name in slow if name in sys.modules])"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip(), "[]")


class TestMissingConfig(CliCase):
    def test_first_command_copies_the_example_and_says_so(self) -> None:
        self.cfg_path.unlink()
        example = self.cfg_path.with_name("config.example.toml")
        example.write_bytes(EXAMPLE.read_bytes())
        out = run("status")[1]
        self.assertEqual(self.cfg_path.read_bytes(), EXAMPLE.read_bytes())
        self.assertIn(str(self.cfg_path), out)
        self.assertNotIn(str(self.cfg_path), run("status")[1])

    def test_without_an_example_it_is_explained(self) -> None:
        self.cfg_path.unlink()
        self.assertIn(str(self.cfg_path), self.fails("use", "nemotron"))
        self.assertFalse(self.cfg_path.exists())


class TestWrongInput(CliCase):
    def test_closest_name_is_given(self) -> None:
        for args, closest in (
            (("stauts",), "llm status"),
            (("use", "nemotorn"), "nemotron"),
            (("set", "laed", "inkling"), "lead"),
            (("set", "lead", "Inklin"), "inkling"),
            (("limit", "gema", "3"), "gemma"),
            (("translation", "nemotrn", "off"), "nemotron"),
        ):
            with self.subTest(args=args):
                out = self.fails(*args)
                self.assertRegex(out, "비슷한 [^:\n]*: %s\n" % closest)
        self.assertFalse((data_dir() / "state.json").exists())

    def test_valid_names_are_listed_when_none_is_close(self) -> None:
        out = self.fails("use", "xyz")
        self.assertNotIn("비슷한", out)
        self.assertIn("inkling, nemotron", out)

    def test_wrong_form_shows_the_right_one(self) -> None:
        for args in (
            ("set", "lead"),
            ("use",),
            ("limit", "gemma", "many"),
            ("translation", "nemotron", "maybe"),
            ("cache",),
            ("cache", "empty"),
            ("translate",),
            ("test", "--parallel", "0"),
            ("install", "--dryrun"),
            ("autostart",),
        ):
            with self.subTest(args=args):
                out = self.fails(*args)
                self.assertIn("llm " + args[0], out)
                self.assertNotRegex(out, "error|invalid|usage|required|Traceback")
        self.assertFalse(data_dir().exists())

    def test_value_out_of_range(self) -> None:
        self.assertIn("512", self.fails("limit", "gemma", "513"))


class TestSwitchesWhileOff(CliCase):
    def test_changes_are_saved_for_the_next_start(self) -> None:
        for args, key, value in (
            (("use", "inkling"), "preset", "inkling"),
            (("set", "build", "inkling"), "roles", {"build": "inkling"}),
            (("limit", "gemma", "3"), "parallel", {"gemma": 3}),
            (("translation", "nemotron", "off"), "translate", {"nemotron": False}),
        ):
            with self.subTest(args=args):
                self.assertIn("llm start", self.works(*args))
                self.assertEqual(self.saved()[key], value)
        self.assertRegex(self.works(), r"build +작업 +inkling")

    def test_gemma_gets_no_other_role_than_quick(self) -> None:
        self.assertIn("quick", self.fails("set", "lead", "gemma"))

    def test_role_for_shortening_conversations(self) -> None:
        self.assertRegex(self.works(), r"compact +대화 압축 +nemotron")
        self.works("set", "compact", "inkling")
        self.assertEqual(self.saved()["roles"], {"compact": "inkling"})

    def test_model_that_takes_less_than_the_tools_expect_is_told(self) -> None:
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(text + '\n[models.small]\nmodel_id = "a/small"\ncontext = 65536\n', encoding="utf-8")
        self.assertIn("46694", self.works("set", "lead", "small"))
        self.assertNotIn("46694", self.works("set", "quick", "gemma"))
        self.assertIn("quick", self.works("set", "quick", "small"))
        self.assertNotIn("46694", self.works("use", "nemotron"))

    def test_relay_from_before_an_update_is_still_shown(self) -> None:
        status = {"roles": {"lead": "a"}, "preset": "p", "preset_modified": False}
        self.assertEqual(cli._roles_text(status).splitlines()[0].split(), ["lead", "주력", "a"])

    def test_status_says_that_it_is_off(self) -> None:
        with unused_port() as port, mock.patch.object(remote, "PORT", port):  # a real refused connection
            out = self.fails("status", code=1)
        self.assertIn("llm start", out)
        self.assertRegex(out, r"lead +주력 +nemotron")

    def test_open_does_not_open_a_dead_page(self) -> None:
        with mock.patch("webbrowser.open") as opened:
            self.assertIn("llm start", self.fails("open", code=1))
        opened.assert_not_called()

    def test_stop(self) -> None:
        self.assertIn("실행 중이 아닙니다", self.works("stop"))

    def test_start_with_a_broken_config_names_the_line(self) -> None:
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        with mock.patch.object(daemon, "_launch") as launch:
            self.assertIn("1번째 줄", self.fails("start"))
        launch.assert_not_called()

    def test_start(self) -> None:
        started = daemon.RelayStatus(True, "중계기를 시작했습니다.", 5)
        with mock.patch.object(daemon, "start", return_value=started) as start:
            out = self.works("start")
        start.assert_called_once_with(self.cfg_path, port=remote.PORT)
        self.assertIn("중계기를 시작했습니다.", out)
        self.assertIn("llm open", out)

    def test_other_program_on_the_port_is_not_the_relay(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as server:  # accepts and never answers
            with (
                mock.patch.object(remote, "PORT", server.getsockname()[1]),
                mock.patch.object(remote, "ANSWER_S", 0.05),
                mock.patch.object(daemon, "ANSWER_TIMEOUT_S", 0.05),
            ):
                self.assertIn("netstat", self.fails("use", "inkling"))
        self.assertFalse((data_dir() / "state.json").exists())


class TestWithRelay(RelayCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.drift = Drift([], [])
        self.enterContext(mock.patch.object(control.drift, "look", lambda cfg: self.drift))
        self.enterContext(mock.patch.dict(os.environ, {"LLMSWITCH_CONFIG": str(self.cfg_path)}))

    async def start_relay(self, **values: Any) -> None:
        await super().start_relay(**values)
        self.enterContext(mock.patch.object(remote, "PORT", self.client.base_url.port))

    async def llm(self, *args: str) -> tuple[int, str]:
        return await asyncio.to_thread(run, *args)

    async def test_switches_reach_the_running_relay(self) -> None:
        await self.start_relay()
        code, out = await self.llm("set", "lead", "inkling")
        self.assertEqual(code, 0, out)
        self.assertNotIn("llm start", out)
        self.assertEqual(self.relay.state.roles["lead"], "inkling")
        await self.llm("limit", "gemma", "3")
        self.assertEqual(self.relay.limiter.snapshot()["gemma"]["limit"], 3)
        await self.llm("translation", "nemotron", "off")
        self.assertFalse(self.relay.state.translate["nemotron"])
        code, out = await self.llm("use", "inkling")
        self.assertIn("inkling", out)
        self.assertEqual((self.relay.state.preset, self.relay.state.modified(self.relay.cfg)), ("inkling", False))

    async def test_answer_of_the_relay_is_shown_when_it_refuses(self) -> None:
        await self.start_relay()
        code, out = await self.llm("limit", "gemma", "0")
        self.assertEqual(code, 2)
        self.assertIn("512", out)

    async def test_status(self) -> None:
        await self.start_relay()
        self.drift = Drift([], ["omo 설정이 이상합니다."])
        for _ in range(10):
            self.relay.health.record("inkling", True, 9100, time.monotonic())
            self.relay.health.record_speed("inkling", 290, 10.0, time.monotonic())
        self.relay.state.use_preset("inkling")
        self.relay.records.add(Record(ts=time.time(), tool="omo", role="lead"))
        code, out = await self.llm("status")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"lead +주력 +inkling +1건")
        self.assertRegex(out, r"build +작업 +nemotron +없음")
        self.assertRegex(out, r"inkling +0 +0 +24 +9\.1초 +초당 29토큰 +\S+ +느림")
        self.assertIn("llm use nemotron", out)
        self.assertIn("omo 설정이 이상합니다.", out)

    async def test_status_shows_config_problems_once(self) -> None:
        await self.start_relay()
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        code, out = await self.llm("status")  # the relay goes on with the old values
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("1번째 줄"), 1)

    async def test_start_does_not_run_a_second_one(self) -> None:
        await self.start_relay()
        with mock.patch.object(daemon, "_launch") as launch:
            code, out = await self.llm("start")
        self.assertEqual(code, 0)
        self.assertIn("이미 실행 중", out)
        launch.assert_not_called()

    async def test_open(self) -> None:
        await self.start_relay()
        with mock.patch("webbrowser.open", return_value=True) as opened:
            code, _ = await self.llm("open")
        self.assertEqual(code, 0)
        opened.assert_called_once_with("http://127.0.0.1:%d/" % remote.PORT)


class TestTranslate(CliCase):
    def serve(self, **fields: Any) -> FakeProvider:
        def translate(text: str, direction: str) -> str:
            path = text.split("⟦")[1].split("⟧")[0] if "⟦" in text else "0"
            options = " ".join(re.findall(r"(?<!\S)--?[a-z]+", text))  # the translator must not lose them
            return "Fix only ⟦%s⟧. %s" % (path, options) if direction == "ko-en" else "⟦%s⟧만 고치세요." % path

        models = {"org/gemma": FakeModel(), "org/nemotron": FakeModel()}
        provider = self.enterContext(FakeProvider(models, translate=translate, key=KEY, **fields))
        write_config(self.cfg_path, provider.base_url)
        return provider

    def test_shows_english_and_the_way_back(self) -> None:
        provider = self.serve()
        out = self.works("translate", "`main.py`만", "고쳐", "줘")
        self.assertIn("영어: Fix only `main.py`.", out)
        self.assertRegex(out, r"다시 한국어\(nemotron\): `main.py`만 고치세요")
        models = [body["model"] for body in provider.bodies("/v1/chat/completions")]
        self.assertEqual(models, ["org/gemma", "org/nemotron"])
        self.assertFalse(data_dir().exists())

    def test_words_that_look_like_options(self) -> None:
        self.serve()
        for words in (
            ("`main.py`에", "-v", "옵션을", "넣어", "줘"),
            ("--check", "옵션만", "`main.py`에서", "빼", "줘"),
            ("-h", "옵션과", "--", "`main.py`만", "설명해", "줘"),
            ("--verbose 옵션만 `main.py`에 넣어 줘",),
        ):
            with self.subTest(words=words), mock.patch.object(quality, "both_ways", wraps=quality.both_ways) as asked:
                self.assertIn("영어: Fix only `main.py`.", self.works("translate", *words))
                self.assertEqual(asked.call_args.args[1], " ".join(words))
        self.assertIn("llm translate 문장", self.works("translate", "--help"))
        self.assertIn("llm translate 문장", self.fails("translate", "--chek"))

    def test_text_without_korean_needs_no_call(self) -> None:
        provider = self.serve()
        self.assertIn("한국어가 없", self.works("translate", "Fix main.py"))
        self.assertEqual(provider.requests, [])

    def test_failure_names_the_next_command_and_no_key(self) -> None:
        self.serve().models["org/gemma"].chat_status = 500
        out = self.fails("translate", "고쳐 줘", code=1)
        self.assertIn("500", out)
        self.assertIn("llm check", out)
        self.assertNotIn(KEY, out)

    def test_check_runs_the_fixed_sentences(self) -> None:
        for status, code in (("정상", 0), ("실패", 1)):
            with mock.patch.object(quality, "run", return_value=[Finding(status, "1. 문장", "영어: x")]) as check:
                found, out = run("translate", "--check")
            self.assertEqual(found, code)
            self.assertIn("[%s] 1. 문장" % status, out)
            check.assert_called_once()


class TestCache(CliCase):
    def test_clear_removes_the_sentences_from_the_file(self) -> None:
        path = data_dir() / "cache.sqlite3"
        source = "비밀 프로젝트 이름은 고래입니다"
        with TranslationCache(path) as cache:  # still open, as in a running relay
            asyncio.run(cache.put(cache_key("ko-en", "m", source), "ko-en", source, "The secret is whale"))
            self.assertIn("1개", self.works("cache", "clear"))
            self.assertEqual(cache.stats()["rows"], 0)
            for file in path.parent.glob("cache.sqlite3*"):
                self.assertNotIn(b"whale", file.read_bytes(), file.name)

    def test_nothing_to_clear(self) -> None:
        self.assertIn("없습니다", self.works("cache", "clear"))
        self.assertFalse(data_dir().exists())

    def test_locked_file(self) -> None:
        path = data_dir() / "cache.sqlite3"
        with TranslationCache(path), contextlib.closing(sqlite3.connect(path)) as other:
            other.execute("BEGIN IMMEDIATE")
            with mock.patch.object(cache_module, "LOCK_WAIT_S", 0.02):
                out = self.fails("cache", "clear")
        self.assertIn("\n  llm stop\n  llm cache clear", out)
        self.assertNotIn("locked", out)

    def test_damaged_file(self) -> None:
        path = data_dir() / "cache.sqlite3"
        with TranslationCache(path) as cache:
            asyncio.run(cache.put(cache_key("ko-en", "m", "가"), "ko-en", "가", "a" * 20000))
        healthy = path.read_bytes()
        for name in ("llm", "llm.cmd"):  # the installed command, for the process below
            (self.home / name).touch(0o755)
        env = os.environ | {"PATH": str(self.home), "PATHEXT": ".CMD"}
        runs = []
        for name, content in (
            ("not a database", "망가진 파일".encode() * 500),
            ("pages overwritten", healthy[:4096] + b"\xff" * (len(healthy) - 4096)),
        ):
            home = self.home / name.replace(" ", "-")  # a folder of its own, so that the processes run side by side
            file = home / ".llmswitch" / "cache.sqlite3"
            file.parent.mkdir(parents=True)
            file.write_bytes(content)
            # A process of its own: a log line without a handler goes to the real stderr.
            command = [sys.executable, "-X", "utf8", "-m", "llmswitch.cli", "cache", "clear"]
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                env=env | {HOME_ENV: str(home)},
            )
            runs.append((name, file, process))
        for name, file, process in runs:
            with self.subTest(name=name):
                stdout, stderr = process.communicate()
                self.assertEqual((process.returncode, stdout), (2, ""))
                self.assertIn("손상", stderr)
                self.assertIn('\n  llm stop\n  del "%s*"\n  llm start' % file, stderr)
                self.assertNotRegex(stderr.replace(str(file), ""), r"database|malformed|Traceback|\(")

    def test_file_without_a_table(self) -> None:
        path = data_dir() / "cache.sqlite3"
        path.parent.mkdir()
        path.touch()
        self.assertIn("0개", self.works("cache", "clear"))


class TestWorkingForm(CliCase):
    """Before the first install there is no `llm` command, so what is printed must not tell to type it."""

    def test_fixes_show_the_form_that_works(self) -> None:
        fix = (
            "이 명령으로 켜세요:\n  llm start\n새 터미널에서 llm check를 실행하세요. uv run llm install은 그대로입니다."
        )
        self.program.return_value = "uv run llm"
        with mock.patch("llmswitch.check.run_checks", return_value=[Finding("실패", "항목", "", fix)]):
            out = self.fails("check", code=1)
        self.assertIn("\n      uv run llm start\n", out)
        self.assertIn("새 터미널에서 uv run llm check를", out)
        self.assertNotIn("uv run uv run", out)
        self.assertIn("uv run llm start", self.fails("status", code=1))
        self.assertIn("예: uv run llm limit nemotron 24", self.fails("limit"))
        self.assertIn("llm 대신 uv run llm", self.works())

    def test_command_is_looked_up_without_the_programs_own_folder(self) -> None:
        own = self.home / "venv"
        scripts, launchers = own / "Scripts", self.home / "bin"
        for folder in (scripts, launchers):
            folder.mkdir(parents=True)
            for name in ("llm", "llm.cmd"):
                (folder / name).write_text("")
                (folder / name).chmod(0o755)
        for path, uv, expected in (
            ([scripts, launchers], True, "llm"),
            ([scripts], True, "uv run llm"),
            ([scripts], False, str(Path(".venv") / "Scripts" / "llm")),
        ):
            if uv:
                for name in ("uv", "uv.cmd"):
                    (scripts / name).write_text("")
                    (scripts / name).chmod(0o755)
            else:
                for name in ("uv", "uv.cmd"):
                    (scripts / name).unlink()
            with (
                self.subTest(path=path, uv=uv),
                mock.patch.object(sys, "prefix", str(own)),
                mock.patch.dict(os.environ, {"PATH": os.pathsep.join(map(str, path)), "PATHEXT": ".CMD;.EXE"}),
            ):
                self.assertEqual(advice.llm_command(), expected)


class TestChecks(CliCase):
    def test_exit_code_tells_whether_something_failed(self) -> None:
        for status, code in (("정상", 0), ("주의", 0), ("확인 못 함", 0), ("실패", 1)):
            for command, name in (("check", "run_checks"), ("models", "compare_models")):
                with self.subTest(status=status, command=command):
                    with mock.patch("llmswitch.check." + name, return_value=[Finding(status, "항목")]):
                        found, out = run(command)
                    self.assertEqual(found, code)
                    self.assertIn("[%s] 항목" % status, out)

    def test_live_tests_come_from_livetest(self) -> None:
        calls: list[Any] = []
        printed: list[str] = []  # before the tools are started
        minutes = importlib.import_module("llmswitch.livetest").TOTAL_S / 60
        livetest = types.ModuleType("llmswitch.livetest")

        def run_tools(cfg: Any) -> list[Finding]:
            calls.append("tools")
            assert isinstance(sys.stdout, io.StringIO)
            printed.append(sys.stdout.getvalue())
            return [Finding("정상", "도구")]

        def run_parallel(cfg: Any, n: int) -> list[Finding]:
            calls.append(n)
            return [Finding("실패", "동시 요청")]

        vars(livetest).update(run_tools=run_tools, run_parallel=run_parallel)
        with mock.patch.dict(sys.modules, {"llmswitch.livetest": livetest}):
            self.assertIn("[정상] 도구", self.works("test"))
            self.assertIn("[실패] 동시 요청", self.fails("test", "--parallel", "24", code=1))
        self.assertEqual(calls, ["tools", 24])
        self.assertIn("%d분" % minutes, printed[0])


class TestInstall(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.commands = FakeCommands(self.home / "AppData" / "Local" / "hermes")
        self.commands.hermes_missing = True
        self.tasks = ""

        def run_command(cmd: Any, **options: Any) -> ProcResult:
            if cmd[0] == "tasklist":
                return ProcResult(list(cmd), 0, self.tasks, "", 0.0)
            return self.commands(cmd, **options)

        self.enterContext(mock.patch("llmswitch.install.proc.run", run_command))

    def files(self) -> list[Path]:
        return [path for path in self.home.rglob("*") if path.is_file() and path != self.cfg_path]

    def test_dry_run_changes_nothing(self) -> None:
        out = self.works("install", "--dry-run")
        self.assertIn("settings.json", out)
        self.assertIn("바꾸지 않았습니다", out)
        self.assertEqual(self.files(), [])

    def test_install_and_restore(self) -> None:
        self.tasks = '"opencode.exe","812","Console","1","90,000 K"\n"omp.exe","813","Console","1","1 K"\n'
        self.commands.opencode_status = "http://127.0.0.1:28894\n"
        out = self.works("install")
        self.assertIn("defaultModel", out)
        self.assertRegex(out, "실행 중[^\n]*: opencode2, omp")
        self.assertIn(["opencode", "service", "restart"], self.commands.calls)
        self.assertIn(str(data_dir() / "backups"), out)
        self.assertIn("llm start", out.splitlines()[-1])  # the relay is off
        self.assertTrue((self.home / ".local" / "bin" / "llm.cmd").exists())
        out = self.works("restore")
        self.assertIn("settings.json", out)
        self.assertIn("  llm install", out)  # the launcher is gone: the command comes from llm_command()
        self.assertNotIn("uv run", out)
        self.assertFalse((self.home / ".local" / "bin" / "llm.cmd").exists())
        self.assertIn("첫 설치 전으로 되돌렸습니다", out.splitlines()[-1])
        out = self.works("restore")
        self.assertIn("되돌릴 설정이 없습니다", out)
        self.assertNotIn("첫 설치 전과 같습니다", out)  # nothing was compared
        self.assertNotIn("아직 중계기", out)
        self.assertIn("설치 기록이 없어 아무 파일도 바꾸지 않았습니다", out.splitlines()[-1])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_restore_ends_the_automatic_start(self) -> None:
        path = daemon.startup_folder() / daemon.AUTOSTART_NAME
        self.works("autostart", "on")
        self.works("restore")  # without a record nothing is put back, and tools may still need the relay
        self.assertTrue(path.exists())
        self.works("install")
        out = self.works("restore")
        self.assertFalse(path.exists())
        self.assertIn("자동으로 켜지지 않습니다", out)
        self.assertIn("첫 설치 전으로 되돌렸습니다", out.splitlines()[-1])
        self.works("install")
        self.assertNotIn("자동으로", self.works("restore"))  # it was off

    def test_restore_names_the_command_that_works_without_uv(self) -> None:
        self.program.return_value = r".venv\Scripts\llm"
        self.works("install")
        out = self.works("restore")
        self.assertIn(r"  .venv\Scripts\llm install", out)
        self.assertNotIn("uv run", out)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_restore_names_the_command_that_ends_the_automatic_start(self) -> None:
        self.program.return_value = r".venv\Scripts\llm"
        self.works("autostart", "on")
        self.works("install")
        with mock.patch.object(daemon, "set_autostart", side_effect=OSError("no")):
            out = self.works("restore")
        self.assertIn(r".venv\Scripts\llm autostart off", out)
        self.assertNotIn("uv run", out)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_restore_leaves_a_foreign_file_in_the_startup_folder(self) -> None:
        path = daemon.startup_folder() / daemon.AUTOSTART_NAME
        path.parent.mkdir(parents=True)
        path.write_text("rem mine")
        self.works("install")
        self.assertNotIn("자동으로", self.works("restore"))
        self.assertTrue(path.exists())

    def test_restore_without_the_record_does_not_claim_the_settings_are_back(self) -> None:
        self.works("install")
        shutil.rmtree(data_dir())
        before = {path: path.read_bytes() for path in self.files()}
        out = self.works("restore")
        self.assertEqual({path: path.read_bytes() for path in self.files()}, before)
        self.assertNotIn("첫 설치 전", out)
        self.assertIn("설치 기록이 없어 아무 파일도 바꾸지 않았습니다", out)
        self.assertRegex(out, "아직 중계기를 쓰도록[^\n]*: omo, opencode2, omp, claude-local\n")
        self.assertIn("지우지 마세요", out.splitlines()[-1])

    def test_restore_names_tools_whose_stored_original_uses_the_relay(self) -> None:
        self.works("install")
        shutil.rmtree(data_dir())
        self.works("install")  # stores the installed files as the originals
        out = self.works("restore")
        self.assertRegex(out, "아직 중계기를 쓰도록[^\n]*: omo, opencode2, omp, claude-local\n")
        self.assertIn("지우지 마세요", out.splitlines()[-1])

    def test_restore_without_a_record_says_what_it_could_not_look_at(self) -> None:
        self.works("install")
        shutil.rmtree(data_dir())
        path = self.home / ".omp" / "agent" / "models.yml"
        path.unlink()
        path.mkdir()
        out = self.works("restore")
        self.assertRegex(out, "아직 중계기를 쓰도록[^\n]*: omo, opencode2, claude-local\n")
        self.assertRegex(out, "확인하지 못했습니다: omp")
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        out = self.works("restore")
        self.assertRegex(out, "확인하지 못했습니다: Hermes, omo, opencode2, omp, claude-local")
        self.assertNotIn("첫 설치 전", out)

    def test_restore_when_the_files_are_already_back(self) -> None:
        self.works("install")
        for entry in Originals.load().entries.values():
            self.assertEqual(entry.stored, "")  # none of them existed
            Path(entry.path).unlink(missing_ok=True)
        self.assertIn("바꾼 파일이 없습니다", self.works("restore").splitlines()[-1])

    def test_stopped_opencode_service_stays_stopped(self) -> None:
        self.commands.opencode_status = "stopped\n"
        self.works("install")
        self.assertNotIn(["opencode", "service", "restart"], self.commands.calls)

    def test_restore_needs_no_config(self) -> None:
        self.works("install")
        self.cfg_path.write_text("provider = ", encoding="utf-8")
        self.works("restore")

    def test_next_step_with_a_running_relay(self) -> None:
        with mock.patch.object(daemon, "status", return_value=daemon.RelayStatus(True, "", 1)):
            self.assertIn("llm test", self.works("install").splitlines()[-1])


class TestAutostart(CliCase):
    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_on_and_off(self) -> None:
        path = daemon.startup_folder() / daemon.AUTOSTART_NAME
        self.assertTrue(path.is_relative_to(self.home))
        self.assertIn(str(path), self.works("autostart", "on"))
        self.assertIn(str(self.cfg_path), path.read_text(encoding="utf-8"))
        self.works("autostart", "off")
        self.assertFalse(path.exists())


class TestConsole(CliCase):
    def output(self, encoding: str) -> str:
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding=encoding, write_through=True)
        with mock.patch.object(sys, "stdout", stream), mock.patch.object(sys, "stderr", stream):
            finding = Finding("정상", "⟦0⟧ 😀 확인")
            with mock.patch("llmswitch.check.run_checks", return_value=[finding]):
                self.assertEqual(cli.main(["check"]), 0)
            found = stream.encoding
        return raw.getvalue().decode(found)

    def test_characters_a_console_lacks_do_not_stop_it(self) -> None:
        self.assertRegex(self.output("cp949"), r"\[정상\] .*확인")
        self.assertIn("⟦0⟧ 😀 확인", self.output("utf-8"))
        self.assertIn("[정상] ⟦0⟧ 😀 확인", self.output("cp1252"))  # without Korean letters nothing could be read


class TestStateFile(CliCase):
    def test_file_that_cannot_be_written_is_explained(self) -> None:
        data_dir().mkdir()
        (data_dir() / "state.json").mkdir()
        out = self.fails("use", "inkling")
        self.assertIn("state.json", out)
        self.assertEqual(State.load(data_dir() / "state.json", cli.load_config(self.cfg_path)).preset, "nemotron")


if __name__ == "__main__":
    unittest.main()
