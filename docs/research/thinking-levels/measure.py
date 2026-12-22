"""Measures which thinking levels a model server really obeys. Calls the server of config.toml directly.

Every level is sent the way llmswitch sends it, in both thinking styles. The relay may be off. Calls cost money.

    uv run python docs/research/thinking-levels/measure.py --quick                 # what the server accepts, seconds
    uv run python docs/research/thinking-levels/measure.py --model nemotron        # how much it thinks, minutes
"""

import argparse
import asyncio
import itertools
import math
import random
import re
import statistics
import sys
import time
from dataclasses import dataclass, replace
from typing import Any

import httpx

from llmswitch.config import ModelSpec, default_config_path, load_config
from llmswitch.errors import ConfigError
from llmswitch.keys import KeyProblem, usable_key
from llmswitch.network import open_client
from llmswitch.thinking import apply_openai

# (thinking_style, level). llmswitch cannot be set to minimal, xhigh and max; they show whether it misses anything.
FORMS = [("", "default")]
FORMS += [("effort", level) for level in ("off", "minimal", "low", "medium", "high", "xhigh", "max")]
FORMS += [("template", level) for level in ("off", "medium", "high")]  # low is the same request as high
SHUFFLES = 2000
ANSWER_S = 600


def _trace() -> int:
    a, b = 3, 5
    for i in range(1, 13):
        a, b = (a * 2 + b) % 97, (b + i * a) % 89
        if a > b:
            a, b = b, a
    return a * 100 + b


PROBLEMS = [
    (
        "How many integers n with 1 <= n <= 500 make n*n + n + 1 divisible by 7 or by 13?",
        sum((n * n + n + 1) % 7 == 0 or (n * n + n + 1) % 13 == 0 for n in range(1, 501)),
    ),
    (
        "How many permutations of 1,2,3,4,5,6 have no two neighbouring entries that differ by exactly 1?",
        sum(all(abs(a - b) != 1 for a, b in itertools.pairwise(p)) for p in itertools.permutations(range(1, 7))),
    ),
    (
        "Trace this Python code by hand and give the printed number.\n\na, b = 3, 5\nfor i in range(1, 13):\n"
        "    a, b = (a * 2 + b) % 97, (b + i * a) % 89\n    if a > b:\n        a, b = b, a\nprint(a * 100 + b)",
        _trace(),
    ),
    (
        "In how many ways can 30 cents be paid with coins of 1, 2, 5 and 10 cents (order does not matter)?",
        sum(10 * t + 5 * f + 2 * w <= 30 for t in range(4) for f in range(7) for w in range(16)),
    ),
]


@dataclass
class Answer:
    problem: int
    thought: int  # tokens
    right: bool
    cut: bool
    seconds: float


def label(style: str, level: str) -> str:
    return "%s %s" % (style, level) if style else level


class Server:
    def __init__(self, client: httpx.AsyncClient, spec: ModelSpec, key: str) -> None:
        self._client = client
        self._spec = spec
        self._headers = {"Authorization": "Bearer " + key} if key else {}
        self._slots = asyncio.Semaphore(spec.parallel)

    async def ask(self, form: tuple[str, str], question: str, max_tokens: int) -> tuple[int, dict[str, Any], float]:
        """HTTP status (0 when no answer came), the answer and its seconds. The server's words are never shown."""
        style, level = form
        body = {"messages": [{"role": "user", "content": question}], "max_tokens": max_tokens, "stream": False}
        body = {**self._spec.sampling, **body, "model": self._spec.model_id}
        body = apply_openai(body, replace(self._spec, thinking_style=style or "effort"), level)
        async with self._slots:
            for wait in (2, 5, 0):
                start = time.monotonic()
                try:
                    url = self._spec.base_url + "/chat/completions"
                    reply = await self._client.post(url, json=body, headers=self._headers, timeout=ANSWER_S)
                except httpx.HTTPError:
                    status, data = 0, {}
                else:
                    status, data = reply.status_code, reply.json() if reply.status_code == 200 else {}
                if status and status != 429 and status < 500:
                    break
                await asyncio.sleep(wait)
        return status, data, time.monotonic() - start

    async def solve(self, form: tuple[str, str], problem: int) -> Answer | int:
        question, wanted = PROBLEMS[problem]
        question += "\n\nEnd with a line: ANSWER: <number>"
        status, data, seconds = await self.ask(form, question, self._spec.output)
        if status != 200:
            return status
        choice = data["choices"][0]
        found = re.findall(r"ANSWER:\D{0,12}([\d,]+)", choice["message"].get("content") or "")
        right = bool(found) and found[-1].replace(",", "") == str(wanted)
        return Answer(problem, thought(data), right, choice.get("finish_reason") == "length", seconds)


def thought(data: dict[str, Any]) -> int:
    """The thinking tokens. Servers that do not count them, such as older vLLM: their share of the text."""
    usage = data.get("usage") or {}
    counted = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if counted is not None:
        return counted
    message = data["choices"][0]["message"]
    thinking = len(message.get("reasoning_content") or message.get("reasoning") or "")
    text = len(message.get("content") or "")
    return round((usage.get("completion_tokens") or 0) * thinking / max(1, thinking + text))


