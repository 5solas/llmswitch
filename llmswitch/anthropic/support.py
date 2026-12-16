"""Finds out which providers know /chat/completions but not /messages (anthropic = "auto" in config.toml)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass

import httpx

from llmswitch import network
from llmswitch.config import ModelSpec, Provider

_PROBE = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16, "stream": False}


@dataclass(frozen=True)
class Probe:
    """What /chat/completions did with a small question. All empty when it was not asked."""

    works: bool = False
    response: httpx.Response | None = None
    failure: Exception | None = None  # a TimeoutError, or why there was no connection


class MessagesSupport:
    """Use from one event loop only.

    A request of the tool is itself the test of /messages, so a server that knows it is never asked anything extra.
    Only a server without it is remembered. Any other failure may be gone with the next request.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._chat_only: set[Provider] = set()
        self._probes: dict[Provider, tuple[str, asyncio.Task[Probe]]] = {}  # with the id of the model that is asked

    def expected(self, provider: Provider) -> bool:
        """Whether a request should go to /messages, as far as is known."""
        return provider.anthropic == "native" or (provider.anthropic == "auto" and provider not in self._chat_only)

    async def probe(self, spec: ModelSpec, key: str, limit_s: float) -> Probe:
        """After a 404 or 405 from /messages: if /chat/completions works, that address is missing, and not the model.

        Requests that ask this at the same time share one call to the server, which gets ``limit_s`` seconds.
        """
        provider = spec.provider
        if provider.anthropic != "auto":
            return Probe()
        while provider not in self._chat_only:
            model_id, task = self._probes.get(provider) or self._start(spec, key, limit_s)
            # Shielded, because the tool that came first may hang up while others wait too.
            probe = await asyncio.shield(task)
            if model_id == spec.model_id:
                return probe
        return Probe(works=True)

    def keep(self, providers: Iterable[Provider]) -> None:
        """Forget every provider that is not among these, also one whose settings changed."""
        self._chat_only.intersection_update(providers)

    def stop(self) -> None:
        for _, task in self._probes.values():
            task.cancel()

    def _start(self, spec: ModelSpec, key: str, limit_s: float) -> tuple[str, asyncio.Task[Probe]]:
        entry = (spec.model_id, asyncio.create_task(self._ask(spec, key, limit_s)))
        self._probes[spec.provider] = entry
        return entry

    async def _ask(self, spec: ModelSpec, key: str, limit_s: float) -> Probe:
        headers = {"authorization": "Bearer " + key} if key else {}
        url = spec.provider.base_url + "/chat/completions"
        request = self._client.build_request("POST", url, json={"model": spec.model_id, **_PROBE}, headers=headers)
        try:
            async with asyncio.timeout(limit_s):
                response = await network.send(self._client, request)
        except (httpx.HTTPError, OSError) as exc:  # a TimeoutError is an OSError
            return Probe(failure=exc)
        finally:
            del self._probes[spec.provider]
        works = response.is_success and _has_choices(response)
        if works:
            self._chat_only.add(spec.provider)
        return Probe(works, response)


def _has_choices(response: httpx.Response) -> bool:
    try:
        return bool(response.json().get("choices"))
    except ValueError, AttributeError:
        return False
