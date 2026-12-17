"""Tests for llmswitch.install.proc: running external commands safely."""

from __future__ import annotations

import _thread
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

from llmswitch.contracts import ProcResult
from llmswitch.install import proc

PY = sys.executable
LIGHT = [PY, "-I", "-S"]  # no site, no environment: a start that takes a third of the time
REPO = str(Path(__file__).resolve().parent.parent)  # the folder that holds the llmswitch package

# Parent of a 60 s sleeper: starts it, then sleeps itself. argv[1] is the pid file.
SPAWNER = """\
import subprocess, sys, time
code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
subprocess.Popen([sys.executable, "-I", "-S", "-c", code, sys.argv[1]])
time.sleep(60)
"""

# Like SPAWNER, but the sleeper is started by a launcher that exits at once, so the
# sleeper's parent is already gone when the timeout comes. argv[1] is the pid file.
DETACHER = """\
import subprocess, sys, time
sleeper = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(40)"
launcher = "import subprocess, sys; subprocess.Popen([sys.executable, '-I', '-S', '-c', sys.argv[1], sys.argv[2]])"
subprocess.Popen([sys.executable, "-I", "-S", "-c", launcher, sleeper, sys.argv[1]])
time.sleep(60)
"""

# A program that leaves while a pool thread still waits for a 40 s command, the way a strategy
# does after Ctrl+C: no waiting for the pool, exit code 130. argv[1] is the command's pid file.
LEAVER = """\
import os, sys, time
from concurrent.futures import ThreadPoolExecutor
from llmswitch.install import proc
sleeper = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(40)"
pool = ThreadPoolExecutor(max_workers=1)
pool.submit(proc.run, [sys.executable, "-I", "-S", "-c", sleeper, sys.argv[1]], timeout=60)
deadline = time.monotonic() + 20
while not (os.path.isfile(sys.argv[1]) and os.path.getsize(sys.argv[1])) and time.monotonic() < deadline:
    time.sleep(0.01)
pool.shutdown(wait=False)
print("main-thread-ends", flush=True)
sys.exit(130)
"""

# Prints every variable whose name is LLMM_MIXED_VAR in any spelling, as the child received it.
# os.environ upper-cases names on Windows; nt.environ keeps them as they were passed.
ENV_NAMES = """\
import os
raw = __import__("nt").environ if os.name == "nt" else os.environ
print(sorted("%s=%s" % (k, v) for k, v in raw.items() if k.upper() == "LLMM_MIXED_VAR"))
"""


TOOL = "llmm-shim-tool"


def make_tool(folder: Path) -> Path:
    """Install TOOL in ``folder`` the way npm does: a .cmd shim on Windows, a script elsewhere."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = folder / (TOOL + ".cmd")
        path.write_bytes(b"@echo off\r\necho shim-ran %1\r\n")
    else:
        path = folder / TOOL
        path.write_bytes(b"#!/bin/sh\necho shim-ran $1\n")
        path.chmod(0o755)
    return path


ARGS_TOOL = "llmm-args-tool"

# Prints the arguments it received, as JSON.
SHOW_ARGS = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"

# Writes its pid to the file named by argv[1], then sleeps.
PID_SLEEPER = "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(60)\n"


def make_python_tool(folder: Path, code: str, name: str = ARGS_TOOL) -> Path:
    """Install ``name`` in ``folder`` as npm installs a Node tool: a shim that hands its arguments to a script.

    The shim finds the interpreter through LLMM_TEST_PYTHON (see ``tool_env``) and the script
    next to itself, so its own text is plain ASCII whatever the folders are called.
    """
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (name + ".py")).write_bytes(code.encode("utf-8"))
    if os.name == "nt":
        path = folder / (name + ".cmd")
        path.write_bytes(('@echo off\r\n"%%LLMM_TEST_PYTHON%%" -I -S "%%~dp0%s.py" %%*\r\n' % name).encode("ascii"))
    else:
        path = folder / name
        path.write_bytes(('#!/bin/sh\nexec "$LLMM_TEST_PYTHON" -I -S "$0.py" "$@"\n').encode("ascii"))
        path.chmod(0o755)
    return path


def path_with(folder: Path | str) -> str:
    return str(folder) + os.pathsep + os.environ.get("PATH", "")


def tool_env(folder: Path | str) -> dict[str, str]:
    """The environment that finds and runs a tool made by ``make_python_tool`` in ``folder``."""
    return {"PATH": path_with(folder), "LLMM_TEST_PYTHON": PY}


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for_pid(pid_file: Path, seconds: float = 20.0) -> int:
    """The pid a test process wrote to ``pid_file``; 0 when none appeared in time."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            text = pid_file.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            return int(text)
        if time.monotonic() >= deadline:
            return 0
        time.sleep(0.01)


