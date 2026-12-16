"""Running external commands: captured output, a hard timeout, no hanging on input."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path

from llmswitch.contracts import ProcResult

_KILL_WAIT_S = 10  # how long to wait for a killed process to go away
_POLL_S = 0.2  # how often a waiting ``run`` looks for an interrupt or a stop request
_STOP_WAIT_S = 30  # how long ``kill_all`` waits for the commands it stopped to be gone

_registry = threading.Condition()  # guards the two sets below; notified when a command is gone
_busy: set[threading.Thread] = set()  # threads inside ``run`` with a command that may be running
_stopped: weakref.WeakSet[threading.Thread] = weakref.WeakSet()  # threads ``kill_all`` has stopped

# Characters cmd.exe gives no meaning to: an argument made only of these needs no quotes.
_CMD_PLAIN = frozenset(string.ascii_letters + string.digits + "#$*+-./:?@\\_")
# A literal "%" for cmd.exe, which expands %NAME% even inside quotes and has no escape for it:
# "%" followed by an empty substring of the always-set %cd%, so no "%name%" pair is left to expand.
_CMD_PERCENT = "%%cd:~,%"


def tail(text: str, max_chars: int = 4000) -> str:
    """The last ``max_chars`` characters of ``text``, marked when something was cut."""
    if len(text) <= max_chars:
        return text
    return "...(truncated)...\n" + text[len(text) - max_chars :]


class _Job:
    """Windows Job Object holding a command and all it starts; does nothing on other systems.

    ``taskkill /T`` walks live parent links only, so it misses a process whose
    parent has exited. Job membership is inherited and survives that.
    """

    def __init__(self, child: subprocess.Popen) -> None:
        self._api = None
        self._handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            api = ctypes.WinDLL("kernel32")
            api.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            api.CreateJobObjectW.restype = wintypes.HANDLE
            api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            api.OpenProcess.restype = wintypes.HANDLE
            api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            api.AssignProcessToJobObject.restype = wintypes.BOOL
            api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            api.TerminateJobObject.restype = wintypes.BOOL
            api.CloseHandle.argtypes = [wintypes.HANDLE]
            api.CloseHandle.restype = wintypes.BOOL
        except ImportError, OSError, AttributeError:
            return  # no Job Objects here: the timeout falls back to taskkill alone
        job = api.CreateJobObjectW(None, None)
        if not job:
            return
        process = api.OpenProcess(0x0101, False, child.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        joined = bool(process) and bool(api.AssignProcessToJobObject(job, process))
        if process:
            api.CloseHandle(process)
        if not joined:
            api.CloseHandle(job)
            return
        self._api = api
        self._handle = job

    def terminate(self) -> None:
        """Kill every process in the job."""
        if self._handle and self._api is not None:
            self._api.TerminateJobObject(self._handle, 1)

    def close(self) -> None:
        """Release the job; processes still in it keep running."""
        if self._handle and self._api is not None:
            self._api.CloseHandle(self._handle)
            self._handle = None


def _kill_tree(child: subprocess.Popen, job: _Job) -> None:
    """Kill ``child`` and every process it started."""
    if os.name == "nt":
        # taskkill first, while the parent links are alive: it also reaches a process
        # started in the instant before the child joined the job. The job gets the rest.
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(child.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_KILL_WAIT_S,
            )
        except OSError, subprocess.SubprocessError:
            pass
        job.terminate()
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)  # the child leads its own session and group
        except OSError:
            pass
    try:
        child.kill()  # in case the tree kill did not reach the child itself
    except OSError:
        pass
    try:
        child.wait(timeout=_KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


def _must_stop() -> bool:
    """True in a thread that may not run commands (any more).

    Either ``kill_all`` stopped it, or the main thread has ended: the program is leaving and
    nobody will use the result, while Python still waits for this thread before it exits.
    """
    me = threading.current_thread()
    main = threading.main_thread()
    if me is main:
        return False
    # Python joins the threads of a thread pool before it marks the main thread as ended. Until
    # then only this flag of the threading module shows the exit (seen in CPython 3.9 and 3.12
    # to 3.15); without the flag such a thread goes on as it did before.
    leaving = not main.is_alive() or bool(getattr(threading, "_SHUTTING_DOWN", False))
    return leaving or me in _stopped


@contextlib.contextmanager
def _command_slot() -> Generator[None]:
    """Mark this thread as running a command, so ``kill_all`` waits until that command is gone."""
    me = threading.current_thread()
    with _registry:
        if _must_stop():
            raise KeyboardInterrupt
        _busy.add(me)
    try:
        yield
    finally:
        with _registry:
            _busy.discard(me)
            _registry.notify_all()


def kill_all() -> None:
    """Stop the commands that other threads are running, and keep those threads from starting more.

    For the thread that got Ctrl+C while worker threads wait in ``run``. The interrupt reaches
    neither those threads (Python raises it in the main thread only) nor, on POSIX, their commands
    (each runs in a session of its own), so without this they go on until they end or time out.

    Every thread alive now, except the caller and the main thread, is stopped: a ``run`` it is in
    kills its command tree and raises KeyboardInterrupt there, and so does any ``run`` it calls
    later. The caller, the main thread and threads started afterwards run commands as before.
    Returns when the stopped commands are gone, or after ``_STOP_WAIT_S``.
    """
    me = threading.current_thread()
    main = threading.main_thread()
    deadline = time.monotonic() + _STOP_WAIT_S
    with _registry:
        targets = [thread for thread in threading.enumerate() if thread is not me and thread is not main]
        for thread in targets:
            _stopped.add(thread)
        while any(thread in _busy for thread in targets) and time.monotonic() < deadline:
            _registry.wait(_POLL_S)  # in short steps, so that another Ctrl+C is seen here


def _resolve(name: str, env: dict[str, str]) -> str:
    """The file to start for ``name``: an explicit path as given, a bare name looked up on PATH.

    Windows itself only finds ``name.exe``; tools installed as ``.cmd``/``.bat`` shims
    (opencode, omo, hermes, npm) need the lookup. A name that is not found is returned
    unchanged, so starting it reports "command not found".
    """
    if os.path.dirname(name):
        return name
    if os.name == "nt":  # spelled Path there, and names are case-insensitive
        search = next((value for key, value in env.items() if key.upper() == "PATH"), None)
    else:
        search = env.get("PATH")
    found = shutil.which(name, path=search)
    # Absolute: a hit below the current folder must still start when the command gets its own cwd.
    return os.path.abspath(found) if found else name


def _is_batch(path: str) -> bool:
    """True for a file that Windows runs through cmd.exe."""
    # Windows drops dots and spaces at the end of a file name.
    return os.name == "nt" and path.rstrip(". ").lower().endswith((".cmd", ".bat"))


def _cmd_quote(arg: str) -> str:
    """``arg`` written so that cmd.exe passes it to a batch file's ``%*`` unchanged."""
    if arg and not arg.endswith("\\") and _CMD_PLAIN.issuperset(arg):
        return arg  # bare, so a batch file comparing %1 with a word still matches
    parts = []
    slashes = 0  # backslashes directly before the current character
    for ch in arg:
        if ch == '"':
            parts.append("\\" * slashes + '""')  # doubled: the backslashes before a quote, and the quote
        elif ch == "%":
            parts.append(_CMD_PERCENT)
        else:
            parts.append(ch)
        slashes = slashes + 1 if ch == "\\" else 0
    # Inside quotes cmd.exe leaves & | < > ^ ( ) alone; backslashes before the closing quote are doubled.
    return '"' + "".join(parts) + "\\" * slashes + '"'


