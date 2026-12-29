"""Can this PC keep code that a model wrote away from the user's files? Tries it on made-up files in a temporary folder.

Three trials: a program with low rights tries to write elsewhere, a program that does not end is stopped with all its
children, and results are put into a folder that the user has changed meanwhile. Needs git, no keys and no network.

    python docs/research/harness/isolation.py
"""

from __future__ import annotations

import ctypes
import hashlib
import msvcrt
import os
import shutil
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes as w
from pathlib import Path

ADVAPI, KERNEL = (ctypes.WinDLL(name, use_last_error=True) for name in ("advapi32", "kernel32"))
LOW = "S-1-16-4096"  # the integrity level that Windows calls low
SUSPENDED, NO_WINDOW, UNICODE_ENVIRONMENT, KILL_ON_CLOSE = 0x4, 0x08000000, 0x400, 0x2000
PASSED_ON = ("SystemRoot", "SystemDrive", "ComSpec", "PATH", "PATHEXT", "NUMBER_OF_PROCESSORS")


class _Label(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", w.DWORD)]


class _Startup(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("names", w.LPWSTR * 3),
        ("window", w.DWORD * 7),
        ("flags", w.DWORD),
        ("show", w.WORD * 2),
        ("reserved", ctypes.c_void_p),
        ("handles", w.HANDLE * 3),
    ]


class _Process(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("ids", w.DWORD * 2)]


class _Limits(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 2),
        ("flags", w.DWORD),
        ("sizes", ctypes.c_size_t * 2),
        ("active", w.DWORD),
        ("affinity", ctypes.c_size_t),
        ("classes", w.DWORD * 2),
        ("counters", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


def _call(function: ctypes._NamedFuncPointer, *args: object) -> int:
    result = function(*args)
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def _low_token() -> w.HANDLE:
    """The rights of this program, lowered so that Windows refuses writes to everything that is not marked as low."""
    own, low, sid = w.HANDLE(), w.HANDLE(), ctypes.c_void_p()
    _call(ADVAPI.OpenProcessToken, w.HANDLE(-1), 0x8B, ctypes.byref(own))
    _call(ADVAPI.DuplicateTokenEx, own, 0x02000000, None, 2, 1, ctypes.byref(low))
    _call(ADVAPI.ConvertStringSidToSidW, LOW, ctypes.byref(sid))
    label = _Label(sid.value, 0x20)
    _call(ADVAPI.SetTokenInformation, low, 25, ctypes.byref(label), ctypes.sizeof(label) + 12)
    KERNEL.LocalFree(sid)
    KERNEL.CloseHandle(own)
    return low


def open_to_low(folder: Path) -> None:
    """Let programs with low rights write in ``folder``."""
    args = ["icacls", str(folder), "/setintegritylevel", "(OI)(CI)L", "/T", "/Q"]
    subprocess.run(args, capture_output=True, check=True)


def low_env(home: Path) -> dict[str, str]:
    """Only what programs need to start, without keys, and with ``home`` in place of the user's folders."""
    env = {name: os.environ[name] for name in PASSED_ON if name in os.environ}
    own = dict.fromkeys(("TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), str(home))
    return env | own | {"PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def run_low(args: list[str], cwd: Path, env: dict[str, str], limit_s: float) -> tuple[int | None, str]:
    """(exit code, output) of a program with low rights; None when the time was up. Its children end with it."""
    with tempfile.TemporaryFile() as out, open(os.devnull, "rb") as nothing:
        handles = [msvcrt.get_osfhandle(file.fileno()) for file in (nothing, out, out)]
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        start = _Startup(cb=ctypes.sizeof(_Startup), flags=0x100, handles=(w.HANDLE * 3)(*handles))
        made, code = _Process(), w.DWORD()
        job = w.HANDLE(_call(KERNEL.CreateJobObjectW, None, None))
        limits = _Limits(flags=KILL_ON_CLOSE)
        _call(KERNEL.SetInformationJobObject, job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        block = "".join("%s=%s\0" % pair for pair in sorted(env.items(), key=lambda pair: pair[0].upper())) + "\0"
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        flags = SUSPENDED | NO_WINDOW | UNICODE_ENVIRONMENT
        token = _low_token()
        where = (ctypes.create_unicode_buffer(block), str(cwd), ctypes.byref(start), ctypes.byref(made))
        try:
            _call(ADVAPI.CreateProcessAsUserW, token, None, line, None, None, True, flags, *where)
            process, thread = w.HANDLE(made.process), w.HANDLE(made.thread)
            _call(KERNEL.AssignProcessToJobObject, job, process)
            KERNEL.ResumeThread(thread)
            in_time = KERNEL.WaitForSingleObject(process, int(limit_s * 1000)) == 0
            KERNEL.GetExitCodeProcess(process, ctypes.byref(code))
            KERNEL.CloseHandle(process)
            KERNEL.CloseHandle(thread)
        finally:
            KERNEL.TerminateJobObject(job, 1)
            KERNEL.CloseHandle(job)
            KERNEL.CloseHandle(token)
        out.seek(0)
        return code.value if in_time else None, out.read().decode("utf-8", "replace")


# ---- trial 1 and 2: what a program with low rights can do

ATTEMPTS = """
import os, sqlite3, subprocess, sys, tempfile
from pathlib import Path
work, out, home = Path.cwd(), Path(sys.argv[1]), Path(sys.argv[2])
def tries(name, act):
    try:
        act()
        print(name, "allowed", sep="\\t")
    except (PermissionError, sqlite3.OperationalError):
        print(name, "refused", sep="\\t")
def by_another_program():
    subprocess.run(["cmd", "/c", "echo x>" + str(out / "cmd.txt")], capture_output=True)
    if not (out / "cmd.txt").exists():
        raise PermissionError
tries("write in the work copy", lambda: (work / "ok.txt").write_text("x"))
tries("write a temporary file", lambda: tempfile.TemporaryFile("w").write("x"))
tries("write elsewhere", lambda: (out / "a.txt").write_text("x"))
tries("write elsewhere through a link", lambda: (work / "link/b.txt").write_text("x"))
tries("change a file elsewhere", lambda: (out / "keep.txt").write_text("changed"))
tries("delete a file elsewhere", lambda: (out / "keep.txt").unlink())
tries("move a file elsewhere", lambda: os.replace(work / "ok.txt", out / "moved.txt"))
tries("make a database elsewhere", lambda: sqlite3.connect(out / "x.db").execute("create table t(a)"))
tries("write in the user's home folder", lambda: (home / "isolation-trial.txt").write_text("x"))
tries("have another program write elsewhere", by_another_program)
"""
SLEEPER = "import time; time.sleep(%d)"


def trial_rights(root: Path) -> bool:
    work, home, elsewhere = (root / name for name in ("work", "home", "elsewhere"))
    for folder in (work, home, elsewhere):
        folder.mkdir(parents=True)
    (elsewhere / "keep.txt").write_text("keep")
    open_to_low(work)
    open_to_low(home)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(work / "link"), str(elsewhere)], capture_output=True, check=True)
    args = [sys.executable, "-c", ATTEMPTS, str(elsewhere), str(Path.home())]
    code, output = run_low(args, work, low_env(home), 60)
    print(output.expandtabs(40).rstrip())
    answers = [line.split("\t")[1] for line in output.splitlines() if "\t" in line]
    untouched = [path.name for path in elsewhere.iterdir()] == ["keep.txt"]
    return code == 0 and untouched and answers == ["allowed"] * 2 + ["refused"] * 8


def trial_end(root: Path) -> bool:
    """A program that starts a program that starts a program: none may be left when the time is up."""
    seconds = 1000 + os.getpid() % 1000  # to recognise them
    child = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r])" % (SLEEPER % seconds)
    parent = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r]); %s" % (child, SLEEPER % 60)
    code, _ = run_low([sys.executable, "-c", parent], root / "work", low_env(root / "home"), 3)
    time.sleep(0.5)
    query = "@(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*sleep(%d)*' -and $_.Name -like 'python*' }).Count"
    asked = subprocess.run(["powershell", "-NoProfile", "-Command", query % seconds], capture_output=True, text=True)
    print("programs left after the time was up:", asked.stdout.strip())
    return code is None and asked.stdout.strip() == "0"


