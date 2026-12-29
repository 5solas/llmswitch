"""Claude Code through the relay, with a model server that only knows /chat/completions."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any
from unittest import mock

import httpx

from llmswitch import exchange, relay
from tests.anthropic_helpers import CHAT, MESSAGES, ClaudeCase, answer_messages, ask, error, events_of, text_of
from tests.fakes.fake_model_server import Call, answer_ok, delta, finish, stay_silent
from tests.server_helpers import ANY_ROLE, KEY, wait_until
from tests.translation_helpers import HANGUL_RE, INSTRUCTION, QUESTION, SECOND, completion, system, users


def setUpModule() -> None:
    # Every relay start reads the certificates of the system (40 ms), and none of these tests connects with TLS.
    patcher = mock.patch.object(httpx, "create_ssl_context", return_value=httpx.create_ssl_context())
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


READ = {"name": "Read", "description": "Read a file", "input_schema": {"type": "object"}}
TOO_LONG = "This model's maximum context length is 262144 tokens. However, you requested 270000 tokens."


def call_part(index: int, arguments: str, **names: str) -> dict[str, Any]:
    function = {"arguments": arguments} | ({"name": names["name"]} if "name" in names else {})
    return {"index": index, "function": function} | ({"id": names["id"]} if "id" in names else {})


async def only_chat(call: Call) -> None:
    """A server that has never heard of the Messages API."""
    if call.path != CHAT:
        return await call.reply(404, {"detail": "Not Found"})
    await answer_ok(call)


class TestConvert(ClaudeCase):
    anthropic = "convert"

    async def test_signs_of_life_that_the_tool_does_not_get(self):
        """Comments and empty pieces become no event for Claude Code, but the server is not silent."""

        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="one "))
            for n in range(10):
                await asyncio.sleep(0.1)
                await (call.chunk(b": still alive\n\n") if n % 2 else call.event(delta(content="")))
            await call.event(delta(content="two"))
            await call.event(finish())
            await call.end()

        self.answer = answer
        with mock.patch.object(exchange, "SILENCE_S", 0.4), mock.patch.object(exchange, "KEEPALIVE_S", 0.05):
            await self.start_relay()
            for headers in ({}, {"x-llmswitch-wait-s": "60"}):
                with self.subTest(headers=headers):
                    response = await self.ask(ask("inkling"), headers=headers)
                    self.assertEqual(text_of(response.content), "one two")

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.answer = only_chat

    async def test_what_the_server_gets(self):
        await self.start_relay()
        body = ask("build", max_tokens=32000, thinking={"type": "adaptive"}, output_config={"effort": "low"})
        response = await self.ask({**body, "system": "Be brief.", "tools": [READ]})
        self.assertEqual(response.status_code, 200, response.text)
        (call,) = self.asked
        self.assertEqual((call.path, call.headers["authorization"]), (CHAT, "Bearer " + KEY))
        self.assertNotIn("x-api-key", call.headers)
        function = {"name": "Read", "description": "Read a file", "parameters": {"type": "object"}}
        self.assertEqual(
            call.body,
            {
                "model": "org/nemotron",
                "max_tokens": 1000,
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hello"}],
                "tools": [{"type": "function", "function": function}],
                "reasoning_effort": "high",
            },
        )

    async def test_stream(self):
        await self.start_relay()
        response = await self.ask(ask("lead[1m]"))
        self.assertEqual(response.headers["content-type"], "text/event-stream")
        events = events_of(response.content)
        self.assertEqual(
            [event["type"] for event in events],
            [
                "message_start",
                "content_block_start",
                *["content_block_delta"] * 2,
                "content_block_stop",
                "message_delta",
                "message_stop",
            ],
        )
        self.assertEqual(events[0]["message"]["model"], "lead[1m]")
        self.assertEqual(text_of(response.content), "from nemotron")
        record = await self.record()
        self.assertEqual((record["status"], record["error"], record["out_tokens"]), (200, "", 2))

    async def test_an_answer_cut_at_its_longest_is_recorded(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="half"))
            await call.event(finish("length"))
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        await self.ask(ask("build", max_tokens=32000))
        record = await self.record()
        self.assertEqual((record["cut"], record["limit"]), (True, 1000))

    async def test_two_tools_at_once(self):
        async def answer(call: Call) -> None:
            await call.start()
            first = call_part(0, "", name="Read", id="a"), call_part(1, "", name="Grep", id="b")
            await call.event(delta(tool_calls=list(first)))
            for index, arguments in ((0, '{"path"'), (1, '{"q"'), (0, ': "x"}'), (1, ': "y"}')):
                await call.event(delta(tool_calls=[call_part(index, arguments)]))
            await call.event(finish("tool_calls"))
            await call.end()

        self.answer = answer
        await self.start_relay()
        events = events_of((await self.ask(ask())).content)
        parts: dict[int, list[str]] = {}
        for event in events:
            if event["type"] == "content_block_delta":
                parts.setdefault(event["index"], []).append(event["delta"]["partial_json"])
        self.assertEqual(parts, {0: ['{"path"', ': "x"}'], 1: ['{"q"', ': "y"}']})
        self.assertEqual(events[-2]["delta"]["stop_reason"], "tool_use")

    async def test_question_is_translated_before_it_is_converted(self):
        await self.start_relay()
        use = {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "오류: 파일이 없습니다"}
        messages = [
            {"role": "user", "content": QUESTION},
            {"role": "assistant", "content": [use]},
            {"role": "user", "content": [result, {"type": "text", "text": SECOND}]},
            {"role": "system", "content": "# Environment"},
        ]
        for count in (1, 4):
            await self.ask(ask("nemotron") | {"messages": messages[:count]})
        call = self.asked[-1]
        first, second = users(call)
        self.assertNotRegex(first + second, HANGUL_RE)
        self.assertTrue(second.endswith("\n\n# Environment"))
        self.assertEqual(call.body["messages"][-2]["content"], "오류: 파일이 없습니다")
        self.assertEqual(system(call), INSTRUCTION)
        record = await self.record()
        self.assertEqual(
            (record["input"], record["hangul_left"], record["answer"]), ("translated", False, "not-checked")
        )

    async def test_korean_that_is_left_is_measured_on_the_converted_request(self):
        self.translate = self.translate_badly
        await self.start_relay()
        await self.ask(ask("nemotron", QUESTION))
        record = await self.record()
        self.assertEqual((record["input"], record["hangul_left"]), ("failed", True))

    async def test_whole_answer(self):
        async def answer(call: Call) -> None:
            calls = [{"id": "a", "type": "function", "function": {"name": "Read", "arguments": '{"p": 1}'}}]
            await call.reply(200, completion("ok", tool_calls=calls))

        self.answer = answer
        await self.start_relay()
        message = (await self.ask(ask(stream=False))).json()
        use = {"type": "tool_use", "id": "a", "name": "Read", "input": {"p": 1}}
        self.assertEqual(message["content"], [{"type": "text", "text": "ok"}, use])
        self.assertEqual((message["model"], message["stop_reason"]), ("build", "tool_use"))
        self.assertEqual((await self.record())["out_tokens"], 7)

    async def test_whole_answers_that_are_none_move_on(self):
        broken = [{"id": "a", "function": {"name": "Read", "arguments": '{"p": '}}]
        given_up = completion("half")
        given_up["choices"][0]["finish_reason"] = "abort"
        bodies = ({"error": {"message": "dead", "code": "503"}}, completion("", tool_calls=broken), given_up, b"<html>")

        async def answer(call: Call) -> None:
            await (call.reply(200, body) if call.model == "nemotron" else answer_ok(call))

        self.answer = answer
        await self.start_relay()
        for body in bodies:
            with self.subTest(body=body):
                response = await self.ask(ask(stream=False))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["content"], [{"type": "text", "text": "from inkling"}])
                self.assertEqual([call.model for call in self.asked[-2:]], ["nemotron", "inkling"])

    async def test_streams_without_an_answer_move_on(self):
        async def answer(call: Call) -> None:
            if call.model != "nemotron":
                return await answer_ok(call)
            await call.start()
            await call.event(delta(role="assistant", content=""))
            if data:
                await call.event(data)
            await call.end()

        self.answer = answer
        await self.start_relay()
        for data in ({"error": {"message": "dead", "code": "503"}}, finish("abort")):
            with self.subTest(data=data):
                self.assertEqual(text_of((await self.ask(ask())).content), "from inkling")
                self.assertEqual([call.model for call in self.asked[-2:]], ["nemotron", "inkling"])

    async def test_errors_after_output(self):
        async def cut(call: Call) -> None:
            await asyncio.sleep(0.05)
            call.drop()

        async def stop(call: Call) -> None:
            await call.raw(b"0\r\n\r\n")

        async def abort(call: Call) -> None:
            await call.event(finish("abort"))
            await call.end()

        async def die(call: Call) -> None:
            await call.event({"error": {"message": "engine died", "code": 500}})
            await call.closed.wait()

        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="half"))
            await ending(call)

        self.answer = answer
        await self.start_relay()
        for ending, words in ((cut, "끊겼습니다"), (stop, "끊겼습니다"), (abort, "abort"), (die, "engine died")):
            with self.subTest(ending=ending.__name__):
                async with asyncio.timeout(3):
                    response = await self.ask(ask())
                events = events_of(response.content)
                self.assertEqual(text_of(response.content), "half")
                self.assertEqual(
                    [e["type"] for e in events if e["type"].startswith(("error", "message"))][1:], ["error"]
                )
                self.assertIn(words, events[-1]["error"]["message"])
                self.assertNotEqual((await self.record())["error"], "")
        self.assertEqual({call.model for call in self.asked}, {"nemotron"})

    async def test_done_ends_the_answer_although_the_server_stays_connected(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="hi"))
            await call.chunk(b"data: [DONE]\n\n")
            await call.closed.wait()

        self.answer = answer
        await self.start_relay()
        async with asyncio.timeout(3):
            response = await self.ask(ask())
        self.assertEqual(events_of(response.content)[-1], {"type": "message_stop"})
        self.assertEqual((await self.record())["error"], "")

    async def test_silence_is_filled_with_pings(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="first "))
            await go_on.wait()
            await call.event(delta(content="second"))
            await call.event(finish())
            await call.end()

        self.answer = answer
        await self.start_relay()
        payload = b""
        with mock.patch.object(exchange, "KEEPALIVE_S", 0.02):
            async with asyncio.timeout(3), self.open_stream(ask()) as response:
                async for part in response.aiter_bytes():
                    payload += part
                    if b'"ping"' in payload:
                        go_on.set()  # the silence has been filled; now the rest may come
        self.assertIn({"type": "ping"}, events_of(payload))
        self.assertEqual(text_of(payload), "first second")

    async def test_error_replies(self):
        async def answer(call: Call) -> None:
            await call.reply(status, {"object": "error", "message": words, "code": status})

        self.answer = answer
        await self.start_relay()
        for status, kind, words in ((400, "invalid_request_error", TOO_LONG), (429, "rate_limit_error", "slow down")):
            for stream in (True, False):
                with self.subTest(status=status, stream=stream):
                    response = await self.ask(ask("inkling", stream=stream))
                    self.assertEqual((response.status_code, response.json()), (status, error(kind, words)))

    async def test_malformed_request_is_the_tools_mistake(self):
        await self.start_relay()
        for content in (
            [{"type": "tool_result", "content": "done"}],  # no tool_use_id
            [{"type": "image", "source": {"type": "base64", "media_type": "image/png"}}],
            [{"type": "image", "source": "picture"}],
            [None],
            7,
        ):
            for body in (ask("lead", "x", stream=False), ask("lead", "x")):
                with self.subTest(content=content, stream=body.get("stream")):
                    body["messages"][-1]["content"] = content
                    with self.assertNoLogs("llmswitch", "ERROR"):
                        response = await self.ask(body)
                    self.assertEqual(response.status_code, 400)
                    error = response.json()["error"]
                    self.assertEqual(error["type"], "invalid_request_error")
                    self.assertIn("Messages API", error["message"])
                    self.assertNotIn("relay.log", error["message"])
                    self.assertEqual((await self.record())["status"], 400)
        self.assertEqual(self.upstream.calls, [])

    async def test_count_tokens_is_an_estimate(self):
        await self.start_relay()
        response = await self.count(ask("lead", "x" * 300))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(100 <= response.json()["input_tokens"] <= 105, response.text)
        self.assertEqual(self.asked, [])

    async def test_hanging_up_frees_the_slot(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="half"))
            await call.closed.wait()

        self.answer = answer
        await self.start_relay()
        async with self.open_stream(ask()) as response:
            await anext(response.aiter_bytes())
        await wait_until(lambda: self.slots_used() == 0 and not self.pool().connections)


class TestAuto(ClaudeCase):
    anthropic = "auto"

    async def test_server_with_messages_is_asked_nothing_else(self):
        await self.start_relay()
        for _ in range(2):
            self.assertEqual(text_of((await self.ask(ask())).content), "from nemotron")
        self.assertEqual(self.paths(), [MESSAGES, MESSAGES])

    async def test_server_without_messages_is_remembered(self):
        for status in (404, 405):
            with self.subTest(status=status):

                async def answer(call: Call, status: int = status) -> None:
                    await (answer_ok(call) if call.path == CHAT else call.reply(status, {"detail": "no"}))

                self.answer = answer
                self.asked.clear()
                self.sent = 0
                await self.start_relay()
                response = await self.ask(ask("build", QUESTION))
                self.assertEqual(text_of(response.content), "from nemotron")
                self.assertEqual(self.paths(), [MESSAGES, CHAT, CHAT])
                self.assertEqual({call.body["model"] for call in self.asked}, {"org/nemotron"})
                self.assertNotRegex(users(self.asked[2])[0], HANGUL_RE)
                record = await self.record()
                self.assertEqual((record["error"], record["fallback_from"]), ("", None))
                await self.ask(ask("inkling", stream=False))
                self.assertEqual(self.paths()[3:], [CHAT], "what was found out holds for the whole provider")

    async def test_nothing_else_is_remembered(self):
        async def answer(call: Call) -> None:
            messages, other = statuses
            status = other if call.path == CHAT else messages
            await (answer_messages(call) if status == 200 else call.reply(status, {"detail": "no"}))

        self.answer = answer
        await self.start_relay()
        for statuses, seen, expected in (
            ((404, 404), 404, [MESSAGES, CHAT]),
            ((404, 400), 404, [MESSAGES, CHAT]),
            ((404, 500), 500, [MESSAGES, CHAT]),
            ((400, 200), 400, [MESSAGES]),
            ((500, 200), 500, [MESSAGES]),
        ):
            with self.subTest(statuses=statuses):
                for _ in range(2):
                    self.asked.clear()
                    response = await self.ask(ask("inkling"))
                    self.assertEqual(response.status_code, seen)
                    self.assertEqual(self.paths(), expected)

    @ANY_ROLE
    async def test_overload_during_the_probe_is_not_a_missing_model(self):
        async def answer(call: Call) -> None:
            if call.path != CHAT:
                return await call.reply(404, {"detail": "Not Found"})
            await call.reply(status, {"error": {"message": "busy", "code": status}}, {"retry-after": "7"})

        await self.start_relay()
        for status, kind in ((503, "overloaded_error"), (429, "rate_limit_error")):
            for model, tried in (("lead", 3), ("inkling", 1)):
                for stream in (True, False):
                    with self.subTest(status=status, model=model, stream=stream):
                        self.answer = answer
                        self.asked.clear()
                        response = await self.ask(ask(model, stream=stream))
                        self.assertEqual((response.status_code, response.json()), (status, error(kind, "busy")))
                        self.assertEqual(response.headers["retry-after"], "7")
                        self.assertEqual(self.paths(), [MESSAGES, CHAT] * tried)
                        self.assertIn("%d번" % status, (await self.record())["error"])
        self.answer = only_chat
        self.asked.clear()
        self.assertEqual(text_of((await self.ask(ask("inkling"))).content), "from inkling")
        self.assertEqual(self.paths(), [MESSAGES, CHAT, CHAT], "the overload was not remembered")

    async def test_overload_reported_with_status_200(self):
        async def answer(call: Call) -> None:
            if call.path != CHAT:
                return await call.reply(404, {"detail": "Not Found"})
            await call.reply(200, {"error": {"message": "busy", "code": 503}})

        self.answer = answer
        await self.start_relay()
        response = await self.ask(ask("inkling"))  # 529 is the overload of the Messages API
        self.assertEqual((response.status_code, response.json()), (529, error("overloaded_error", "busy")))

    async def test_connection_lost_during_the_probe(self):
        async def answer(call: Call) -> None:
            if call.path != CHAT:
                return await call.reply(404, {"detail": "Not Found"})
            call.drop()

        self.answer = answer
        await self.start_relay()
        response = await self.ask(ask("inkling"))
        self.assertEqual((response.status_code, response.json()["error"]["type"]), (502, "api_error"))
        self.assertIn("연결", (await self.record())["error"])

    @ANY_ROLE
    async def test_probe_has_the_time_of_a_first_output(self):
        async def answer(call: Call) -> None:
            if call.path == CHAT and call.model != "gemma":
                await call.closed.wait()
            await only_chat(call)

        self.answer = answer
        await self.start_relay(first_output_timeout_s=0.2)
        async with asyncio.timeout(4):
            self.assertEqual(text_of((await self.ask(ask("lead"))).content), "from gemma")
        self.assertEqual((await self.record())["fallback_from"], "nemotron")

    async def test_probe_of_the_last_model_has_the_time_that_is_left(self):
        """Also when it joins the probe of a request with less time."""

        async def answer(call: Call) -> None:
            if call.path == CHAT and not call.body.get("stream"):
                await asyncio.sleep(0.4)
            await only_chat(call)

        self.answer = answer
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=5)
        self.assertEqual(text_of((await self.ask(ask("inkling"))).content), "from inkling")
        self.write_config(first_output_timeout_s=0.1, total_wait_s=5, parallel=23)
        self.relay.messages_support.keep([])
        role = asyncio.create_task(self.ask(ask("lead")))
        await wait_until(lambda: len(self.relay.messages_support._probes) == 1)
        self.assertEqual(text_of((await self.ask(ask("nemotron"))).content), "from nemotron")
        self.assertEqual((await role).status_code, 200)

    async def test_probe_has_the_time_that_the_request_brings(self):
        async def answer(call: Call) -> None:
            if call.path == CHAT and not (call.body.get("stream") or "max_tokens" not in call.body):
                await asyncio.sleep(0.5)
            await only_chat(call)

        self.answer = answer
        with mock.patch.object(relay, "SILENCE_S", 0.2):
            await self.start_relay(total_wait_s=0.2)
            response = await self.ask(ask("inkling"), headers={"x-llmswitch-wait-s": "5"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(text_of(response.content), "from inkling")

    async def test_probe_that_never_ends_names_the_whole_time(self):
        async def answer(call: Call) -> None:
            if call.path == CHAT:
                await call.closed.wait()
            await only_chat(call)

        self.answer = answer
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.7)
        async with asyncio.timeout(4):
            response = await self.ask(ask("inkling"))
        self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "10"))
        self.assertIn("inkling 모델이 0.7초", response.json()["error"]["message"])
        self.assertEqual(self.relay.health._models["inkling"].failures, 1)

    async def test_probe_ends_with_the_time_of_the_request(self):
        async def answer(call: Call) -> None:
            if call.path == CHAT:
                await call.closed.wait()
            await only_chat(call)

        self.answer = answer
        await self.start_relay(total_wait_s=0.3)
        async with asyncio.timeout(4):
            response = await self.ask(ask("lead"))
        self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "10"))
        self.assertIn("0.3초 안에", response.json()["error"]["message"])
        self.assertEqual(self.paths(), [MESSAGES, CHAT])

    async def test_requests_at_the_same_time_share_one_probe(self):
        self.answer = only_chat
        await self.start_relay()
        responses = await asyncio.gather(*(self.ask(ask("build", "question %d" % n)) for n in range(8)))
        self.assertEqual({text_of(response.content) for response in responses}, {"from nemotron"})
        probes = [call for call in self.asked if call.path == CHAT and not call.body.get("stream")]
        self.assertEqual(len(probes), 1)

    @ANY_ROLE
    async def test_a_role_that_moves_does_not_wait_for_the_probe_of_the_old_model(self):
        async def answer(call: Call) -> None:
            if call.path == CHAT and call.model == "inkling":
                return await stay_silent(call)
            await only_chat(call)

        self.answer = answer
        await self.start_relay(first_output_timeout_s=30, total_wait_s=60)
        self.relay.state.set_role("build", "inkling")
        asking = asyncio.create_task(self.ask(ask("build")))
        await wait_until(lambda: CHAT in self.paths())
        self.relay.state.set_role("build", "gemma")
        self.assertEqual(text_of((await asyncio.wait_for(asking, 5)).content), "from gemma")

    @ANY_ROLE
    async def test_a_role_that_moves_during_the_probe_of_a_whole_answer(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.path == CHAT and call.model == "inkling":
                await go_on.wait()
            await only_chat(call)

        self.answer = answer
        await self.start_relay()
        self.relay.state.set_role("build", "inkling")
        asking = asyncio.create_task(self.ask(ask("build", stream=False)))
        await wait_until(lambda: CHAT in self.paths())
        self.relay.state.set_role("build", "gemma")
        await asyncio.sleep(0.05)
        go_on.set()
        self.assertEqual((await asking).json()["content"][-1]["text"], "from gemma")

    async def test_probe_outlives_a_tool_that_hangs_up(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.path == CHAT and not call.body.get("stream"):
                await go_on.wait()
            await only_chat(call)

        self.answer = answer
        await self.start_relay()
        first = asyncio.create_task(self.ask(ask()))
        await wait_until(lambda: CHAT in self.paths())
        second = asyncio.create_task(self.ask(ask()))
        await wait_until(lambda: self.paths().count(MESSAGES) == 2)
        first.cancel()
        await asyncio.wait({first})
        await wait_until(lambda: self.slots_used() == 1)
        go_on.set()
        self.assertEqual(text_of((await second).content), "from nemotron")
        self.assertEqual(self.paths().count(CHAT), 2)

    async def test_changed_provider_settings_forget_it(self):
        self.answer = only_chat
        await self.start_relay()
        await self.ask(ask())
        self.answer = answer_messages
        await self.ask(ask())
        self.assertEqual(self.paths()[-1], CHAT)
        self.anthropic_url = self.upstream.base_url.replace("/v1", "/new/v1")
        self.write_config()
        await self.ask(ask())
        self.assertEqual(self.paths()[-1], "/new/v1/messages")
        self.anthropic_url = ""
        self.write_config(parallel=23)
        await self.ask(ask())
        self.assertEqual(self.paths()[-1], MESSAGES, "also when the old settings come back")

    async def test_other_settings_do_not(self):
        self.answer = only_chat
        await self.start_relay()
        await self.ask(ask())
        self.write_config(parallel=23)
        await self.ask(ask())
        self.assertEqual(self.paths()[-2:], [CHAT, CHAT])

    async def test_native_is_taken_at_its_word(self):
        self.anthropic = "native"
        self.answer = only_chat
        await self.start_relay()
        self.assertEqual((await self.ask(ask("inkling"))).status_code, 404)
        self.assertEqual(self.paths(), [MESSAGES])


if __name__ == "__main__":
    unittest.main()