def wait_gone(pid: int, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.02)
    return not pid_alive(pid)


class GatedClock:
    """``time`` for proc.run whose clock stands still until ``pid_file`` has a pid in it.

    The timeout of a command then begins to count when its grandchild exists, however long the
    processes took to start, so a short limit is as safe as a long one.
    """

    def __init__(self, pid_file: Path) -> None:
        self.pid_file = pid_file
        self.start = time.monotonic()
        self.opened: float | None = None

    def monotonic(self) -> float:
        if self.opened is None:
            try:
                if self.pid_file.read_text(encoding="utf-8").strip():
                    self.opened = time.monotonic()
            except OSError:
                pass
        if self.opened is None:
            return self.start
        return self.start + (time.monotonic() - self.opened)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(holder.name)


class ChildEnvTest(TempDirCase):
    def test_strips_uv_venv(self) -> None:
        for bindir in ("bin", "Scripts"):
            with self.subTest(bindir=bindir):
                prefix = "/work/tool/.venv"
                base = {
                    "VIRTUAL_ENV": prefix,
                    "VIRTUAL_ENV_PROMPT": "x",
                    "PATH": os.pathsep.join([prefix + "/" + bindir, "/usr/bin", "/opt/bin"]),
                    "PYTHONPATH": "/keep",
                }
                out = proc.child_env(base, prefix=prefix)
                self.assertNotIn("VIRTUAL_ENV", out)
                self.assertNotIn("VIRTUAL_ENV_PROMPT", out)
                self.assertEqual(out["PATH"], "/usr/bin" + os.pathsep + "/opt/bin")
                self.assertEqual(out["PYTHONPATH"], "/keep")

    def test_posix_matching_is_case_sensitive(self) -> None:
        base = {"path": "/tmp/x", "PATH": "/v/bin:/usr/bin", "VIRTUAL_ENV": "/v", "virtual_env_prompt": "keep"}
        with mock.patch.object(os, "name", "posix"), mock.patch.object(os, "pathsep", ":"):
            out = proc.child_env(base, prefix="/v")
        self.assertEqual(out["PATH"], "/usr/bin")
        self.assertEqual(out["path"], "/tmp/x")
        self.assertEqual(out["virtual_env_prompt"], "keep")

    def test_symlinked_virtual_env_is_recognised(self) -> None:
        real = self.tmp / "real"
        real.mkdir()
        link = self.tmp / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("cannot create symlinks")
        out = proc.child_env({"VIRTUAL_ENV": str(link)}, prefix=str(real))
        self.assertNotIn("VIRTUAL_ENV", out)

    def test_keeps_foreign_virtual_env(self) -> None:
        base = {"VIRTUAL_ENV": "/other/venv", "PATH": "/other/venv/bin" + os.pathsep + "/usr/bin"}
        self.assertEqual(proc.child_env(base, prefix="/work/tool/.venv"), base)

    def test_child_python_is_not_llmswitch_venv(self) -> None:
        if sys.prefix == sys.base_prefix:
            self.skipTest("not running inside a venv")
        result = proc.run(["python", "-c", "import sys; print(sys.prefix)"], cwd=self.tmp)
        if result.returncode != 0:
            self.skipTest("no python on PATH: %s" % result.error)
        self.assertNotEqual(Path(result.stdout.strip()).resolve(), Path(sys.prefix).resolve())

    def test_uv_project_keeps_cwd(self) -> None:
        uv = shutil.which("uv")
        if uv is None:
            self.skipTest("uv not installed")
        tool_dir = Path(REPO)
        base = [uv, "run", "--project", str(tool_dir), "--frozen"]
        show = "import os, llmswitch; print(os.getcwd())"
        result = proc.run([*base, "python", "-c", show], cwd=self.tmp, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), self.tmp.resolve())