async def accepted(server: Server) -> list[tuple[str, str]]:
    """Prints whether each form is taken and how long the model's input gets. Equal lengths hint at equal levels."""
    replies = await asyncio.gather(*(server.ask(form, "What is 17 * 23?", 16) for form in FORMS))
    for form, (status, data, _) in zip(FORMS, replies, strict=True):
        size = (data.get("usage") or {}).get("prompt_tokens")
        result = "받음, 입력 %s토큰" % size if status == 200 else "거절 또는 실패 (HTTP %d)" % status
        print("  %-16s %s" % (label(*form), result))
    return [form for form, (status, _, _) in zip(FORMS, replies, strict=True) if status == 200]


def ratio(one: list[Answer], other: list[Answer]) -> float:
    """How many times as much ``one`` thinks as ``other``, problem by problem, so that hard ones do not decide."""
    logs = []
    for problem in {answer.problem for answer in one} & {answer.problem for answer in other}:
        means = [
            statistics.mean(math.log(a.thought + 1) for a in some if a.problem == problem) for some in (one, other)
        ]
        logs.append(means[0] - means[1])
    return math.exp(statistics.mean(logs)) if logs else math.nan


def chance(one: list[Answer], other: list[Answer]) -> float:
    """How often a difference this large comes up when the two levels are really the same (permutation test)."""
    seen = abs(math.log(ratio(one, other)))
    hits = 0
    for _ in range(SHUFFLES):
        first: list[Answer] = []
        second: list[Answer] = []
        for problem in range(len(PROBLEMS)):
            mixed = [answer for answer in one + other if answer.problem == problem]
            random.shuffle(mixed)
            size = sum(answer.problem == problem for answer in one)
            first += mixed[:size]
            second += mixed[size:]
        hits += abs(math.log(ratio(first, second))) >= seen - 1e-9
    return (hits + 1) / (SHUFFLES + 1)


async def compare(server: Server, forms: list[tuple[str, str]], repeats: int) -> None:
    tasks = {form: [server.solve(form, p) for _ in range(repeats) for p in range(len(PROBLEMS))] for form in forms}
    flat = await asyncio.gather(*(task for some in tasks.values() for task in some))
    results = dict(zip(forms, itertools.batched(flat, repeats * len(PROBLEMS), strict=True), strict=True))
    good = {form: [a for a in some if isinstance(a, Answer)] for form, some in results.items()}
    base = next((form for form in (("effort", "high"), ("template", "high")) if good.get(form)), None)
    print("  %-16s %10s %8s %6s %6s  %s" % ("수준", "추론 토큰", "시간", "정답", "잘림", "high와 비교"))
    for form, some in good.items():
        failed = len(results[form]) - len(some)
        if not some:
            print("  %-16s 답을 받지 못했습니다" % label(*form))
            continue
        verdict = "기준"
        if base and form != base:
            p = chance(some, good[base])
            verdict = "%.2f배, %s (p=%.3f)" % (ratio(some, good[base]), "다름" if p < 0.01 else "구분 안 됨", p)
        print(
            "  %-16s %10d %7.0f초 %3d/%-3d %4d  %s%s"
            % (
                label(*form),
                statistics.median(a.thought for a in some),
                statistics.median(a.seconds for a in some),
                sum(a.right for a in some),
                len(some),
                sum(a.cut for a in some),
                verdict,
                ", 실패 %d건" % failed if failed else "",
            )
        )


async def measure(spec: ModelSpec, key: str, quick: bool, repeats: int) -> None:
    async with open_client(spec.provider) as client:
        server = Server(client, spec, key)
        print(
            "\n== %s (지금 설정: thinking = %s, thinking_style = %s)" % (spec.name, spec.thinking, spec.thinking_style)
        )
        forms = await accepted(server)
        if forms and not quick:
            print("  문제 %d번을 보냅니다." % (len(forms) * repeats * len(PROBLEMS)), flush=True)
            await compare(server, forms, repeats)


async def main() -> None:
    parser = argparse.ArgumentParser(description="모델 서버가 추론 강도를 실제로 따르는지 잽니다. 요금이 듭니다.")
    parser.add_argument("--model", action="append", help="config.toml의 모델 이름. 여러 번 쓸 수 있음. 없으면 모두")
    parser.add_argument("--repeats", type=int, default=4, help="문제마다 되풀이하는 횟수 (기본 4)")
    parser.add_argument("--quick", action="store_true", help="서버가 받는지만 확인")
    args = parser.parse_args()
    try:
        models = load_config(default_config_path()).models
        chosen = [models[name] for name in args.model or models]
        keys = [usable_key(spec) for spec in chosen]
    except KeyError as exc:
        sys.exit("config.toml에 없는 모델입니다: %s" % exc)
    except (ConfigError, KeyProblem) as exc:
        sys.exit(str(exc))
    for spec, key in zip(chosen, keys, strict=True):
        await measure(spec, key, args.quick, args.repeats)


if __name__ == "__main__":
    asyncio.run(main())