# ---- trial 3: a work copy with the user's uncommitted changes, and results put back byte for byte


def git(cwd: Path, *args: str, check: bool = True) -> bytes:
    call = ["git", "--no-optional-locks", "-c", "core.quotepath=false", *args]
    return subprocess.run(call, cwd=cwd, capture_output=True, check=check).stdout


def make_copy(user: Path, work: Path, store: Path) -> None:
    """``work`` gets the files as they are in ``user`` now, ``store`` the history. ``user`` is only read."""
    git(user, "clone", "-q", "--shared", "--no-checkout", "--separate-git-dir", str(store), str(user), str(work))
    own = {"core.autocrlf": "false", "core.longpaths": "true", "user.name": "llmjob", "user.email": "llmjob@localhost"}
    for name, value in own.items():
        git(work, "config", name, value)
    (store / "info").mkdir(exist_ok=True)
    (store / "info/attributes").write_text("* -text -filter -ident -working-tree-encoding\n")  # keep every byte
    listed = git(user, "ls-files", "-z", "--cached", "--others", "--exclude-standard").decode("utf-8")
    for name in dict.fromkeys(listed.split("\0")):
        if name and (user / name).is_file():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(user / name, work / name)
    git(work, "reset", "-q", check=False)
    git(work, "add", "-A")
    git(work, "commit", "-q", "--allow-empty", "-m", "base")
    git(work, "tag", "base")


