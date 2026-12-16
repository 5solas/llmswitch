"""The launchers in ~/.local/bin, run for real with a stand-in for the program they start."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

from llmswitch.config import advertised_context
from llmswitch.errors import InstallError
from llmswitch.install import proc
from llmswitch.install.apply import Change
from llmswitch.tools import claude
from tests.helpers import example_config, temporary_home

SAMPLE = Path(__file__).resolve().parent.parent / "docs" / "verified" / "samples" / "claude-local.env"
PRINT_ENV = (
    "import json,os,sys; print(json.dumps([dict(os.environ), sys.argv[1:], sys.stdin.buffer.read().decode('utf-8')]))"
)


def find_sh() -> str | None:
    """Git Bash's sh on Windows; ``bash`` on PATH may be the one of WSL, which cannot run Windows paths."""
    if found := shutil.which("sh"):
        return found
    git = shutil.which("git")
    beside = Path(git).resolve().parent.parent / "bin" / "sh.exe" if git else None
    return str(beside) if beside and beside.is_file() else None


SH = find_sh()


class LauncherCase(unittest.TestCase):
    def setUp(self) -> None:
        context = temporary_home()
        self.home = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.cfg = example_config()
        self.bin = self.home / ".local" / "bin"

    def build(self) -> dict[str, Change]:
        return {change.path.name: change for change in claude.build(self.cfg, self.home)}

    def install(self) -> None:
        self.bin.mkdir(parents=True)
        for change in self.build().values():
            assert change.content is not None
            change.path.write_bytes(change.content)
            change.path.chmod(0o755)


class TestFiles(LauncherCase):
    def test_four_files_for_two_commands(self) -> None:
        changes = self.build()
        self.assertEqual(
            {name: change.tool for name, change in changes.items()},
            {"claude-local": "claude", "claude-local.cmd": "claude", "llm": "llm", "llm.cmd": "llm"},
        )
        for name, change in changes.items():
            assert change.content is not None
            self.assertEqual(change.path.parent, self.bin)
            lines = change.content.count(b"\n")
            self.assertEqual(change.content.count(b"\r\n"), lines if name.endswith(".cmd") else 0)

    def test_a_file_we_did_not_make_stops_the_install(self) -> None:
        self.bin.mkdir(parents=True)
        for name in ("llm", "llm.exe", "claude-local.cmd"):  # llm.exe would win over our llm.cmd
            with self.subTest(name=name):
                foreign = self.bin / name
                foreign.write_bytes(b"MZ my own tool")
                with self.assertRaises(InstallError) as caught:
                    self.build()
                self.assertIn(str(foreign), str(caught.exception))
                foreign.unlink()

    def test_our_own_files_are_replaced(self) -> None:
        self.install()
        self.assertEqual(len(self.build()), 4)

    def test_note_when_the_folder_is_not_on_path(self) -> None:
        def notes() -> str:
            return "\n".join(note for change in self.build().values() for note in change.notes)

        with mock.patch.dict(os.environ, {"PATH": str(self.home)}):
            self.assertIn(str(self.bin), notes())
        listed = os.pathsep.join([str(self.home), str(self.bin) + os.sep])
        with mock.patch.dict(os.environ, {"PATH": listed}):
            self.assertEqual(notes(), "")

    def test_python_below_a_korean_or_percent_folder_still_starts(self) -> None:
        with mock.patch.object(sys, "executable", r"C:\Users\홍길동\100%\python.exe"):
            content = self.build()["llm.cmd"].content
        assert content is not None
        lines = content.decode("utf-8").splitlines()
        self.assertIn("chcp 65001 >nul", lines)
        self.assertIn(r'"C:\Users\홍길동\100%%\python.exe"', lines[-1])
        self.assertLess(lines.index("chcp 65001 >nul"), len(lines) - 1)