def _batch_command(script: str, args: Sequence[str]) -> str:
    """The cmd.exe command line that runs batch file ``script`` with exactly ``args``.

    Windows starts a batch file through cmd.exe, which reads the command line its own way:
    with the usual quoting an argument like ``a&b`` or ``%NAME%`` is changed without any error.
    /e:on keeps the substring syntax behind ``_CMD_PERCENT`` working, /v:off keeps ``!`` plain,
    /d skips AutoRun commands. cmd.exe removes the outer pair of quotes itself.
    """
    words = ['"%s"' % script.replace("%", _CMD_PERCENT)] + [_cmd_quote(arg) for arg in args]
    return 'cmd.exe /e:on /v:off /d /c "%s"' % " ".join(words)


def _read(stream) -> str:
    stream.seek(0)
    return stream.read().decode("utf-8", errors="replace").replace("\r\n", "\n")


def child_env(base: Mapping[str, str], *, prefix: str) -> dict[str, str]:
    """A copy of ``base`` without llmswitch's own uv venv, so children resolve their own Python.

    Only a VIRTUAL_ENV equal to ``prefix`` is removed (with VIRTUAL_ENV_PROMPT and the venv's
    bin/Scripts folder on PATH); another venv the user activated is left alone.
    """
    out = dict(base)
    key = _env_key(out, "VIRTUAL_ENV")
    if key is None or _norm_path(out[key]) != _norm_path(prefix):
        return out
    venv = _norm_path(out[key])
    del out[key]
    prompt_key = _env_key(out, "VIRTUAL_ENV_PROMPT")
    if prompt_key is not None:
        del out[prompt_key]
    path_key = _env_key(out, "PATH")
    if path_key is not None:
        bins = {_norm_path(os.path.join(venv, name)) for name in ("bin", "Scripts")}
        parts = [p for p in out[path_key].split(os.pathsep) if _norm_path(p) not in bins]
        out[path_key] = os.pathsep.join(parts)
    return out


