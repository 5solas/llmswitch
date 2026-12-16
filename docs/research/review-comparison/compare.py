"""Asks each model three times to review orders.py through the relay and counts the seeded bugs it finds.

Run with the relay on: uv run python docs/research/review-comparison/compare.py
"""

import asyncio
import json
import re
import statistics
import time
from pathlib import Path

import httpx

CODE = Path(__file__).with_name("orders.py").read_text(encoding="utf-8")
# line range of each seeded bug -> name
SEEDED = {
    "mutable default cache": (10, 12),
    "SQL injection": (16, 18),
    "lock never released": (20, 30),
    "page off by one": (31, 34),
    "division by zero": (36, 38),
    "percent not divided": (41, 45),
    "removing while iterating": (48, 52),
    "recent test reversed": (55, 58),
    "error swallowed": (61, 66),
    "last error never raised": (69, 76),
}
PROMPT = """Review this Python file. Report every real bug. Do not report style, naming, missing type hints or docs.
Answer with a JSON array only: [{"line": <int>, "bug": "<one sentence>"}].

%s"""


async def ask(client, model):
    numbered = "\n".join("%d: %s" % (i, line) for i, line in enumerate(CODE.splitlines(), 1))
    start = time.monotonic()
    answer = await client.post(
        "http://127.0.0.1:8791/omp/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": PROMPT % numbered}], "max_tokens": 16000},
    )
    answer.raise_for_status()
    text = answer.json()["choices"][0]["message"]["content"]
    found = re.search(r"\[.*\]", text, re.DOTALL)
    return time.monotonic() - start, json.loads(found.group(0)) if found else []


async def main():
    async with httpx.AsyncClient(timeout=600, trust_env=False) as client:
        for model in ("nemotron", "gemma", "inkling"):
            runs = await asyncio.gather(*(ask(client, model) for _ in range(3)), return_exceptions=True)
            for number, run in enumerate(runs, 1):
                if isinstance(run, BaseException):
                    print(model, number, "failed:", type(run).__name__, str(run)[:100])
                    continue
                seconds, reports = run
                hit = {n for n, (a, b) in SEEDED.items() for r in reports if a <= int(r["line"]) <= b}
                print(
                    "%s run %d: %.0f s, %d of 10 places, %d reports" % (model, number, seconds, len(hit), len(reports))
                )
                print("   missed:", ", ".join(sorted(set(SEEDED) - hit)) or "-")
                for r in reports:
                    print("   %3s %s" % (r["line"], str(r["bug"])[:170]))
            good = [run[0] for run in runs if not isinstance(run, BaseException)]
            print("==", model, "median seconds:", round(statistics.median(good), 1) if good else "-")


asyncio.run(main())