class TestRunning(LauncherCase):
    def setUp(self) -> None:
        super().setUp()
        self.install()
        self.fake = self.home / "fake"
        self.fake.mkdir()
        script = self.fake / "print_env.py"
        script.write_text(PRINT_ENV, encoding="utf-8")
        python = Path(sys.executable).as_posix()
        (self.fake / "claude").write_text(
            '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (python, script.as_posix()), newline="\n"
        )
        (self.fake / "claude").chmod(0o755)
        (self.fake / "claude.cmd").write_text('@"%s" "%s" %%*\r\n@exit /b 7\r\n' % (sys.executable, script), newline="")
        self.expected = {
            name: value
            for name, value in re.findall(r"^(\w+)=(.*)$", SAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
            if value
        }
        for name in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_CODE_MAX_CONTEXT_TOKENS"):
            self.expected[name] = str(advertised_context(self.cfg))

    def env(self, **more: str) -> dict[str, str]:
        # A key and an address the user already has must not reach the relay process.
        path = os.pathsep.join([str(self.fake), os.environ["PATH"]])
        return {"PATH": path, "ANTHROPIC_API_KEY": "real-key", "ANTHROPIC_BASE_URL": "https://example.com", **more}

    def check(self, argv: list[str], returncode: int) -> None:
        task = 'first line\n둘째 줄 "quoted" $HOME %PATH%\n'
        for own, no_proxy in (("", ""), ("corp.example", ",corp.example")):
            result = proc.run(
                argv + ["-p", "--model", "build"], env=self.env(NO_PROXY=own), input_text=task, timeout=60
            )
            self.assertEqual(result.returncode, returncode, result.stderr)
            env, args, stdin = json.loads(result.stdout)
            self.assertEqual(
                {name: env.get(name) for name in self.expected} | {"NO_PROXY": ""}, self.expected | {"NO_PROXY": ""}
            )
            self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost" + no_proxy)
            self.assertFalse(env.get("ANTHROPIC_API_KEY"))
            self.assertNotIn("CLAUDE_CODE_SUBAGENT_MODEL_FORCE", env)
            self.assertEqual(args, ["-p", "--model", "build"])
            self.assertEqual(stdin.replace("\r\n", "\n"), task)

    @unittest.skipUnless(os.name == "nt", "a batch file")
    def test_claude_local_cmd(self) -> None:
        self.check([str(self.bin / "claude-local.cmd")], 7)

    @unittest.skipUnless(SH, "needs sh")
    def test_claude_local_sh_keeps_a_task_of_several_lines_as_one_argument(self) -> None:
        assert SH
        script = (self.bin / "claude-local").as_posix()
        self.check([SH, script], 0)
        result = proc.run([SH, script], env=self.env(no_proxy="corp.example"), timeout=60)  # the Unix spelling
        seen = [value for name, value in json.loads(result.stdout)[0].items() if name.upper() == "NO_PROXY"]
        self.assertEqual(seen, ["127.0.0.1,localhost,corp.example"])
        task = 'one\ntwo "three" %PATH% 한국어'
        result = proc.run([SH, script, "-p", task], env=self.env(), timeout=60)
        self.assertEqual(json.loads(result.stdout)[1], ["-p", task])

    def check_llm(self, argv: list[str]) -> None:
        package = self.home / "package" / "llmswitch"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("")
        (package / "cli.py").write_text(
            "import json, os, sys\ndef main():\n    print(json.dumps([sys.argv, os.environ['PYTHONUTF8']]))\n    return 3\n"
        )
        work = self.home / "work"  # a project whose own json.py must not be picked up
        work.mkdir(exist_ok=True)
        (work / "json.py").write_text("raise SystemExit('wrong json')")
        result = proc.run(
            argv + ["use", "a b"], cwd=work, env={"PYTHONPATH": str(package.parent), "PYTHONUTF8": "0"}, timeout=60
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout), [["llm", "use", "a b"], "1"])

    @unittest.skipUnless(os.name == "nt", "a batch file")
    def test_llm_cmd(self) -> None:
        self.check_llm([str(self.bin / "llm.cmd")])

    @unittest.skipUnless(os.name == "nt", "a batch file")
    def test_llm_cmd_may_delete_itself(self) -> None:
        """`llm restore` removes the batch file that cmd.exe is still running."""
        launcher = self.bin / "llm.cmd"
        package = self.home / "package" / "llmswitch"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "cli.py").write_text("import os, sys\ndef main():\n    os.unlink(sys.argv[1])\n    return 0\n")
        result = proc.run([str(launcher), str(launcher)], env={"PYTHONPATH": str(package.parent)}, timeout=60)
        self.assertFalse(launcher.exists())
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    @unittest.skipUnless(SH, "needs sh")
    def test_llm_sh(self) -> None:
        assert SH
        self.check_llm([SH, (self.bin / "llm").as_posix()])


class TestRoutes(LauncherCase):
    def test_every_address_and_model_name(self) -> None:
        self.assertEqual(claude.routes(self.cfg, self.home), [])
        self.install()
        routes = claude.routes(self.cfg, self.home)
        self.assertEqual([item for item, ok in routes if not ok], [])
        for name in ("claude-local", "claude-local.cmd"):
            for item in ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
                self.assertIn(("%s.%s" % (name, item), True), routes)

    def test_changed_or_missing_address_is_found(self) -> None:
        self.install()
        for name, old, new in (
            ("claude-local", b"http://127.0.0.1:8791/claude", b"https://api.deepinfra.com/anthropic"),
            ("claude-local.cmd", b"ANTHROPIC_BASE_URL", b"SOMETHING_ELSE"),
        ):
            path = self.bin / name
            path.write_bytes(path.read_bytes().replace(old, new))
        routes = claude.routes(self.cfg, self.home)
        self.assertIn(("claude-local.ANTHROPIC_BASE_URL", False), routes)
        self.assertIn(("claude-local.cmd.ANTHROPIC_BASE_URL", False), routes)
        self.assertFalse([item for item, ok in routes if ok])


if __name__ == "__main__":
    unittest.main()