def _env_key(env: Mapping[str, str], name: str) -> str | None:
    """The key that holds ``name``: any spelling on Windows, the exact name elsewhere."""
    if os.name == "nt":
        return next((k for k in env if k.upper() == name), None)
    return name if name in env else None


def _norm_path(value: str) -> str:
    return os.path.normcase(os.path.realpath(value)) if value else value


def run(
    cmd: Sequence[str] | str,
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    shell: bool = False,
    input_text: str | None = None,
) -> ProcResult:
    """Run a command until it ends or the timeout kills it; a command that cannot start is reported, not raised.

    An interrupt is raised, after the command and all it started were killed: KeyboardInterrupt
    from Ctrl+C in the main thread, and the same in a worker thread that ``kill_all`` stopped or
    that the main thread left behind when it ended.
    """
    argv = cmd if isinstance(cmd, str) else [str(part) for part in cmd]
    name = argv if isinstance(argv, str) else (argv or [""])[0]
    started = time.monotonic()

    def failed(message: str) -> ProcResult:
        return ProcResult(argv, None, "", "", time.monotonic() - started, error=message)

    if not argv:
        return failed("empty command")
    if cwd is not None:
        try:  # before Python 3.12 is_dir() raises when a parent folder cannot be entered
            usable = Path(cwd).is_dir()
        except OSError as exc:
            return failed("cannot use working directory %s: %s" % (cwd, exc))
        if not usable:
            return failed("working directory does not exist: %s" % cwd)

    merged = child_env(os.environ, prefix=sys.prefix)
    if cwd is not None:
        # MSYS/Git Bash PWD leaks into native children; keep PWD aligned with cwd and drop stale OLDPWD.
        if os.name == "nt":
            for old in [existing for existing in merged if existing.upper() in ("PWD", "OLDPWD")]:
                del merged[old]
        else:
            merged.pop("OLDPWD", None)
        merged["PWD"] = os.path.abspath(str(cwd))
    for key, value in (env or {}).items():
        if os.name == "nt":
            # Windows names are case-insensitive: replace the entry under any spelling, but
            # keep the caller's spelling, which case-sensitive children (Git Bash) look up.
            for old in [k for k in merged if k.upper() == key.upper()]:
                del merged[old]
        merged[key] = value

    command: Sequence[str] | str = argv
    executable = None
    if not shell and not isinstance(argv, str):
        program = _resolve(argv[0], merged)
        command = [program] + argv[1:]
        if _is_batch(program):
            # Started through cmd.exe with our own command line; see _batch_command.
            if not os.path.isfile(program):
                return failed("command not found: %s" % name)
            for number, arg in enumerate(argv[1:], 1):
                if "\n" in arg or "\r" in arg:  # cmd.exe would drop everything after it, silently
                    return failed(
                        "cannot start %s: argument %d has a line break, which a .cmd/.bat file cannot receive"
                        % (name, number)
                    )
            command = _batch_command(program, argv[1:])
            executable = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")

    # Output goes to files, not pipes: a process the command left running would
    # keep a pipe open and block the read long after the command itself ended.
    temp = tempfile.TemporaryFile
    with _command_slot(), temp() as out, temp() as err, temp() as feed:
        stdin = subprocess.DEVNULL
        if input_text is not None:
            # A lone surrogate (broken \ud83d-style escape in model output) becomes "?".
            feed.write(input_text.encode("utf-8", errors="replace"))
            feed.seek(0)
            stdin = feed
        try:
            child = subprocess.Popen(
                command,
                executable=executable,
                cwd=None if cwd is None else str(cwd),
                env=merged,
                shell=shell,
                stdin=stdin,
                stdout=out,
                stderr=err,
                start_new_session=os.name != "nt",
            )
        except FileNotFoundError:
            return failed("command not found: %s" % name)
        except (OSError, ValueError) as exc:
            return failed("cannot start %s: %s" % (name, exc))

        job = _Job(child)
        deadline = None if timeout is None else time.monotonic() + timeout
        timed_out = False
        try:
            # Wait in short steps. Between them a worker thread sees that it was stopped, and on
            # Windows the main thread gets a Ctrl+C that one long wait holds back until its end.
            while True:
                step = _POLL_S if deadline is None else max(0.0, min(_POLL_S, deadline - time.monotonic()))
                try:
                    child.wait(timeout=step)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if _must_stop():
                    raise KeyboardInterrupt
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    _kill_tree(child, job)
                    break
        except BaseException:  # Ctrl+C or kill_all: do not leave the command running behind us
            _kill_tree(child, job)
            raise
        finally:
            job.close()
        return ProcResult(
            argv=argv,
            returncode=None if timed_out else child.returncode,
            stdout=_read(out),
            stderr=_read(err),
            duration_s=time.monotonic() - started,
            timed_out=timed_out,
        )
