"""Values of a check program in the form of the harness rules (chapter 3), on any copy of the source. Nobody is asked.

    uv run python docs/research/harness/look.py            # checks every file in data/examples on the old and the fixed source

A program is text: === PREPARE, then === EXAMPLE n with the keys WHAT, SETUP, EXPR or CALL, WANT, then === END ===.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from isolation import open_to_low, run_low
from tasks import AT_ONCE, TASKS, Task, clean_env, copy_of

EXAMPLES = Path(__file__).with_name("data") / "examples"
STOPPED, NONE = "멈춤", "없음"
LIMIT_S = 20
INSIDE = r"""
import asyncio, contextlib, io, json, os, sys
spec, out = json.load(open(sys.argv[1], encoding="utf-8")), sys.argv[2]
HERE = (None, "", "localhost", "::1", "0.0.0.0", "::")
NEVER = {"subprocess.Popen", "os.system", "os.startfile", "os.exec", "os.spawn", "os.posix_spawn", "_winapi.CreateProcess"}
NEVER |= {"winreg.CreateKey", "winreg.SetValue", "winreg.DeleteKey", "winreg.DeleteValue"}
def is_here(host):
    host = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    return host in HERE or isinstance(host, str) and host.startswith("127.")
def guard(event, args):
    stop = event in NEVER
    stop |= event == "socket.connect" and isinstance(args[1], tuple) and not is_here(args[1][0])
    stop |= event in ("socket.getaddrinfo", "socket.gethostbyname") and not is_here(args[0])
    if stop:
        raise PermissionError("not allowed in a check program: " + event)
if spec["guarded"]:
    sys.addaudithook(guard)
for n in sys.argv[3:]:
    item, space, said = spec["items"][n], {"__name__": "look"}, io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            exec(compile(spec["prepare"], "prepare", "exec"), space)
            exec(compile(item["setup"], "setup", "exec"), space)
            value = eval(item["expr"], space)
            if asyncio.iscoroutine(value):
                value = asyncio.run(value)
        row = {"value": said.getvalue() if item["call"] else repr(value)}
    except BaseException as error:
        row = {"error": type(error).__name__, "text": str(error)[:300]}
    with open(out, "a", encoding="utf-8") as file:
        file.write(json.dumps({"n": n} | row) + "\n")
