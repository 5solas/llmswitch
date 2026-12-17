"""Run the unit tests in parallel: one process per slow module, fast modules joined.

Usage: uv run --frozen python scripts/test-parallel.py [-j N] [module ...]

The seconds of each module are kept in the temp folder; the next run starts the
slowest first and joins the modules that take under a second into a few processes.
"""

import argparse
import ast
import concurrent.futures
import ctypes
import faulthandler
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMES = Path(tempfile.gettempdir()) / "llmswitch-test-times.json"
JOIN_BELOW_S = 1.0  # modules under this share a process; a start costs about 0.2 s
JOIN_GROUP_S = 3.0  # at most this many seconds of tests in one joined process
SPLIT_S = 5.0  # a module this slow runs as one process per TestCase class
HANG_S = 300  # a process that takes longer hangs: show where, and fail
RESULT = re.compile(r"^### ([\w:]+) (\d+) (\d+) (\d+) ([\d.]+) (\d+)$", re.M)

children = []


def kill_tree_with_me():
    """Put this process in a job that ends with it: whoever kills it also kills all it started."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = ctypes.c_void_p
    job = ctypes.c_void_p(k.CreateJobObjectW(None, None))
    info = (ctypes.c_uint32 * 36)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 144 bytes
    info[4] = 0x2000  # LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no BREAKAWAY_OK, so detached relays stay in
    if not k.SetInformationJobObject(job, 9, info, ctypes.sizeof(info)) or not k.AssignProcessToJobObject(
        job, ctypes.c_void_p(k.GetCurrentProcess())
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def child(units):
    """Run the units ("module" or "module:Class") one after the other; one result line each."""
    if os.name == "nt":
        kill_tree_with_me()
    faulthandler.dump_traceback_later(HANG_S, exit=True)
    sys.path.insert(0, str(ROOT))
    ok = True
    for unit in units:
        start = time.monotonic()
        name, _, cls = unit.partition(":")
        suite = unittest.defaultTestLoader.loadTestsFromName("tests." + name)
        total = suite.countTestCases()  # of the whole module, to find a class that no unit ran
        if cls:
            suite = unittest.defaultTestLoader.loadTestsFromName("tests.%s.%s" % (name, cls))
        runner = unittest.TextTestRunner(stream=sys.stdout, warnings=None if sys.warnoptions else "default")
        result = runner.run(suite)
        ok = ok and result.wasSuccessful()
        failures = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
        print(
            "### %s %d %d %d %.2f %d"
            % (unit, result.testsRun, len(result.skipped), failures, time.monotonic() - start, total),
            flush=True,
        )
    return 0 if ok else 1


def run_group(names):
    """Run one process; return (names, output, exit code, {unit: (tests, skipped, failures, seconds, tests of its module)})."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--child", *names]
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        env=dict(os.environ, PYTHONUTF8="1"),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),  # no Ctrl+C
    )
    children.append(proc)
    out = proc.communicate()[0]
    results = {m[1]: (int(m[2]), int(m[3]), int(m[4]), float(m[5]), int(m[6])) for m in RESULT.finditer(out)}
    return names, out, proc.returncode, results


def split(names, times):
    """Replace each slow module by its TestCase classes that have tests, as units "module:Class"."""
    units = []
    for name in names:
        if times.get(name, 0.0) < SPLIT_S:
            units.append(name)
            continue
        tree = ast.parse((ROOT / "tests" / (name + ".py")).read_text(encoding="utf-8"))
        classes = [
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(
                isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test") for f in node.body
            )
        ]
        units += ["%s:%s" % (name, cls) for cls in classes] or [name]
    return units


def plan(units, times):
    """Slow units alone, slowest first; fast ones joined into groups of about JOIN_GROUP_S."""

    def guess(unit):  # a class not timed yet counts as its module; an unknown module is not joined
        return times.get(unit, times.get(unit.partition(":")[0], JOIN_BELOW_S))

    units = sorted(units, key=guess, reverse=True)
    groups, fast, total = [], [], 0.0
    for unit in units:
        seconds = guess(unit)
        if seconds >= JOIN_BELOW_S:
            groups.append([unit])
            continue
        if fast and total + seconds > JOIN_GROUP_S:
            groups.append(fast)
            fast, total = [], 0.0
        fast.append(unit)
        total += seconds
    return groups + [fast] if fast else groups


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", type=int, default=os.process_cpu_count() or 8, help="processes (default: all CPUs)")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("modules", nargs="*", help="module names, e.g. test_proc")
    args = parser.parse_args()
    if args.child:
        return child(args.modules)
    if isinstance(sys.stdout, io.TextIOWrapper):  # the console may not know every character
        sys.stdout.reconfigure(errors="backslashreplace")
    known = sorted(p.stem for p in (ROOT / "tests").glob("test_*.py"))
    names = list(dict.fromkeys(m.removesuffix(".py") for m in args.modules)) or known
    unknown = [m for m in names if m not in known]
    if unknown or args.j < 1:
        parser.error("unknown module: %s" % ", ".join(unknown) if unknown else "-j < 1")
    try:
        times = json.loads(TIMES.read_text())
    except OSError, ValueError:
        times = {}
    start = time.monotonic()
    failed, tests, skipped, counted, totals, spent = [], 0, 0, {}, {}, {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=args.j)
    try:
        for group, out, code, results in pool.map(run_group, plan(split(names, times), times)):
            bad = []
            for unit in group:
                count, skips, fails, seconds, total = results.get(unit, (0, 0, 1, 0.0, 0))
                module = unit.partition(":")[0]
                tests += count
                skipped += skips
                counted[module] = counted.get(module, 0) + count
                totals[module] = max(totals.get(module, 0), total)
                spent[module] = spent.get(module, 0.0) + seconds
                if fails or not total or (module == unit and not count):  # 0 tests is a failure
                    bad.append(unit)
                if total:
                    times[unit] = seconds
            if code and not bad:
                bad = group
            if bad:
                failed += bad
                print("=== FAILED: %s (exit code %d) ===\n%s" % (", ".join(bad), code, out), flush=True)
        pool.shutdown()
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        # Children do not get Ctrl+C; each ends its own job, with the detached
        # fake relays that test_daemon starts.
        for proc in children:
            proc.kill()
        print("interrupted", file=sys.stderr)
        return 130
    for module, total in totals.items():
        if counted[module] != total:  # a class without a test of its own, or a test run twice
            failed.append(module)
            print("=== FAILED: %s ran %d of %d tests ===" % (module, counted[module], total), flush=True)
        times[module] = spent[module]
    try:
        TIMES.write_text(json.dumps(times))
    except OSError:
        pass
    print(
        "modules %d, tests %d, skipped %d, failed %d%s, %.1f s"
        % (
            len(names),
            tests,
            skipped,
            len(failed),
            " (%s)" % ", ".join(failed) if failed else "",
            time.monotonic() - start,
        )
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
