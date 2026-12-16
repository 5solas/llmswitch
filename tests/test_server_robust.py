"""Tests for odd moments and odd clients: hang-ups, missing keys, servers that never close, strange names, bursts."""

from __future__ import annotations

import asyncio
import json
import random
import unittest
from collections.abc import MutableMapping
from typing import Any
from unittest import mock

from llmswitch import exchange, health
from llmswitch.dialect import OPENAI
from llmswitch.exchange import Exchange
from tests.fakes.fake_model_server import Call, answer_ok, delta, finish
from tests.server_helpers import KEY_ENV, RelayCase, chat, content_of, wait_until


class TestHangingUp(RelayCase):
    async def hang_up_after(self, body: dict[str, Any], steps: int) -> None:
        """Serve a request without a socket in between; the tool hangs up after that many turns of the event loop."""
        gone = asyncio.Event()
        parts = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]

        async def receive() -> dict[str, Any]:
            if parts:
                return parts.pop()
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            pass

        self.sent += 1
        running = asyncio.create_task(Exchange(self.relay, OPENAI, "omo", {"headers": []}, receive, send).run())
        for _ in range(steps):
            await asyncio.sleep(0)
        gone.set()
        await running

    def leftovers(self) -> list[str]:
        """Requests and busy connections that the pool still holds."""
        pool = self.pool()
        return [repr(c) for c in pool.connections if not c.is_idle()] + [repr(r) for r in pool._requests]

    async def test_nothing_is_left_in_the_connection_pool(self):
        async def answer(call: Call) -> None:
            if not call.body.get("stream"):
                return await answer_ok(call)
            await call.start()
            for _ in range(5):
                await call.event(delta(content="x"))
                await asyncio.sleep(0)
            if call.body.get("seed"):
                await call.closed.wait()
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        for steps in range(90):
            for body in (chat("gemma"), chat("gemma", seed=1), chat("gemma", stream=False)):
                await self.hang_up_after(body, steps)
        with mock.patch.object(exchange, "WHOLE_ANSWER_S", 0.004):  # two reasons to stop at about the same time
            for _ in range(60):
                await self.hang_up_after(chat("gemma", stream=False), random.randrange(60))
        await wait_until(lambda: not self.leftovers(), 3)
        await self.record()

    async def test_real_clients_that_hang_up_at_any_time(self):
        await self.start_relay(parallel=8)
        for _ in range(15):
            requests = [asyncio.create_task(self.post(chat("gemma", stream=n % 2 == 0))) for n in range(16)]
            for request in requests:
                await asyncio.sleep(random.random() * 0.003)
                request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)
        self.sent = 0  # some requests never left
        await wait_until(lambda: self.slots_used() == 0 and not self.relay._running)
        await wait_until(lambda: not self.leftovers(), 3)

    async def test_tool_that_stops_reading_gives_its_slot_back(self):
        self.assertGreaterEqual(exchange.WRITE_S, 300)

        async def answer(call: Call) -> None:
            await call.start()
            while not call.closed.is_set():
                await call.event(delta(content="x" * 100_000))

        self.upstream.answer = answer
        await self.start_relay(parallel=1)
        body = json.dumps(chat("gemma")).encode()
        head = "POST /omo/v1/chat/completions HTTP/1.1\r\nhost: localhost\r\ncontent-type: application/json\r\n"
        with mock.patch.object(exchange, "WRITE_S", 0.3):
            _, writer = await asyncio.open_connection("127.0.0.1", self.client.base_url.port, limit=1000)
            self.addCleanup(writer.close)
            writer.write(head.encode() + b"content-length: %d\r\n\r\n" % len(body) + body)
            self.sent += 1
            record = await self.record()
        self.assertRegex(record["error"], "받아 가지")
        await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 5)


class TestMissingKeys(RelayCase):
    """gemma runs on a server of its own whose key is missing."""

    async def start_relay(self, **values: Any) -> None:
        await super().start_relay(**values)
        text = self.cfg_path.read_text("utf-8")
        server = '[providers.other]\nbase_url = "%s"\napi_key_env = "LLMSWITCH_TEST_UNSET"\n' % self.upstream.base_url
        text = text.replace("[models.gemma]\n", server + '[models.gemma]\nprovider = "other"\n')
        self.cfg_path.write_text(text, encoding="utf-8")

    async def test_fallback_without_a_key_is_skipped(self):
        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                return await call.reply(503, {"error": {"message": "nemotron is down"}})
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        text = self.cfg_path.read_text("utf-8")
        self.cfg_path.write_text(text.replace('["nemotron", "inkling", "gemma"]', '["gemma", "inkling"]'), "utf-8")
        response = await self.post(chat("lead"))
        self.assertEqual((response.status_code, content_of(response.content)), (200, "from inkling"))

    async def test_earlier_error_is_returned_when_nobody_is_left(self):
        async def answer(call: Call) -> None:
            await call.reply(503, {"error": {"message": call.model + " is down"}})

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual((response.status_code, response.json()["error"]["message"]), (503, "inkling is down"))
        record = await self.record()
        self.assertEqual((record["model"], record["status"]), ("inkling", 503))

    async def test_assigned_model_without_a_key_is_explained(self):
        await self.start_relay()
        for name in ("gemma", "quick"):
            with self.subTest(name=name):
                response = await self.post(chat(name))
                self.assertEqual(response.status_code, 401)
                self.assertIn("LLMSWITCH_TEST_UNSET", response.json()["error"]["message"])
                self.assertNotIn(KEY_ENV, response.json()["error"]["message"])
                self.assertEqual((await self.record())["model"], "gemma")
        self.assertEqual(self.upstream.calls, [])