class RunBasicsTest(TempDirCase):
    def test_success_captures_stdout_and_stderr(self) -> None:
        cmd = [*LIGHT, "-c", "import sys; print('out'); print('err', file=sys.stderr)"]
        result = proc.run(cmd)
        self.assertIsInstance(result, ProcResult)
        self.assertEqual(result.stdout, "out\n")
        self.assertEqual(result.stderr, "err\n")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.error, "")
        self.assertEqual(result.argv, cmd)
        self.assertGreater(result.duration_s, 0)

    def test_nonzero_exit_is_not_ok_and_keeps_the_code(self) -> None:
        result = proc.run([*LIGHT, "-c", "import sys; print('partial'); sys.exit(3)"])
        self.assertEqual(result.returncode, 3)
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.stdout, "partial\n")

    def test_missing_executable_returns_error_without_raising(self) -> None:
        result = proc.run(["llmm-no-such-program-xyz", "--version"])
        self.assertIsNone(result.returncode)
        self.assertIn("llmm-no-such-program-xyz", result.error)
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)

    def test_bad_cwd_returns_error_without_raising(self) -> None:
        missing = self.tmp / "no-such-folder"
        result = proc.run([*LIGHT, "-c", "print('hi')"], cwd=missing)
        self.assertIsNone(result.returncode)
        self.assertIn("no-such-folder", result.error)
        self.assertFalse(result.ok)

    def test_unreadable_cwd_returns_error_without_raising(self) -> None:
        # What Path.is_dir() does before Python 3.12 when a parent folder cannot be entered.
        with mock.patch.object(Path, "is_dir", side_effect=PermissionError(13, "Permission denied")):
            result = proc.run([*LIGHT, "-c", "print('hi')"], cwd=self.tmp / "locked" / "work")
        self.assertIsNone(result.returncode)
        self.assertIn("work", result.error)
        self.assertIn("Permission denied", result.error)
        self.assertFalse(result.ok)

    def test_cwd_with_a_nul_byte_returns_error_without_raising(self) -> None:
        # The str is deliberate: a caller may pass a str although the annotation says Path.
        cwds: tuple[Any, ...] = (Path("bad\0folder"), "bad\0folder")
        for cwd in cwds:
            result = proc.run([*LIGHT, "-c", "print('hi')"], cwd=cwd)
            self.assertIsNone(result.returncode)
            self.assertTrue(result.error)
            self.assertFalse(result.ok)

    def test_empty_command_returns_error_without_raising(self) -> None:
        result = proc.run([])
        self.assertIsNone(result.returncode)
        self.assertTrue(result.error)

    def test_cwd_is_honoured(self) -> None:
        result = proc.run([*LIGHT, "-c", "open('marker.txt', 'w').write('x')"], cwd=self.tmp)
        self.assertTrue(result.ok, result)
        self.assertTrue((self.tmp / "marker.txt").is_file())

    def test_cwd_sets_child_pwd_and_clears_oldpwd(self) -> None:
        code = "import os; print(os.environ.get('PWD')); print(os.environ.get('OLDPWD'))"
        with mock.patch.dict(os.environ, {"PWD": "/d/somewhere", "OLDPWD": "/d/previous"}):
            result = proc.run([*LIGHT, "-c", code], cwd=self.tmp)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout.splitlines(), [os.path.abspath(str(self.tmp)), "None"])

    def test_caller_pwd_overrides_cwd_pwd(self) -> None:
        code = "import os; print(os.environ.get('PWD')); print(os.environ.get('OLDPWD'))"
        with mock.patch.dict(os.environ, {"PWD": "/d/somewhere", "OLDPWD": "/d/previous"}):
            result = proc.run([*LIGHT, "-c", code], cwd=self.tmp, env={"PWD": "X"})
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout.splitlines(), ["X", "None"])

    def test_without_cwd_keeps_parent_pwd(self) -> None:
        code = "import os; print(os.environ.get('PWD')); print(os.environ.get('OLDPWD'))"
        with mock.patch.dict(os.environ, {"PWD": "/d/somewhere", "OLDPWD": "/d/previous"}):
            result = proc.run([*LIGHT, "-c", code])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout.splitlines(), ["/d/somewhere", "/d/previous"])

    def test_env_is_added_on_top_of_the_current_environment(self) -> None:
        code = "import os; print(os.environ['LLMM_PARENT_VAR'] + '|' + os.environ['LLMM_EXTRA_VAR'])"
        with mock.patch.dict(os.environ, {"LLMM_PARENT_VAR": "parent", "LLMM_EXTRA_VAR": "old"}):
            result = proc.run([*LIGHT, "-c", code], env={"LLMM_EXTRA_VAR": "new"})
            self.assertEqual(os.environ["LLMM_EXTRA_VAR"], "old")
        self.assertEqual(result.stdout, "parent|new\n")

    def test_env_name_reaches_the_child_spelled_as_given(self) -> None:
        with mock.patch.dict(os.environ, {"LLMM_MIXED_VAR": "old"}):
            result = proc.run([*LIGHT, "-c", ENV_NAMES], env={"llmm_Mixed_Var": "new"})
        self.assertTrue(result.ok, result)
        if os.name == "nt":  # one variable: the caller's spelling replaces the inherited entry
            expected = ["llmm_Mixed_Var=new"]
        else:  # names are case-sensitive: two different variables
            expected = ["LLMM_MIXED_VAR=old", "llmm_Mixed_Var=new"]
        self.assertEqual(result.stdout, "%r\n" % expected)

    def test_env_names_differing_only_in_case_are_sent_once_on_windows(self) -> None:
        with mock.patch.dict(os.environ, {"LLMM_MIXED_VAR": "old"}):
            result = proc.run([*LIGHT, "-c", ENV_NAMES], env={"llmm_mixed_var": "first", "Llmm_Mixed_Var": "last"})
        self.assertTrue(result.ok, result)
        if os.name == "nt":
            expected = ["Llmm_Mixed_Var=last"]
        else:
            expected = ["LLMM_MIXED_VAR=old", "Llmm_Mixed_Var=last", "llmm_mixed_var=first"]
        self.assertEqual(result.stdout, "%r\n" % expected)

    def test_non_utf8_output_does_not_raise(self) -> None:
        code = "import sys; sys.stdout.buffer.write(b'\\xff\\xfeok'); sys.stderr.buffer.write(b'\\xff')"
        result = proc.run([*LIGHT, "-c", code])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "��ok")
        self.assertEqual(result.stderr, "�")

    def test_utf8_output_is_decoded(self) -> None:
        code = "import sys; sys.stdout.buffer.write('\\ud55c\\uae00'.encode('utf-8'))"
        result = proc.run([*LIGHT, "-c", code])
        self.assertEqual(result.stdout, "한글")


