"""Finds out which providers know /chat/completions but not /messages (anthropic = "auto" in config.toml)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

import httpx

from llmswitch import network
from llmswitch.config import ModelSpec, Provider

PROBE_S = 30.0
_PROBE = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 16, "stream": False}


class MessagesSupport:
    """Use from one event loop only.

    A request of the tool is itself the test of /messages, so a server that knows it is never asked anything extra.
    Only a server without it is remembered. Any other failure may be gone with the next request.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._chat_only: set[Provider] = set()
        self._probes: dict[Provider, tuple[str, asyncio.Task[bool]]] = {}  # with the id of the model that is asked

    def expected(self, provider: Provider) -> bool:
        """Whether a request should go to /messages, as far as is known."""
        return provider.anthropic == "native" or (provider.anthropic == "auto" and provider not in self._chat_only)

    async def is_missing(self, spec: ModelSpec, key: str) -> bool:
        """After a 404 or 405 from /messages: whether that address is missing, and not the model.

        Requests that ask this at the same time share one call to the server.
        """
        provider = spec.provider
        if provider.anthropic != "auto":
            return False
        while provider not in self._chat_only:
            model_id, probe = self._probes.get(provider) or self._start(spec, key)
            # Shielded, because the tool that came first may hang up while others wait too.
            if not await asyncio.shield(probe) and model_id == spec.model_id:
                return False
        return True

    def keep(self, providers: Iterable[Provider]) -> None:
        """Forget every provider that is not among these, also one whose settings changed."""
        self._chat_only.intersection_update(providers)

    def stop(self) -> None:
        for _, probe in self._probes.values():
            probe.cancel()

    def _start(self, spec: ModelSpec, key: str) -> tuple[str, asyncio.Task[bool]]:
        entry = (spec.model_id, asyncio.create_task(self._probe(spec, key)))
        self._probes[spec.provider] = entry
        return entry

    async def _probe(self, spec: ModelSpec, key: str) -> bool:
        headers = {"authorization": "Bearer " + key} if key else {}
        url = spec.provider.base_url + "/chat/completions"
        request = self._client.build_request("POST", url, json={"model": spec.model_id, **_PROBE}, headers=headers)
        try:
            async with asyncio.timeout(PROBE_S):
                response = await network.send(self._client, request)
            works = response.is_success and bool(response.json().get("choices"))
        except httpx.HTTPError, OSError, ValueError, AttributeError:  # a TimeoutError is an OSError
            works = False
        finally:
            del self._probes[spec.provider]
        if works:
            self._chat_only.add(spec.provider)
        return works