"""


@dataclass
class Item:
    expr: str
    setup: str = ""
    what: str = ""
    want: str = ""
    call: bool = False


@dataclass
class Program:
    head: dict[str, list[str]]
    prepare: str
    items: dict[str, Item]
    whole: bool  # === END === was there


def parse(text: str) -> Program:
    """Keys start a line; what follows up to the next key belongs to them, so SETUP may have many lines."""
    text = re.sub(r"^```\w*\s*$", "", text.replace("\r\n", "\n"), flags=re.M)
    whole = re.search(r"^=== END ===\s*$", text, re.M)
    text = text[: whole.start()] if whole else text
    parts = re.split(r"^=== (PREPARE|EXAMPLE \d+)[^\n]*\n", text, flags=re.M)
    head = {k: json.loads(v) for k, v in re.findall(r"^([A-Z_]+): (\[.*\])\s*$", parts[0], re.M)}
    prepare, items = "", {}
    for name, body in zip(parts[1::2], parts[2::2], strict=True):
        if name == "PREPARE":
            prepare = body
            continue
        cut = re.split(r"^(WHAT|SETUP|EXPR|CALL|WANT):[ \t]*", body, flags=re.M)
        got = dict(zip(cut[1::2], (part.strip("\n").rstrip() for part in cut[2::2]), strict=True))
        expr = got.get("EXPR") or got.get("CALL") or ""
        if expr:
            fields = (expr, got.get("SETUP", ""), got.get("WHAT", ""), got.get("WANT", ""), "EXPR" not in got)
            items[name.split()[1]] = Item(*fields)
    return Program(head, prepare, items, bool(whole))


def values(where: Path, program: Program, alone: bool = False, guarded: bool = False) -> dict[str, str]:
    """The value of every number as text. ``alone``: a new process for each one, as the harness will do it.

    ``guarded`` is for programs that a model wrote: low rights (isolation.py), no other computer, no other program.
    """
    if not alone:
        return _values(where, program, list(program.items), guarded)
    with ThreadPoolExecutor(max(1, len(program.items))) as pool:  # AT_ONCE limits how many really run
        parts = pool.map(lambda n: _values(where, program, [n], guarded), program.items)
        return {n: value for part in parts for n, value in part.items()}


def _values(where: Path, program: Program, rest: list[str], guarded: bool) -> dict[str, str]:
    """One process for all of ``rest``; after a number that got stuck, another one for those behind it."""
    found: dict[str, str] = {}
    room = where / "home" / ("look-" + uuid.uuid4().hex[:8])
    room.mkdir(parents=True)
    env = clean_env(where, room / "home") | {"TEMP": str(room), "TMP": str(room)}
    spec = {k: {"expr": v.expr, "setup": v.setup, "call": v.call} for k, v in program.items.items()}
    whole = {"prepare": program.prepare, "items": spec, "guarded": guarded}
    (room / "spec.json").write_text(json.dumps(whole), encoding="utf-8")
    (room / "run.py").write_text(INSIDE, encoding="utf-8")
    out = room / "out.jsonl"
    if guarded:
        open_to_low(room)
    while rest:
        command = [sys.executable, "-B", str(room / "run.py"), str(room / "spec.json"), str(out), *rest]
        try:
            with AT_ONCE:
                if guarded:
                    run_low(command, where, env, LIMIT_S)
                else:
                    nothing = subprocess.DEVNULL
                    subprocess.run(command, cwd=where, env=env, stdin=nothing, capture_output=True, timeout=LIMIT_S)
        except subprocess.TimeoutExpired:
            pass
        for line in out.read_text(encoding="utf-8").splitlines() if out.exists() else []:
            row = json.loads(line)
            found[row["n"]] = _text(row, where, program)
        stuck = next((n for n in rest if n not in found), None)
        if stuck:
            found[stuck] = STOPPED
        rest = [n for n in rest if n not in found]
    shutil.rmtree(room, ignore_errors=True)
    return found


def _text(row: dict[str, str], where: Path, program: Program) -> str:
    if "error" in row:
        gone = row["error"] in ("NameError", "AttributeError", "ImportError", "ModuleNotFoundError", "TypeError")
        if gone and any(
            re.search(r"\b%s\b" % re.escape(new.split("(")[0].split(".")[-1]), row["text"])
            for new in program.head.get("NEW", [])
        ):
            return NONE
        return "오류: " + row["error"]
    text = row["value"]
    for form in (str(where), str(where).replace("\\", "\\\\"), where.as_posix()):
        text = re.sub(re.escape(form), "<path>", text, flags=re.I)
    text = re.sub(r"\b20\d{6}-\d{6}\b", "<time>", text)  # in the names of backups
    return re.sub(r"look-[0-9a-f]{8}", "look", text)


def same(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        return repr(ast.literal_eval(a)) == repr(ast.literal_eval(b))
    except ValueError, SyntaxError, TypeError:
        return False


def look_at(name: str) -> str:
    """What the examples of one task give before and after the fix. Every WANT has to be the value of the fix."""
    program = parse((EXAMPLES / (name + ".txt")).read_text(encoding="utf-8"))
    task, lines, bad = Task(name), [], 0
    old, new = copy_of(task.old, "look-old-" + name), copy_of(task.new, "look-new-" + name)
    for where in (old, new):
        clean_env(where)
    with ThreadPoolExecutor(3) as pool:
        now, then, again = pool.map(lambda where: values(where, program, alone=True), (old, new, new))
    for n, item in program.items.items():
        ok = same(then[n], item.want) and then[n] == again[n]
        bad += not ok
        mark = "    " if ok else "BAD "
        lines.append(
            "%s%s. %s | %s\n       now  %s\n       want %s%s"
            % (
                mark,
                n,
                item.what,
                item.expr,
                now[n][:200],
                item.want[:200],
                "" if ok else "\n       fix  " + then[n][:400],
            )
        )
    changed = sum(not same(now[n], program.items[n].want) for n in program.items)
    state = "OK" if not bad and changed and program.whole and 3 <= len(program.items) <= 7 else "NOT OK"
    for where in (old, new):
        shutil.rmtree(where, ignore_errors=True)
    return "%s %s: %d examples, %d change, %s\n%s" % (
        name,
        state,
        len(program.items),
        changed,
        program.head,
        "\n".join(lines),
    )


if __name__ == "__main__":
    names = sys.argv[1:] or [t for t in TASKS if (EXAMPLES / (t + ".txt")).exists()]
    with ThreadPoolExecutor(8) as pool:
        for text in pool.map(look_at, names):
            print(text + "\n")