class CommandLookupTest(TempDirCase):
    def test_tool_installed_as_a_shim_is_found_by_name(self) -> None:
        make_tool(self.tmp / "bin")
        result = proc.run([TOOL, "one"], env={"PATH": path_with(self.tmp / "bin")})
        self.assertEqual(result.error, "")
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "shim-ran one\n")
        self.assertEqual(result.argv, [TOOL, "one"])

    @unittest.skipUnless(os.name == "nt", "Windows spells the variable Path")
    def test_search_path_is_read_under_any_spelling_on_windows(self) -> None:
        make_tool(self.tmp / "bin")
        result = proc.run([TOOL, "one"], env={"Path": path_with(self.tmp / "bin")})
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "shim-ran one\n")

    def test_tool_found_through_a_relative_folder_starts_in_another_cwd(self) -> None:
        make_tool(self.tmp / "bin")
        (self.tmp / "work").mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(str(self.tmp))
        result = proc.run([TOOL, "one"], cwd=self.tmp / "work", env={"PATH": path_with("bin")})
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "shim-ran one\n")

    def test_explicit_path_is_used_as_given(self) -> None:
        tool = make_tool(self.tmp / "bin")
        env = {"PATH": path_with(self.tmp / "bin")}
        result = proc.run([str(tool), "one"], env=env)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "shim-ran one\n")
        missing = self.tmp / "elsewhere" / TOOL  # the name is on PATH, this path is not a file
        result = proc.run([str(missing), "one"], env=env)
        self.assertIsNone(result.returncode)
        self.assertIn("command not found", result.error)
        self.assertIn("elsewhere", result.error)

    def test_relative_explicit_path_is_not_looked_up(self) -> None:
        tool = make_tool(self.tmp / "bin")
        (self.tmp / "work").mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(str(self.tmp))
        relative = os.path.join("bin", tool.name)
        result = proc.run([relative, "one"])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "shim-ran one\n")
        # The same path from a folder where it does not lead to the tool: it is passed on as it
        # is, not turned into the absolute path of the file found from this process's folder.
        result = proc.run([relative, "one"], cwd=self.tmp / "work")
        self.assertFalse(result.ok, result)
        self.assertNotIn("shim-ran", result.stdout)
        self.assertEqual(result.argv, [relative, "one"])

    def test_missing_explicit_path_to_a_shim_is_command_not_found(self) -> None:
        missing = self.tmp / "elsewhere" / (TOOL + ".cmd")
        result = proc.run([str(missing), "one"])
        self.assertIsNone(result.returncode)
        self.assertIn("command not found", result.error)
        self.assertIn("elsewhere", result.error)

    def test_search_path_name_is_case_sensitive_off_windows(self) -> None:
        # Linux has two different variables here; only PATH is the search path.
        lower = make_tool(self.tmp / "lower")
        upper = make_tool(self.tmp / "upper")
        env = {"path": str(lower.parent), "PATH": str(upper.parent)}
        with mock.patch.object(os, "name", "posix"):
            found = proc._resolve(TOOL, env)
        self.assertEqual(os.path.normcase(found), os.path.normcase(os.path.abspath(str(upper))))

    @unittest.skipIf(os.name == "nt", "Windows has one search path variable under any spelling")
    def test_lower_case_path_variable_is_not_the_search_path(self) -> None:
        make_python_tool(self.tmp / "lower", "print('ran-from-lower')")
        make_python_tool(self.tmp / "upper", "print('ran-from-upper')")
        env = {"path": str(self.tmp / "lower"), "PATH": path_with(self.tmp / "upper"), "LLMM_TEST_PYTHON": PY}
        with mock.patch.dict(os.environ, env, clear=True):  # "path" comes first in the environment
            result = proc.run([ARGS_TOOL])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "ran-from-upper\n")


