"""One request to a model of config.toml, straight to its server, with a limit for the money of one run and of the project.

Every paid answer is noted in data/spent.jsonl, so the limit of the project holds over all runs and all programs here.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
from tasks import REPO

from llmswitch.config import load_config
from llmswitch.keys import usable_key
from llmswitch.thinking import apply_openai

PRICES = {"inkling": (0.30, 1.00), "nemotron": (0.15, 0.50), "gemma": (0.07, 0.34)}  # dollars, 1M tokens in and out
LEDGER = Path(__file__).with_name("data") / "spent.jsonl"
PROJECT_LIMIT = 16.0  # dollars for all models and steps together; the user's decision of 2026-12-29
FINAL = (200, 400, 422)  # asking again does not help


def spent_before() -> float:
    lines = LEDGER.read_text(encoding="utf-8").splitlines() if LEDGER.exists() else []
    return sum(json.loads(line)["cost"] for line in lines)


class Models:
    """``max_cost`` holds: a request waits until even its longest answer fits in what is left."""

    def __init__(self, max_cost: float, run: str = "") -> None:
        self._cfg = load_config(REPO / "config.toml")
        self._client = httpx.AsyncClient(limits=httpx.Limits(max_connections=400), timeout=1800)
        self._max_cost = min(max_cost, PROJECT_LIMIT - spent_before())
        self._run = run
        self.spent = 0.0  # dollars of this run
        self._held = 0.0  # the most that the running requests can still cost
        self._change = asyncio.Condition()

    async def ask(
        self, model: str, messages: list[dict[str, Any]], limit: int, tools: list[dict[str, Any]] | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """(message, numbers); the message is None after an error."""
        price = PRICES.get(model, (1.0, 5.0))
        most = (len(str(messages)) / 2.5 * price[0] + limit * price[1]) / 1e6
        async with self._change:
            await self._change.wait_for(lambda: not self._held or self.spent + self._held + most <= self._max_cost)
            if self.spent + most > self._max_cost:
                return None, {"error": "cost limit"}
            self._held += most
        try:
            return await self._ask(model, messages, limit, tools)
        finally:
            async with self._change:
                self._held -= most
                if self._held < 1e-9:
                    self._held = 0.0
                self._change.notify_all()

    async def _ask(
        self, model: str, messages: list[dict[str, Any]], limit: int, tools: list[dict[str, Any]] | None
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        spec = self._cfg.models[model]
        body = {"model": spec.model_id, "messages": messages, "max_tokens": limit}
        body = apply_openai(body | ({"tools": tools} if tools else {}), spec)
        start, status, data = time.monotonic(), None, {}
        for wait in (2, 6, 15, 0):
            try:
                headers = {"Authorization": "Bearer " + usable_key(spec)}
                url = spec.base_url + "/chat/completions"
                if tools:
                    reply = await self._client.post(url, json=body, headers=headers)
                    status, data = reply.status_code, reply.json() if reply.status_code == 200 else {}
                else:
                    status, data = await self._stream(url, body, headers)
            except httpx.HTTPError:
                status = None
            if status in FINAL:
                break
            await asyncio.sleep(wait)
        if status != 200:
            return None, {"error": status or "no connection"}
        usage, choice = data.get("usage") or {}, data["choices"][0]
        price, tokens = (
            PRICES.get(model, (1.0, 5.0)),
            (usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0),
        )
        cost = usage.get("estimated_cost") or (tokens[0] * price[0] + tokens[1] * price[1]) / 1e6
        self.spent += cost
        with LEDGER.open("a", encoding="utf-8", newline="\n") as file:
            row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "run": self._run, "model": model, "in": tokens[0]}
            file.write(json.dumps(row | {"out": tokens[1], "cost": round(cost, 6)}) + "\n")
        numbers = {"in": tokens[0], "out": tokens[1], "cost": cost, "s": time.monotonic() - start}
        end = choice.get("finish_reason")
        return choice["message"], numbers | {"cut": end == "length" if tools else end != "stop", "end": end or "broken"}

    async def _stream(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """The same form as an answer in one piece. An answer of 131,072 tokens takes longer than some servers keep a
        silent connection. One that breaks off is paid for, so it is returned as cut and not asked again."""
        said, thought, usage, end = [], 0, None, None
        whole = body | {"stream": True, "stream_options": {"include_usage": True}}
        try:
            async with self._client.stream("POST", url, json=whole, headers=headers) as reply:
                if reply.status_code != 200:
                    return reply.status_code, {}
                async for line in reply.aiter_lines():
                    if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                        continue
                    chunk = json.loads(line[5:])
                    if chunk.get("error"):
                        end = "broken"
                        break
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        said.append(delta.get("content") or "")
                        thought += len(delta.get("reasoning_content") or delta.get("reasoning") or "")
                        end = choice.get("finish_reason") or end
        except httpx.HTTPError:
            if not said and not thought:
                raise
            end = "broken"
        if not said and not thought and end in (None, "broken"):  # an error in the form of a stream: ask again
            return 502, {}
        text = "".join(said)
        guess = {"prompt_tokens": len(str(body["messages"])) // 3, "completion_tokens": (len(text) + thought) // 3}
        return 200, {"usage": usage or guess, "choices": [{"message": {"content": text}, "finish_reason": end}]}

    async def aclose(self) -> None:
        await self._client.aclose()