class TestEndOfStream(RelayCase):
    async def test_done_ends_the_answer_although_the_server_stays_connected(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="all"))
            await call.chunk(b"data: [DONE]\n\n")
            await call.closed.wait()

        self.upstream.answer = answer
        await self.start_relay()
        response = await asyncio.wait_for(self.post(chat("gemma")), 2)
        self.assertEqual(content_of(response.content), "all")
        self.assertTrue(response.content.endswith(b"data: [DONE]\n\n"))
        self.assertEqual((await self.record())["error"], "")
        await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 2)

    async def test_connections_are_used_again_after_done(self):
        async def answer(call: Call) -> None:
            await call.start({"connection": "keep-alive"})
            await call.event(delta(content="all"))
            await call.chunk(b"data: [DONE]\n\n")
            await asyncio.sleep(0.02)
            await call.raw(b"0\r\n\r\n")
            await call.closed.wait()  # the next request, or the end of the connection

        self.upstream.answer = answer
        await self.start_relay()
        await self.post(chat("gemma"))
        await wait_until(lambda: [connection.is_idle() for connection in self.pool().connections] == [True], 1)

    async def test_done_before_any_output_moves_on_at_once(self):
        async def answer(call: Call) -> None:
            if call.model != "nemotron":
                return await answer_ok(call)
            await call.start()
            await call.event(delta(role="assistant", content=""))
            await call.chunk(b"data: [DONE]\n\n")
            await call.closed.wait()

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=5)
        response = await asyncio.wait_for(self.post(chat("lead")), 2)
        self.assertEqual(content_of(response.content), "from inkling")

    async def test_stream_that_just_stops_ends_with_an_error(self):
        events = [delta(content='half "finish_reason": "stop"')]

        async def answer(call: Call) -> None:
            await call.start()
            for event in events:
                await call.event(event)
            await call.raw(b"0\r\n\r\n")

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("gemma"))
        last = response.content.split(b"\n\n")[-2]
        self.assertRegex(json.loads(last[6:])["error"]["message"], "끊")
        self.assertRegex((await self.record())["error"], "끊")
        with self.subTest("an answer that was finished is fine without [DONE]"):
            events.append(finish("length"))
            response = await self.post(chat("gemma"))
            self.assertNotIn(b'"error"', response.content)
            self.assertEqual((await self.record())["error"], "")

    async def test_error_does_not_run_into_half_an_event(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="a"))
            await call.chunk(b'data: {"choices": [{"del')
            await call.raw(b"0\r\n\r\n")

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("gemma"))
        last = response.content.split(b"\n\n")[-2]
        self.assertRegex(json.loads(last[6:])["error"]["message"], "끊")


class TestStrangeNames(RelayCase):
    async def test_unknown_names(self):
        await self.start_relay()
        for name in ("\ud800", "gpt-\udfff", "", "x" * 1_000_000, "claude" + "\ud83d" * 5000):
            with self.subTest(name=name[:20]):
                content = json.dumps(chat(name)).encode("ascii")
                self.sent += 1
                headers = {"content-type": "application/json"}
                response = await self.client.post("/omo/v1/chat/completions", content=content, headers=headers)
                self.assertEqual(response.status_code, 404)
                self.assertIn("nemotron", response.json()["error"]["message"])
                self.assertLess(len(response.content), 2000)
                record = await self.record()
                self.assertEqual(record["status"], 404)
                self.assertLessEqual(len(record["requested"]), 100)
                json.dumps(record, ensure_ascii=False).encode("utf-8")

    async def test_long_claude_name_still_has_its_role(self):
        await self.start_relay()
        content = json.dumps(chat("claude-" + "\ud800x" * 200)).encode("ascii")
        self.sent += 1
        headers = {"content-type": "application/json"}
        response = await self.client.post("/omo/v1/chat/completions", content=content, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.record())["role"], "build")


class TestBursts(RelayCase):
    async def test_burst_of_failures_does_not_put_a_model_last(self):
        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                return await call.reply(429, {"error": {"message": "slow down"}})
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        answers = await asyncio.gather(*(self.post(chat("build")) for _ in range(24)))
        self.assertEqual({content_of(response.content) for response in answers}, {"from inkling"})
        self.assertFalse(self.relay.health.cooling("nemotron", asyncio.get_running_loop().time()))
        with mock.patch.object(health, "BURST_S", 0.0):  # as if time passed between the requests
            for _ in range(2):
                await self.post(chat("build"))
        self.upstream.calls.clear()
        await self.post(chat("build"))
        self.assertEqual(self.upstream.models_called(), ["inkling"])


if __name__ == "__main__":
    unittest.main()
