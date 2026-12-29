"""A relay on a real loopback port in front of a fake model server, for the server tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
import unittest
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import uvicorn
import uvicorn.server

from llmswitch.config import ModelSpec, data_dir, load_config
from llmswitch.relay import Relay
from llmswitch.server import create_app
from llmswitch.state import State
from tests.fakes.fake_model_server import FakeModelServer

SSL_CONTEXT = httpx.create_ssl_context()  # the relay's own client only speaks plain http, so one is enough
KEY_ENV = "LLMSWITCH_TEST_KEY"
KEY = "sk-test-VERYSECRETVALUE"
# For tests that need a third model that may stand in, or have any role.
ANY_ROLE = mock.patch.object(ModelSpec, "may_have", lambda spec, role: True)
NAMES = ["lead", "build", "quick", "review", "compact", "nemotron", "gemma", "inkling"]

CONFIG = """
provider = "fake"
[providers.fake]
base_url = "%(base_url)s"
api_key_env = "%(key_env)s"
[models.nemotron]
model_id = "org/nemotron"
thinking = "high"
output = 1000
translate = true
[models.gemma]
model_id = "org/gemma"
thinking = "off"
output = 1000
[models.inkling]
model_id = "org/inkling"
output = 1000
[presets.inkling]
lead = "inkling"
build = "nemotron"
quick = "gemma"
review = "inkling"
[presets.nemotron]
lead = "nemotron"
build = "nemotron"
quick = "gemma"
review = "inkling"
[routing]
default_preset = "nemotron"
fallback = ["nemotron", "inkling", "gemma"]
first_output_timeout_s = %(first_output_timeout_s)g
total_wait_s = %(total_wait_s)g
[limits]
parallel = %(parallel)d
lead_extra = 2
"""


def chat(model: str, text: str = "hello", *, stream: bool = True, **fields: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": text}], "stream": stream, **fields}


async def wait_until(condition: Callable[[], bool], timeout: float = 5) -> None:
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("condition not met in %g s" % timeout)
        await asyncio.sleep(0.01)


def content_of(payload: bytes) -> str:
    """The answer text of a complete stream."""
    text = ""
    for line in payload.decode("utf-8").splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:]).get("choices", []):
                text += choice.get("delta", {}).get("content") or ""
    return text


class QuickAsyncio:
    """What uvicorn sees as asyncio: its fixed waits of 0.1 s (between looks at "should exit", before it closes
    connections) are 10 ms, so that a relay starts and stops quickly. Everything else is asyncio itself."""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(delay: float) -> None:
        await asyncio.sleep(delay / 10)


class RelayCase(unittest.IsolatedAsyncioTestCase):
    """Starts ``self.upstream``; ``await self.start_relay(...)`` starts the relay in front of it."""

    async def asyncSetUp(self) -> None:
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on, which makes many streams crawl
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # a stopped relay frees its log late
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = {"LLMSWITCH_HOME": str(self.home), KEY_ENV: KEY}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.upstream = FakeModelServer()
        await self.upstream.start()
        self.addAsyncCleanup(self.upstream.stop)
        self.cfg_path = self.home / "config.toml"
        self.sent = 0

    def write_config(self, **values: Any) -> None:
        defaults = {
            "base_url": self.upstream.base_url,
            "key_env": KEY_ENV,
            "first_output_timeout_s": 5,
            "total_wait_s": 10,
            "parallel": 24,
        }
        self.cfg_path.write_text(CONFIG % {**defaults, **values}, encoding="utf-8")

    async def start_relay(self, **values: Any) -> None:
        self.write_config(**values)
        state = State.load(data_dir() / "state.json", load_config(self.cfg_path))
        with mock.patch.object(httpx, "create_ssl_context", lambda *args, **kwargs: SSL_CONTEXT):
            app = create_app(self.cfg_path, state)
        self.relay: Relay = app.state.relay
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", access_log=False)
        config.timeout_graceful_shutdown = 0.3  # ty: ignore[invalid-assignment]
        patcher = mock.patch.object(uvicorn.server, "asyncio", QuickAsyncio())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = uvicorn.Server(config)
        self.serving = asyncio.create_task(self.server.serve())
        self.addAsyncCleanup(self.stop_relay)
        await wait_until(lambda: self.server.started)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        limits = httpx.Limits(max_connections=None)
        self.client = httpx.AsyncClient(
            base_url="http://127.0.0.1:%d" % port, trust_env=False, timeout=30, limits=limits, verify=False
        )

    async def stop_relay(self) -> None:
        await self.client.aclose()
        self.server.should_exit = True
        await self.serving

    async def post(self, body: Any, tool: str = "omo", **kwargs: Any) -> httpx.Response:
        self.sent += 1
        return await self.client.post("/%s/v1/chat/completions" % tool, json=body, **kwargs)

    @contextlib.asynccontextmanager
    async def open(self, body: dict[str, Any], tool: str = "omo") -> AsyncGenerator[httpx.Response]:
        self.sent += 1
        async with self.client.stream("POST", "/%s/v1/chat/completions" % tool, json=body) as response:
            yield response

    async def record(self) -> dict[str, Any]:
        """The newest record, once the relay is done with every request sent through post() and open()."""
        await wait_until(lambda: len(self.relay.records.recent(500)) >= self.sent)
        self.assertEqual(self.slots_used(), 0)
        return self.relay.records.recent(1)[0]

    def pool(self) -> Any:
        """httpx's own connection pool of the relay."""
        transport: Any = self.relay.client._transport
        return transport._pool

    def slots_used(self) -> int:
        return sum(model["running"] + model["waiting"] for model in self.relay.limiter.snapshot().values())