# Characters cmd.exe gives a meaning to. None of them may change on the way through a shim.
SPECIAL_ARGS = [
    "plain",
    "",
    "two words",
    "print 100%LLMM_SHIM_VAR% done",
    "%LLMM_SHIM_VAR%",
    "%PATH%",
    "50%",
    "%",
    "%%",
    "%1",
    "%*",
    "%~dp0",
    "!LLMM_SHIM_VAR!",
    "x^y",
    "^",
    "a&b",
    "a|b",
    "a<b>c",
    "&&",
    "2>&1",
    'say "hi"',
    '"',
    'a"b&c',
    'a\\"b',
    '\\\\"',
    "trail\\",
    "trail space\\",
    "C:\\dir with space\\",
    "\\",
    "(paren)",
    "a=b",
    "a,b;c",
    "tab\there",
    "--flag=va lue",
    "*.py",
    "~`'{}[]#$@+-/:?_.",
    "한글 인자",
    "a b^c&d|e%f",
]


class ShimArgumentsTest(TempDirCase):
    """A tool installed as a .cmd shim is started by cmd.exe, which reads the command line its own way."""

    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.dict(os.environ, {"LLMM_SHIM_VAR": "expanded"})
        patch.start()
        self.addCleanup(patch.stop)

    def show(self, args: list[str], folder: str = "bin") -> ProcResult:
        make_python_tool(self.tmp / folder, SHOW_ARGS)
        return proc.run([ARGS_TOOL] + args, env=tool_env(self.tmp / folder), timeout=60)

    def show_all(self, jobs: list[tuple[list[str], str]]) -> list[Future[ProcResult]]:
        """The results of ``show`` for every (args, folder), run side by side: each start costs time, not CPU.

        Take each ``result()`` inside its subTest, so that an error names its case.
        """
        for folder in {folder for _, folder in jobs}:
            make_python_tool(self.tmp / folder, SHOW_ARGS)
        with ThreadPoolExecutor(max_workers=8) as pool:
            return [
                pool.submit(proc.run, [ARGS_TOOL] + args, env=tool_env(self.tmp / folder), timeout=60)
                for args, folder in jobs
            ]

    def check_received(self, result: ProcResult, args: list[str]) -> None:
        self.assertEqual(result.error, "")
        self.assertTrue(result.ok, result)
        self.assertEqual(json.loads(result.stdout), args)
        self.assertEqual(result.argv, [ARGS_TOOL] + args)

    def assert_received(self, args: list[str], folder: str = "bin") -> None:
        self.check_received(self.show(args, folder), args)

    def test_special_characters_reach_the_tool_unchanged(self) -> None:
        self.assert_received(SPECIAL_ARGS)

    def test_each_special_argument_alone_reaches_the_tool_unchanged(self) -> None:
        # Alone, the argument is also the end of the command line.
        results = self.show_all([([arg], "bin") for arg in SPECIAL_ARGS])
        for arg, future in zip(SPECIAL_ARGS, results, strict=True):
            with self.subTest(arg=arg):
                self.check_received(future.result(), [arg])

    def test_no_arguments(self) -> None:
        self.assert_received([])

    def test_shim_in_a_folder_with_special_characters(self) -> None:
        folders = ("b in", "p%LLMM_SHIM_VAR%q", "100%", "a&b (x)", "a^b", "a!b", "한글")
        args = ["one", "two words", "%LLMM_SHIM_VAR%"]
        results = self.show_all([(args, folder) for folder in folders])
        for folder, future in zip(folders, results, strict=True):
            with self.subTest(folder=folder):
                self.check_received(future.result(), args)

    def test_multi_line_argument_to_a_program_reaches_it_unchanged(self) -> None:
        script = self.tmp / "show.py"
        script.write_bytes(SHOW_ARGS.encode("utf-8"))
        args = ["Do step one.\nThen do step two.", "a\r\nb"]
        result = proc.run([*LIGHT, str(script)] + args)
        self.assertTrue(result.ok, result)
        self.assertEqual(json.loads(result.stdout), args)

    @unittest.skipUnless(os.name == "nt", "only cmd.exe cuts the command line at a line break")
    def test_line_break_in_an_argument_to_a_shim_is_an_error_not_a_cut(self) -> None:
        texts = ("Do step one.\nThen do step two.", "a\r\nb", "a\rb", "\n")
        results = self.show_all([(["run", "--agent", "llmm-worker", text], "bin") for text in texts])
        for text, future in zip(texts, results, strict=True):
            with self.subTest(text=text):
                result = future.result()
                self.assertIsNone(result.returncode)
                self.assertFalse(result.ok)
                self.assertFalse(result.timed_out)
                self.assertIn(ARGS_TOOL, result.error)
                self.assertIn("argument 4", result.error)
                self.assertIn("line break", result.error)
                self.assertEqual(result.stdout, "")  # the tool was not started with a part of it
                self.assertEqual(result.argv, [ARGS_TOOL, "run", "--agent", "llmm-worker", text])

    @unittest.skipIf(os.name == "nt", "cmd.exe cannot pass a line break on")
    def test_multi_line_argument_to_a_script_tool_reaches_it_unchanged(self) -> None:
        self.assert_received(["Do step one.\nThen do step two.", "a\r\nb"])

    def test_exit_code_of_a_shim_is_kept(self) -> None:
        make_python_tool(self.tmp / "bin", "import sys\nprint('partial')\nsys.exit(7)\n")
        result = proc.run([ARGS_TOOL, "two words"], env=tool_env(self.tmp / "bin"))
        self.assertEqual(result.returncode, 7)
        self.assertFalse(result.ok)
        self.assertEqual(result.stdout, "partial\n")

    def test_shim_reads_input_text(self) -> None:
        make_python_tool(self.tmp / "bin", "import sys\nsys.stdout.write(sys.stdin.read().upper())\n")
        result = proc.run([ARGS_TOOL], env=tool_env(self.tmp / "bin"), input_text="fed in")
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "FED IN")


