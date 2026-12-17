"""Run the unit tests in parallel, one process per module tests/test_*.py.

Usage: uv run --frozen python scripts/test-parallel.py [-j N] [module ...]
"""

import argparse
import concurrent.futures
import io
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SLOW_FIRST = ("test_proc", "test_daemon", "test_server", "test_livetest", "test_cli")
RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
SKIPPED = re.compile(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", re.M)

children = []


def run_module(name):
    """Run one module; return (name, ok, tests, skipped, output, exit code)."""
    env = dict(os.environ, PYTHONUTF8="1")
    cmd = [sys.executable, "-m", "unittest", "tests." + name]
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),  # no Ctrl+C
    )
    children.append(proc)
    out = proc.communicate()[0]
    ran = RAN.search(out)
    tests = int(ran.group(1)) if ran else 0
    skipped = SKIPPED.search(out)
    ok = proc.returncode == 0 and tests > 0
    return name, ok, tests, int(skipped.group(1)) if skipped else 0, out, proc.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-j", type=int, default=8, help="processes (default 8)")
    parser.add_argument("modules", nargs="*", help="module names, e.g. test_proc")
    args = parser.parse_args()
    if isinstance(sys.stdout, io.TextIOWrapper):  # the console may not know every character
        sys.stdout.reconfigure(errors="backslashreplace")
    known = sorted(p.stem for p in (ROOT / "tests").glob("test_*.py"))
    names = [m.removesuffix(".py") for m in args.modules] or known
    unknown = [m for m in names if m not in known]
    if unknown or args.j < 1:
        parser.error("unknown module: %s" % ", ".join(unknown) if unknown else "-j < 1")
    names.sort(key=lambda m: SLOW_FIRST.index(m) if m in SLOW_FIRST else len(SLOW_FIRST))
    start = time.monotonic()
    failed, tests, skipped = [], 0, 0
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=args.j)
    try:
        for name, ok, count, skips, out, code in pool.map(run_module, names):
            tests += count
            skipped += skips
            if not ok:
                failed.append(name)
                print("=== FAILED: %s (exit code %d, %d tests) ===\n%s" % (name, code, count, out), flush=True)
        pool.shutdown()
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        # Children do not get Ctrl+C; kill each tree, which includes the detached
        # fake relays that test_daemon starts.
        for proc in children:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        print("interrupted", file=sys.stderr)
        return 130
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
