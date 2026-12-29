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
        self._probes: dict[tuple[Provider, str], asyncio.Task[Probe]] = {}  # by the id of the model that is asked

    def expected(self, provider: Provider) -> bool:
        """Whether a request should go to /messages, as far as is known."""
        return provider.anthropic == "native" or (provider.anthropic == "auto" and provider not in self._chat_only)

    async def probe(self, spec: ModelSpec, key: str, limit_s: float) -> Probe:
        """After a 404 or 405 from /messages: if /chat/completions works, that address is missing, and not the model.

        Requests that ask this about a model at the same time share one call, which gets ``limit_s`` seconds. Nobody
        waits for the answer about another model, which may be so slow that the user has just left it.
        """
        provider = spec.provider
        if provider.anthropic != "auto":
            return Probe()
        if provider in self._chat_only:
            return Probe(works=True)
        task = self._probes.get((provider, spec.model_id)) or self._start(spec, key, limit_s)
        # Shielded, because the tool that came first may hang up while others wait too.
        return await asyncio.shield(task)

    def keep(self, providers: Iterable[Provider]) -> None:
        """Forget every provider that is not among these, also one whose settings changed."""
        self._chat_only.intersection_update(providers)

    def stop(self) -> None:
        for task in self._probes.values():
            task.cancel()

    def _start(self, spec: ModelSpec, key: str, limit_s: float) -> asyncio.Task[Probe]:
        task = asyncio.create_task(self._ask(spec, key, limit_s))
        self._probes[spec.provider, spec.model_id] = task
        return task

    async def _ask(self, spec: ModelSpec, key: str, limit_s: float) -> Probe:
        headers = {"authorization": "Bearer " + key} if key else {}
        url = spec.provider.base_url + "/chat/completions"
        body = {"model": spec.model_id, **_PROBE}
        only_connect = httpx.Timeout(
            None, connect=self._client.timeout.connect
        )  # limit_s may be longer than the client's
        request = self._client.build_request("POST", url, json=body, headers=headers, timeout=only_connect)
        try:
            async with asyncio.timeout(limit_s):
                response = await network.send(self._client, request)
        except (httpx.HTTPError, OSError) as exc:  # a TimeoutError is an OSError
            return Probe(failure=exc)
        finally:
            del self._probes[spec.provider, spec.model_id]
        works = response.is_success and _has_choices(response)
        if works:
            self._chat_only.add(spec.provider)
        return Probe(works, response)


def _has_choices(response: httpx.Response) -> bool:
    try:
        return bool(response.json().get("choices"))
    except ValueError, AttributeError:
        return False