class StdinTest(TempDirCase):
    def test_child_reading_stdin_returns_promptly(self) -> None:
        code = "import sys; data = sys.stdin.read(); print('read %d' % len(data))"
        started = time.monotonic()
        result = proc.run([*LIGHT, "-c", code], timeout=30)
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(result.timed_out)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "read 0\n")

    def test_input_text_is_delivered(self) -> None:
        code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        text = "first line\n한글 second"
        result = proc.run([*LIGHT, "-c", code], input_text=text, timeout=30)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, text)

    def test_input_text_with_a_lone_surrogate_does_not_raise(self) -> None:
        code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
        result = proc.run([*LIGHT, "-c", code], input_text="a\udc80b", timeout=30)
        self.assertIsInstance(result, ProcResult)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "a?b")


class ShellTest(TempDirCase):
    def test_shell_true_runs_a_command_string(self) -> None:
        result = proc.run("echo llmm-shell-ok", shell=True)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout.strip(), "llmm-shell-ok")
        self.assertEqual(result.argv, "echo llmm-shell-ok")

    def test_shell_true_reports_the_exit_code(self) -> None:
        result = proc.run("exit 4", shell=True)
        self.assertEqual(result.returncode, 4)
        self.assertFalse(result.ok)


class TimeoutTest(TempDirCase):
    def read_pid(self, pid_file: Path) -> int:
        self.assertTrue(pid_file.is_file(), "the grandchild never started")
        return int(pid_file.read_text(encoding="utf-8"))

    def run_timed(self, cmd: Any, pid_file: Path, **kwargs: Any) -> ProcResult:
        """``proc.run`` with a limit that counts from the moment the grandchild wrote its pid."""
        with mock.patch.object(proc, "time", GatedClock(pid_file)):
            return proc.run(cmd, timeout=0.5, **kwargs)

    def test_timeout_keeps_the_output_captured_so_far(self) -> None:
        code = (
            "import sys, time; print('before', flush=True); print('warn', file=sys.stderr, flush=True); time.sleep(60)"
        )
        started = time.monotonic()
        result = proc.run([*LIGHT, "-c", code], timeout=1.0)
        self.assertLess(time.monotonic() - started, 20)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.returncode)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "")
        self.assertEqual(result.stdout, "before\n")
        self.assertEqual(result.stderr, "warn\n")
        self.assertGreaterEqual(result.duration_s, 1.0)

    def test_timeout_kills_the_grandchild_too(self) -> None:
        pid_file = self.tmp / "grandchild.pid"
        started = time.monotonic()
        result = self.run_timed([*LIGHT, "-c", SPAWNER, str(pid_file)], pid_file)
        self.assertLess(time.monotonic() - started, 25)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.returncode)
        pid = self.read_pid(pid_file)
        self.assertTrue(wait_gone(pid), "grandchild %d survived the timeout" % pid)

    def test_timeout_kills_the_tree_of_a_shell_command(self) -> None:
        script = self.tmp / "spawner.py"
        script.write_text(SPAWNER, encoding="utf-8")
        pid_file = self.tmp / "grandchild.pid"
        started = time.monotonic()
        result = self.run_timed('"%s" -I -S "%s" "%s"' % (PY, script, pid_file), pid_file, shell=True)
        self.assertLess(time.monotonic() - started, 25)
        self.assertTrue(result.timed_out)
        pid = self.read_pid(pid_file)
        self.assertTrue(wait_gone(pid), "grandchild %d survived the timeout" % pid)

    def test_timeout_kills_a_descendant_whose_parent_already_exited(self) -> None:
        pid_file = self.tmp / "detached.pid"
        started = time.monotonic()
        result = self.run_timed([*LIGHT, "-c", DETACHER, str(pid_file)], pid_file)
        self.assertLess(time.monotonic() - started, 25)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.returncode)
        pid = self.read_pid(pid_file)
        self.assertTrue(wait_gone(pid), "detached process %d survived the timeout" % pid)

    def test_timeout_kills_a_tool_started_through_a_shim(self) -> None:
        make_python_tool(self.tmp / "bin", PID_SLEEPER)
        pid_file = self.tmp / "tool.pid"
        started = time.monotonic()
        result = self.run_timed([ARGS_TOOL, str(pid_file)], pid_file, env=tool_env(self.tmp / "bin"))
        self.assertLess(time.monotonic() - started, 25)
        self.assertTrue(result.timed_out)
        self.assertIsNone(result.returncode)
        pid = self.read_pid(pid_file)
        self.assertTrue(wait_gone(pid), "tool %d survived the timeout" % pid)

    def test_background_process_holding_the_output_does_not_block(self) -> None:
        # The command itself exits at once; a process it left behind keeps stdout open.
        code = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(20)']); print('started')"
        )
        started = time.monotonic()
        result = proc.run([*LIGHT, "-c", code], timeout=60)
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "started\n")