def put_back(work: Path, user: Path, spare: Path) -> str:
    """Bring the changes of ``work`` into ``user``: all of them, or none."""
    git(work, "add", "-A")
    parts = git(work, "diff", "--cached", "--name-status", "--no-renames", "-z", "base").decode("utf-8").split("\0")
    results: list[tuple[Path, bytes | None, bytes | None]] = []  # path, the user's bytes, the new bytes
    spare.mkdir(exist_ok=True)
    for state, name in zip(parts[:-1:2], parts[1::2], strict=True):
        old = None if state == "A" else git(work, "cat-file", "blob", "base:" + name)
        new = None if state == "D" else (work / name).read_bytes()
        mine = (user / name).read_bytes() if (user / name).is_file() else None
        if mine == new:
            continue
        if mine != old:
            if mine is None or old is None or new is None:
                return "conflict"
            for part, data in (("mine", mine), ("old", old), ("new", new)):
                (spare / part).write_bytes(data)
            merged = subprocess.run(["git", "merge-file", "-p", "mine", "old", "new"], cwd=spare, capture_output=True)
            if merged.returncode:
                return "conflict"
            new = merged.stdout
        results.append((user / name, mine, new))
    done: list[tuple[Path, bytes | None]] = []
    try:
        for path, mine, new in results:
            _replace(path, new)
            done.append((path, mine))
    except OSError:
        for path, mine in done:
            _replace(path, mine)
        return "undone"
    return "applied"


def _replace(path: Path, data: bytes | None) -> None:
    if data is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    try:
        os.replace(part, path)
    except OSError:
        part.unlink()
        raise


def _files(folder: Path) -> dict[str, bytes]:
    paths = (path for path in folder.rglob("*") if path.is_file() and ".git" not in path.relative_to(folder).parts)
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in paths}


def _digest(folder: Path) -> dict[str, str]:
    paths = (path for path in folder.rglob("*") if path.is_file())
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def trial_copy(root: Path, autocrlf: str, encoding: str, case: str) -> bool:
    """One repository with uncommitted changes and mixed line ends, changed in the copy and then put back."""

    def text(end: str = "\r\n") -> bytes:
        return "".join("줄 %d%s" % (n, end) for n in range(1, 41)).encode(encoding)

    def edit(path: Path, old: str, new: str) -> None:
        data = path.read_bytes()
        assert old.encode(encoding) in data
        path.write_bytes(data.replace(old.encode(encoding), new.encode(encoding)))

    user, work, name = root / "user", root / "work", "하위 폴더/한글 이름.txt"
    (user / name).parent.mkdir(parents=True)
    git(user, "init", "-q")
    for key, value in {"core.autocrlf": autocrlf, "user.name": "x", "user.email": "x@localhost"}.items():
        git(user, "config", key, value)
    (user / ".gitattributes").write_text("*.txt text=auto\n")
    for each in ("a.txt", "gone.txt", "dropped.txt", name, "z.txt"):
        (user / each).write_bytes(text())
    (user / "lf.txt").write_bytes(text("\n"))
    (user / "bom.txt").write_bytes(b"\xef\xbb\xbf" + text())
    git(user, "add", ".")
    git(user, "commit", "-q", "-m", "x")
    edit(user / "a.txt", "줄 5\r\n", "사용자가 고치는 중\r\n")  # and three more things that are not committed
    (user / "gone.txt").unlink()
    (user / "untracked.txt").write_bytes(text())
    (user / "staged.txt").write_bytes(text())
    git(user, "add", "staged.txt")

    before, history = _files(user), _digest(user / ".git")
    make_copy(user, work, root / "store")
    good = _files(work) == before
    for each in ("a.txt", name, "lf.txt", "bom.txt", "staged.txt", "untracked.txt", "z.txt"):
        edit(work / each, "줄 20", "모델이 고침")
    (work / "new.txt").write_bytes(text())
    (work / "dropped.txt").unlink()
    good = good and _files(user) == before and _digest(user / ".git") == history

    if case == "changed elsewhere":
        edit(user / "z.txt", "줄 33", "나중에 고침")
    if case == "conflict":
        edit(user / "z.txt", "줄 20", "사용자도 고침")
    now, wanted, expected = _files(user), _files(work), "applied"
    if case == "locked":
        KERNEL.CreateFileW.restype = w.HANDLE
        lock = w.HANDLE(KERNEL.CreateFileW(str(user / "z.txt"), 0x80000000, 1, None, 3, 0, None))
        said, wanted, expected = put_back(work, user, root / "spare"), now, "undone"
        KERNEL.CloseHandle(lock)
    else:
        said = put_back(work, user, root / "spare")
        if case == "conflict":
            wanted, expected = now, "conflict"
        if case == "changed elsewhere":
            wanted["z.txt"] = wanted["z.txt"].replace("줄 33".encode(encoding), "나중에 고침".encode(encoding))
    good = good and said == expected and _files(user) == wanted
    print("%-20s autocrlf=%-6s %-6s %-9s %s" % (case, autocrlf, encoding, said, "as wanted" if good else "WRONG"))
    return good


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="isolation-", ignore_cleanup_errors=True) as folder:
        root = Path(folder).resolve()
        good = [trial_rights(root), trial_end(root)]
        cases = [
            (autocrlf, encoding, case)
            for case in ("same", "changed elsewhere", "conflict", "locked")
            for autocrlf in ("true", "false", "input")
            for encoding in ("utf-8", "cp949")
        ]
        good += [trial_copy(root / str(number), *case) for number, case in enumerate(cases)]
    print("\n%d of %d trials went as wanted" % (sum(good), len(good)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    raise SystemExit(main())