class StopTest(TempDirCase):
    """Ctrl+C reaches the main thread only; commands that worker threads wait for must end as well."""

    def start_worker(self, pid_file: Path, outcomes: list[object], then: list[str] | None = None) -> threading.Thread:
        """A thread that runs SPAWNER and then, when given, the command ``then``; it records what ``run`` did."""
        commands = [[*LIGHT, "-c", SPAWNER, str(pid_file)]] + ([then] if then else [])

        def work() -> None:
            for cmd in commands:
                try:
                    outcomes.append(proc.run(cmd, timeout=30))
                except KeyboardInterrupt:
                    outcomes.append("interrupted")

        thread = threading.Thread(target=work)
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def test_kill_all_stops_the_commands_other_threads_wait_for(self) -> None:
        pid_files = [self.tmp / "one.pid", self.tmp / "two.pid"]
        outcomes: list[object] = []
        threads = [self.start_worker(pid_file, outcomes) for pid_file in pid_files]
        pids = [wait_for_pid(pid_file) for pid_file in pid_files]
        self.assertTrue(all(pids), "a grandchild never started")
        started = time.monotonic()
        proc.kill_all()
        self.assertLess(time.monotonic() - started, 15)
        for thread in threads:
            thread.join(5)  # the commands are gone when kill_all returns; the threads only have to unwind
            self.assertFalse(thread.is_alive(), "a thread still waits for its command")
        self.assertEqual(outcomes, ["interrupted", "interrupted"])
        for pid in pids:
            self.assertTrue(wait_gone(pid), "grandchild %d survived kill_all" % pid)

    def test_stopped_thread_cannot_start_another_command(self) -> None:
        pid_file = self.tmp / "first.pid"
        marker = self.tmp / "second-ran.txt"
        outcomes: list[object] = []
        thread = self.start_worker(pid_file, outcomes, then=[*LIGHT, "-c", "open(%r, 'w').close()" % str(marker)])
        self.assertTrue(wait_for_pid(pid_file), "the grandchild never started")
        proc.kill_all()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, ["interrupted", "interrupted"])
        self.assertFalse(marker.exists(), "a stopped thread started its next command")

    def test_kill_all_leaves_the_caller_and_later_threads_alone(self) -> None:
        pid_file = self.tmp / "first.pid"
        thread = self.start_worker(pid_file, [])
        self.assertTrue(wait_for_pid(pid_file), "the grandchild never started")
        proc.kill_all()
        thread.join(15)
        # The interrupted thread cleans up with commands of its own (git), and a later run starts new threads.
        result = proc.run([*LIGHT, "-c", "print('caller')"], timeout=30)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "caller\n")
        outcomes: list[object] = []
        later = threading.Thread(target=lambda: outcomes.append(proc.run([*LIGHT, "-c", "print('later')"], timeout=30)))
        later.start()
        later.join(30)
        self.assertEqual([getattr(outcome, "stdout", outcome) for outcome in outcomes], ["later\n"])

    def test_kill_all_with_nothing_running_returns_at_once(self) -> None:
        started = time.monotonic()
        proc.kill_all()
        self.assertLess(time.monotonic() - started, 2)

    def test_command_in_a_pool_thread_ends_when_the_main_thread_ends(self) -> None:
        # What vote and compete leave behind on an interrupt: the pool is shut down without waiting,
        # the command returns "interrupted", and Python then waits for the pool threads to end.
        script = self.tmp / "leaver.py"
        script.write_text(LEAVER, encoding="utf-8")
        pid_file = self.tmp / "sleeper.pid"
        search = os.pathsep.join(part for part in (REPO, os.environ.get("PYTHONPATH", "")) if part)
        result = proc.run([PY, str(script), str(pid_file)], timeout=25, env={"PYTHONPATH": search})
        self.assertFalse(result.timed_out, "the process waited for the command of its pool thread")
        self.assertEqual(result.returncode, 130, result)
        self.assertEqual(result.stdout, "main-thread-ends\n")
        self.assertLess(result.duration_s, 15)
        pid = wait_for_pid(pid_file, 1)
        self.assertTrue(pid, "the sleeper never started")
        self.assertTrue(wait_gone(pid), "sleeper %d outlived the process that started it" % pid)

    @unittest.skipUnless(threading.current_thread() is threading.main_thread(), "needs the main thread")
    @unittest.skipIf(
        os.name == "nt" and sys.version_info < (3, 12),
        "Popen.wait of this Python waits for the command to end when it is interrupted after its time limit",
    )
    def test_interrupt_in_the_waiting_thread_kills_the_command_tree(self) -> None:
        pid_file = self.tmp / "grandchild.pid"
        found: list[int] = []

        def interrupt() -> None:
            found.append(wait_for_pid(pid_file))
            if found[0]:
                _thread.interrupt_main()  # what Ctrl+C does: KeyboardInterrupt in the main thread

        sender = threading.Thread(target=interrupt)
        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            sender.start()
            proc.run([*LIGHT, "-c", SPAWNER, str(pid_file)], timeout=30)
            sender.join()
            time.sleep(1)  # an interrupt sent after run returned is taken here, inside the block
        sender.join()
        self.assertLess(time.monotonic() - started, 25)
        self.assertTrue(found[0], "the grandchild never started")
        self.assertTrue(wait_gone(found[0]), "grandchild %d survived the interrupt" % found[0])

    def test_command_without_a_timeout_runs_to_its_end(self) -> None:
        result = proc.run([*LIGHT, "-c", "import time; time.sleep(0.4); print('done')"])
        self.assertTrue(result.ok, result)
        self.assertEqual(result.stdout, "done\n")
        self.assertGreaterEqual(result.duration_s, 0.4)


class TailTest(unittest.TestCase):
    def test_short_text_is_returned_unchanged(self) -> None:
        self.assertEqual(proc.tail("abc", 10), "abc")
        self.assertEqual(proc.tail("abc", 3), "abc")
        self.assertEqual(proc.tail(""), "")

    def test_long_text_is_cut_and_marked(self) -> None:
        self.assertEqual(proc.tail("x" * 10 + "END", 3), "...(truncated)...\nEND")

    def test_default_limit_is_4000_characters(self) -> None:
        text = "a" * 5000
        self.assertEqual(proc.tail(text), "...(truncated)...\n" + "a" * 4000)
        self.assertEqual(proc.tail("a" * 4000), "a" * 4000)


if __name__ == "__main__":
    unittest.main()
