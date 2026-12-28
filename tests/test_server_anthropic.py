"""Claude Code through the relay, with a model server that speaks the Messages API."""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any
from unittest import mock

import httpx

from llmswitch import exchange
from tests.anthropic_helpers import (
    MESSAGES,
    ClaudeCase,
    answer_messages,
    ask,
    block,
    closing,
    end,
    error,
    events_of,
    frame,
    opening,
    piece,
    start,
    text_of,
    whole,
)
from tests.fakes.fake_model_server import Call
from tests.server_helpers import KEY, NAMES, wait_until
from tests.translation_helpers import ENGLISH, HANGUL_RE, INSTRUCTION, QUESTION, SECOND


def setUpModule() -> None:
    # Every relay start reads the certificates of the system (40 ms), and none of these tests connects with TLS.
    patcher = mock.patch.object(httpx, "create_ssl_context", return_value=httpx.create_ssl_context())
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


REMINDER = "<system-reminder>\n오늘 날짜는 12월 17일입니다.\n</system-reminder>"
ENVIRONMENT = {"role": "system", "content": "# Environment\nplatform: win32"}
TOO_LONG = "prompt is too long: 270000 tokens > 262144 maximum"
DIED = frame("error", **{"error": error("api_error", "engine died")["error"]})


def text(value: str, **fields: Any) -> dict[str, Any]:
    return {"type": "text", "text": value, **fields}


def step(number: int) -> list[dict[str, Any]]:
    """A tool call and its result."""
    call_id = "t%d" % number
    use = {"type": "tool_use", "id": call_id, "name": "Read", "input": {"file_path": "가.txt"}}
    thought = {"type": "thinking", "thinking": "파일을 본다", "signature": "c2ln"}
    result = {"type": "tool_result", "tool_use_id": call_id, "content": "오류: 파일이 없습니다"}
    return [{"role": "assistant", "content": [thought, use]}, {"role": "user", "content": [result]}]


class TestRequest(ClaudeCase):
    async def test_record_says_whether_tools_were_offered(self):
        await self.start_relay()
        tool = {"name": "Read", "description": "", "input_schema": {"type": "object"}}
        cases: list[tuple[dict[str, Any], bool]] = [({"tools": [tool]}, True), ({}, False), ({"tools": []}, False)]
        for fields, wanted in cases:
            with self.subTest(fields=fields):
                response = await self.ask(ask("build", **fields))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIs((await self.record())["tools"], wanted)

    async def test_what_the_server_gets(self):
        await self.start_relay()
        body = ask("build", max_tokens=32000, thinking={"type": "adaptive"}, output_config={"effort": "low"})
        headers = {"anthropic-version": "2024-01-01", "anthropic-beta": "effort-2025-11-24"}
        own = {"x-api-key": "the-tools-own", "authorization": "Bearer local"}
        response = await self.ask(body, headers={**headers, **own})
        self.assertEqual(response.status_code, 200, response.text)
        (call,) = self.asked
        self.assertEqual(call.path, MESSAGES)
        expected = {**headers, "x-api-key": KEY, "authorization": "Bearer " + KEY}
        self.assertEqual({name: call.headers.get(name) for name in expected}, expected)
        changed = {"model": "org/nemotron", "max_tokens": 1000, "output_config": {"effort": "high"}}
        self.assertEqual(call.body, {**body, **changed})

    async def test_version_when_the_tool_names_none(self):
        await self.start_relay()
        await self.ask(ask())
        self.assertEqual(self.asked[0].headers["anthropic-version"], "2023-06-01")
        self.assertNotIn("anthropic-beta", self.asked[0].headers)

    async def test_anthropic_url_is_used(self):
        self.anthropic_url = self.upstream.base_url.replace("/v1", "/anthropic/v1")
        await self.start_relay()
        await self.ask(ask())
        self.assertEqual(self.paths(), ["/anthropic/v1/messages"])

    async def test_stream_arrives_unchanged(self):
        await self.start_relay()
        response = await self.ask(ask("build"))
        self.assertEqual(response.content, opening() + block() + piece("from nemotron") + closing())
        self.assertEqual(response.headers["content-type"], "text/event-stream")
        self.assertEqual(response.headers["x-llmswitch-model"], "nemotron")
        record = await self.record()
        self.assertEqual((record["tool"], record["role"], record["status"]), ("claude", "build", 200))
        self.assertEqual((record["error"], record["out_tokens"]), ("", 5))

    async def test_whole_answer(self):
        await self.start_relay()
        response = await self.ask(ask("build", stream=False))
        self.assertEqual((response.status_code, response.json()), (200, whole("from nemotron")))
        self.assertEqual((await self.record())["out_tokens"], 5)

    async def test_an_answer_cut_at_its_longest_is_recorded(self):
        async def answer(call: Call) -> None:
            if not call.body.get("stream"):
                return await call.reply(200, whole("half") | {"stop_reason": "max_tokens"})
            await call.start()
            await call.chunk(opening() + block() + piece("half") + closing().replace(b"end_turn", b"max_tokens"))
            await call.end()

        await self.start_relay()
        for stream in (True, False):
            with self.subTest(stream=stream):
                await self.ask(ask("build", stream=stream))
                self.assertFalse((await self.record())["cut"])
        self.upstream.answer = answer
        for stream in (True, False):
            with self.subTest(stream=stream, cut=True):
                await self.ask(ask("build", stream=stream, max_tokens=32000))
                record = await self.record()
                self.assertEqual((record["cut"], record["limit"], record["output"]), (True, 1000, 1000))

    async def test_names_of_claude(self):
        await self.start_relay()
        cases = {
            "claude-haiku-4-5-20251001": ("quick", "gemma"),
            "claude-opus-4-8": ("lead", "nemotron"),
            "lead[1m]": ("lead", "nemotron"),
            "claude-haiku-4-5[1m]": ("quick", "gemma"),
            "inkling[1m]": (None, "inkling"),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual((await self.ask(ask(name))).status_code, 200)
                record = await self.record()
                self.assertEqual((record["requested"], record["role"], record["model"]), (name, *expected))


class TestQuestion(ClaudeCase):
    async def test_only_the_question_becomes_english(self):
        await self.start_relay()
        content = [text(REMINDER), text(QUESTION, cache_control={"type": "ephemeral"})]
        for system in ("You are Claude Code.", [text("You are Claude Code.", cache_control={"type": "ephemeral"})]):
            with self.subTest(system=system):
                body = ask("nemotron", content, system=system)
                body["messages"].append(ENVIRONMENT)
                await self.ask(body)
                sent = self.asked[-1].body
                question = sent["messages"][0]["content"][1]["text"]
                self.assertTrue(question.startswith("Translated "), question)
                expected = json.loads(json.dumps(body["messages"]))
                expected[0]["content"][1]["text"] = question
                self.assertEqual(sent["messages"], expected)
                self.assertEqual(json.dumps(sent["system"]).count(json.dumps(INSTRUCTION)[1:-1]), 1)
                record = await self.record()
                self.assertIn(record["input"], ("translated", "cached"))
                self.assertEqual((record["answer"], record["hangul_left"]), ("not-checked", False))

    async def test_unmarked_model_gets_the_original(self):
        await self.start_relay()
        body = ask("inkling", [text(REMINDER), text(QUESTION)], system="You are Claude Code.")
        await self.ask(body)
        self.assertEqual(self.asked[0].body, {**body, "model": "org/inkling"})
        self.assertEqual((await self.record())["input"], "model-off")

    async def test_tool_loop_keeps_the_same_english(self):
        await self.start_relay()
        messages = [{"role": "user", "content": [text(REMINDER), text(QUESTION)]}, ENVIRONMENT]
        questions, instructions = set(), set()
        for number in range(3):
            await self.ask(ask("nemotron", system="You are Claude Code.") | {"messages": messages})
            sent = self.asked[-1].body
            questions.add(sent["messages"][0]["content"][1]["text"])
            instructions.add(sent["system"])
            self.assertEqual(sent["messages"][1:], messages[1:], "everything else must arrive as it is")
            self.assertFalse((await self.record())["hangul_left"])
            messages = [*messages, *step(number)]
        self.assertEqual((len(questions), len(instructions), len(self.sources)), (1, 1, 1))
        self.assertIn(INSTRUCTION, instructions.pop())

    async def test_english_answer_is_never_held_back(self):
        async def answer(call: Call) -> None:
            await start(call, opening(), block(), piece(ENGLISH))
            await end(call, closing())

        self.answer = answer
        await self.start_relay()
        response = await self.ask(ask("nemotron", QUESTION))
        self.assertEqual(text_of(response.content), ENGLISH)
        self.assertEqual((await self.record())["answer"], "not-checked")
        self.assertEqual(len(self.sources), 1, "only the question was translated")

    async def test_korean_that_is_left_is_reported(self):
        self.translate = self.translate_badly
        await self.start_relay()
        await self.ask(ask("nemotron", [text(REMINDER), text(QUESTION)]))
        self.assertEqual(self.asked[0].body["messages"][0]["content"][1]["text"], QUESTION)
        record = await self.record()
        self.assertEqual((record["input"], record["hangul_left"]), ("failed", True))

    async def test_question_inside_a_command(self):
        # Once it is English, this message looks like a mere record of a command.
        await self.start_relay()
        command = "<command-name>/fix</command-name>\n\n<command-args>\n\n%s\n\n</command-args>" % QUESTION
        for content in (command, [text(command)]):
            with self.subTest(content=content):
                body = ask("nemotron", content)
                body["messages"] = [{"role": "user", "content": SECOND}, *step(1), *body["messages"], ENVIRONMENT]
                self.assertEqual((await self.ask(body)).status_code, 200)
                self.assertNotRegex(json.dumps(self.asked[-1].body["messages"][3], ensure_ascii=False), HANGUL_RE)
                self.assertFalse((await self.record())["hangul_left"])


class TestFirstOutput(ClaudeCase):
    async def test_503_moves_on(self):
        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                return await call.reply(503, error("overloaded_error", "busy"))
            await answer_messages(call)

        self.answer = answer
        await self.start_relay()
        response = await self.ask(ask("build", QUESTION))
        self.assertEqual((response.status_code, text_of(response.content)), (200, "from inkling"))
        self.assertEqual(self.asked[1].body["messages"][0]["content"], QUESTION)
        self.assertNotIn("system", self.asked[1].body)
        self.assertEqual((await self.record())["fallback_from"], "nemotron")

    async def test_streams_without_an_answer_move_on(self):
        foreign = b'data: {"error": {"message": "dead", "code": "500"}}\n\n'
        heads = (
            (opening(), frame("ping"), DIED),
            (DIED,),
            (opening(), foreign),
            (opening(), frame("message_stop")),
            (opening(), block()),
        )

        async def answer(call: Call) -> None:
            if call.model != "nemotron":
                return await answer_messages(call)
            await start(call, *head)
            await end(call)

        self.answer = answer
        await self.start_relay()
        for head in heads:
            with self.subTest(head=head):
                self.assertEqual(text_of((await self.ask(ask("build"))).content), "from inkling")
                self.assertEqual([call.model for call in self.asked[-2:]], ["nemotron", "inkling"])

    async def test_pings_are_no_output(self):
        async def answer(call: Call) -> None:
            if call.model != "nemotron":
                return await answer_messages(call)
            await start(call, opening(), block())
            while not call.closed.is_set():
                await call.chunk(frame("ping"))
                await asyncio.sleep(0.03)

        self.answer = answer
        await self.start_relay(first_output_timeout_s=0.2)
        self.assertEqual(text_of((await self.ask(ask("build"))).content), "from inkling")

    async def test_what_counts_as_output(self):
        thought = frame("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "h"})
        outputs = (
            block("thinking", thinking="") + thought,
            block("tool_use", id="t1", name="Read", input={}),
            block("text", text="hi"),
            frame("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 1}),
        )

        async def answer(call: Call) -> None:
            await start(call, opening(), output)
            await go_on.wait()
            await end(call, closing())

        self.answer = answer
        await self.start_relay()
        for output in outputs:
            with self.subTest(output=output):
                go_on = asyncio.Event()
                async with asyncio.timeout(3), self.open_stream(ask("build")) as response:
                    self.assertEqual(response.status_code, 200)
                    go_on.set()
                    await response.aread()


class TestAfterOutput(ClaudeCase):
    async def test_break_ends_in_an_error_event(self):
        async def cut(call: Call) -> None:
            await start(call, opening(), block(), piece("half"), b'event: content_block_delta\ndata: {"ty')
            await asyncio.sleep(0.05)
            call.drop()

        async def stop(call: Call) -> None:
            await start(call, opening(), block(), piece("half"))
            await end(call)

        await self.start_relay()
        for answer in (cut, stop):
            with self.subTest(answer=answer.__name__):
                self.answer = answer
                response = await self.ask(ask("build"))
                last = events_of(response.content)[-1]
                self.assertEqual((last["type"], last["error"]["type"]), ("error", "api_error"))
                self.assertIn("끊겼습니다", last["error"]["message"])
                self.assertEqual(text_of(response.content), "half")
                self.assertIn("끊겼습니다", (await self.record())["error"])
        self.assertEqual(len(self.asked), 2)

    async def test_error_event_ends_the_stream(self):
        async def answer(call: Call) -> None:
            await start(call, opening(), block(), piece("half"), DIED)
            await call.closed.wait()

        self.answer = answer
        await self.start_relay()
        async with asyncio.timeout(3):
            response = await self.ask(ask("build"))
        self.assertEqual(response.content, opening() + block() + piece("half") + DIED)
        self.assertIn("오류", (await self.record())["error"])

    async def test_silence_is_filled_with_pings_between_events(self):
        go_on = asyncio.Event()
        second = piece("second")

        async def answer(call: Call) -> None:
            await start(call, opening(), block(), piece("first "), second[:20])
            await go_on.wait()
            await end(call, second[20:], closing())

        self.answer = answer
        await self.start_relay()
        payload = b""
        with mock.patch.object(exchange, "KEEPALIVE_S", 0.02):
            async with asyncio.timeout(3), self.open_stream(ask("build")) as response:
                async for part in response.aiter_bytes():
                    payload += part
                    if b'"ping"' in payload:
                        go_on.set()  # the silence has been filled; now the rest may come
        events = events_of(payload)
        self.assertIn({"type": "ping"}, events)
        rest = [event for event in events if event["type"] != "ping"]
        self.assertEqual(rest, events_of(opening() + block() + piece("first ") + second + closing()))

    async def test_hanging_up_frees_the_slot(self):
        async def answer(call: Call) -> None:
            await start(call, opening(), block(), piece("half"))
            await call.closed.wait()

        self.answer = answer
        await self.start_relay()
        async with self.open_stream(ask("build")) as response:
            await anext(response.aiter_bytes())
        await wait_until(lambda: self.slots_used() == 0)
        self.assertIn("도구가 연결을 끊었습니다", (await self.record())["error"])


class TestErrors(ClaudeCase):
    async def refuse(self, status: int, body: Any, **fields: Any) -> tuple[int, Any]:
        async def answer(call: Call) -> None:
            await call.reply(status, body)

        self.answer = answer
        if not self.sent:
            await self.start_relay()
        response = await self.ask(ask("inkling", **fields))
        return response.status_code, response.json()

    async def test_error_keeps_status_and_words(self):
        refusal = error("invalid_request_error", TOO_LONG) | {"request_id": "r1"}
        self.assertEqual(await self.refuse(400, refusal), (400, refusal))
        # A server for open models may answer /messages with errors in its own shape.
        words = "This model's maximum context length is 262144 tokens. However, you requested 270000 tokens."
        for body in (
            {"error": {"message": words, "type": "BadRequestError", "code": 400}},
            {"object": "error", "message": words, "type": "BadRequestError", "code": 400},
        ):
            with self.subTest(body=body):
                self.assertEqual(await self.refuse(400, body), (400, error("invalid_request_error", words)))
        html = b"<html>slow down</html>"
        self.assertEqual(await self.refuse(429, html), (429, error("rate_limit_error", html.decode())))

    async def test_waiting_time_of_the_server_is_passed_on(self):
        async def answer(call: Call) -> None:
            await call.reply(429, b"slow down", {"retry-after": "7", "content-type": "text/plain"})

        self.answer = answer
        await self.start_relay()
        response = await self.ask(ask("inkling"))
        self.assertEqual(response.headers.get_list("content-type"), ["application/json"])
        self.assertEqual(response.headers["retry-after"], "7")

    async def test_refused_key(self):
        status, body = await self.refuse(401, error("authentication_error", "bad key " + KEY))
        self.assertEqual((status, body["error"]["type"]), (401, "authentication_error"))
        self.assertIn("LLMSWITCH_TEST_KEY", body["error"]["message"])
        self.assertNotIn(KEY, body["error"]["message"])

    async def test_error_body_with_status_200(self):
        died = error("overloaded_error", "engine died")
        self.assertEqual(await self.refuse(200, died, stream=False), (529, died))
        self.assertIn("529", (await self.record())["error"])

    async def test_errors_of_the_relay_itself(self):
        await self.start_relay()
        unknown = await self.ask(ask("gpt-5"))
        self.assertEqual((unknown.status_code, unknown.json()["error"]["type"]), (404, "not_found_error"))
        self.assertIn("nemotron", unknown.json()["error"]["message"])
        path = "/claude/v1/messages"
        cases = {
            400: await self.client.post(path, content=b"{", headers={"content-type": "application/json"}),
            403: await self.ask(ask(), headers={"origin": "https://evil.test"}),
            404: await self.client.get("/claude/v1/props"),
            405: await self.client.get(path),
            415: await self.client.post(path, content=b"{}", headers={"content-type": "text/plain"}),
        }
        for status, response in cases.items():
            with self.subTest(status=status):
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()["type"], "error")
                self.assertRegex(response.json()["error"]["message"], HANGUL_RE)
        self.assertEqual(self.upstream.calls, [])


class TestThinkingRefused(ClaudeCase):
    HISTORY = (
        "messages.1.content.0: Invalid `signature` in `thinking` block",
        "messages.1.content.0.thinking.signature: Field required",
        "`thinking` or `redacted_thinking` blocks in the latest assistant message cannot be modified.",
        "[{'type': 'literal_error', 'loc': ('body', 'messages', 1, 'content', 0, 'type'), 'input': 'thinking'}]",
    )
    SETTING = (
        "thinking.type.enabled is not supported for this model. Use thinking.type.adaptive and output_config.effort.",
        "thinking.type: Input tag 'adaptive' found using 'type' does not match any of the expected tags: 'enabled'",
        "adaptive thinking is not supported on this model",
        "[{'type': 'literal_error', 'loc': ('body', 'thinking', 'type'), 'msg': \"Input should be 'enabled'\"}]",
        "`max_tokens` must be greater than `thinking.budget_tokens`",
    )

    def body(self, *steps: dict[str, Any]) -> dict[str, Any]:
        body = ask("nemotron", QUESTION, thinking={"type": "adaptive"})
        return body | {"messages": [*body["messages"], *steps]}

    async def run_with(self, message: str, body: dict[str, Any], *, always: bool = False) -> Any:
        """The server refuses with ``message`` as long as the history holds thinking, or ``always``."""

        async def answer(call: Call) -> None:
            if always or "c2ln" in json.dumps(call.body["messages"]):
                return await call.reply(400, error("invalid_request_error", message))
            await answer_messages(call)

        self.answer = answer
        self.asked.clear()
        if not self.sent:
            await self.start_relay()
        return await self.ask(body)

    async def test_history_is_sent_again_without_its_thinking(self):
        for message in self.HISTORY:
            with self.subTest(message=message):
                response = await self.run_with(message, self.body(*step(1)))
                self.assertEqual(text_of(response.content), "from nemotron")
                first, second = (call.body for call in self.asked)
                self.assertEqual([part["type"] for part in second["messages"][1]["content"]], ["tool_use"])
                self.assertEqual({**second, "messages": 0}, {**first, "messages": 0})
                self.assertEqual(second["messages"][0], first["messages"][0], "the question stays English")
                self.assertEqual((await self.record())["error"], "")

    async def test_only_once(self):
        response = await self.run_with(self.HISTORY[0], self.body(*step(1)), always=True)
        self.assertEqual((response.status_code, len(self.asked)), (400, 2))
        self.assertEqual(response.json(), error("invalid_request_error", self.HISTORY[0]))

    async def test_refused_setting_is_left_to_claude_code(self):
        for message in (*self.SETTING, "max_tokens: too large"):
            with self.subTest(message=message):
                response = await self.run_with(message, self.body(*step(1)))
                self.assertEqual((response.status_code, len(self.asked)), (400, 1))
                self.assertEqual(response.json(), error("invalid_request_error", message))

    async def test_without_thinking_in_the_history_there_is_nothing_to_try(self):
        response = await self.run_with(self.HISTORY[0], self.body(), always=True)
        self.assertEqual((response.status_code, len(self.asked)), (400, 1))


class TestOtherAddresses(ClaudeCase):
    async def test_models(self):
        await self.start_relay()
        listed = (await self.client.get("/claude/v1/models")).json()
        self.assertEqual([entry["id"] for entry in listed["data"]], NAMES)
        self.assertEqual({entry["type"] for entry in listed["data"]}, {"model"})
        self.assertTrue(all(entry["display_name"] and entry["context_length"] for entry in listed["data"]))
        self.assertEqual((listed["has_more"], listed["first_id"], listed["last_id"]), (False, "lead", "inkling"))

    async def test_hello(self):
        await self.start_relay()
        self.assertEqual((await self.client.head("/claude/api/hello")).status_code, 200)

    async def test_count_tokens_is_passed_through(self):
        async def answer(call: Call) -> None:
            await call.reply(200, {"input_tokens": 42})

        self.answer = answer
        await self.start_relay()
        body = {"model": "lead[1m]", "messages": [{"role": "user", "content": QUESTION}]}
        response = await self.count(body, headers={"anthropic-beta": "x-1"})
        self.assertEqual((response.status_code, response.json()), (200, {"input_tokens": 42}))
        (call,) = self.asked
        self.assertEqual((call.path, call.body), (MESSAGES + "/count_tokens", {**body, "model": "org/nemotron"}))
        self.assertEqual((call.headers["x-api-key"], call.headers["anthropic-beta"]), (KEY, "x-1"))

    async def test_count_tokens_takes_only_json_of_a_usable_size(self):
        await self.start_relay()
        path = "/claude/v1/messages/count_tokens"
        for headers in ({"content-type": "text/plain"}, {}):
            response = await self.client.post(path, content=b'{"model": "lead"}', headers=headers)
            self.assertEqual((response.status_code, response.json()["type"]), (415, "error"))
        json_type = {"content-type": "application/json; charset=utf-8"}
        with mock.patch("llmswitch.anthropic.count.MAX_BODY", 100):
            content = b'{"model": "lead", "messages": []}'
            self.assertEqual((await self.client.post(path, content=content, headers=json_type)).status_code, 200)
            response = await self.client.post(path, content=content + b" " * 100, headers=json_type)
        self.assertEqual((response.status_code, response.json()["error"]["type"]), (413, "request_too_large"))
        self.assertEqual(len(self.upstream.calls), 1)

    async def test_count_tokens_without_a_count_is_an_estimate(self):
        async def answer(call: Call) -> None:
            if status is None:
                return call.drop()
            await call.reply(status, {"detail": "Not Found"})

        self.answer = answer
        await self.start_relay()
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 9000}}
        tools = [{"name": "Read", "description": "d" * 300, "input_schema": {"type": "object"}}]
        body = ask("lead", [text("가" * 300), image], system="s" * 300)
        for status in (404, 405, 500, None):
            with self.subTest(status=status):
                plain = (await self.count(body)).json()["input_tokens"]
                self.assertTrue(400 <= plain <= 420, plain)
                with_tools = (await self.count({**body, "tools": tools})).json()["input_tokens"]
                self.assertTrue(plain + 100 <= with_tools <= plain + 150, with_tools)

    async def test_mistake_in_a_count_request(self):
        refusal = error("invalid_request_error", "messages: Field required")

        async def answer(call: Call) -> None:
            await call.reply(400, {**refusal, "seen": call.headers["x-api-key"]})

        self.answer = answer
        await self.start_relay()
        response = await self.count({"model": "lead"})
        self.assertEqual((response.status_code, response.json()), (400, {**refusal, "seen": "***"}))
        unknown = await self.count({"model": "gpt-5", "messages": []})
        self.assertEqual((unknown.status_code, unknown.json()["type"]), (404, "error"))
        for body in ([], {}, {"model": 3}):
            with self.subTest(body=body):
                self.assertEqual((await self.count(body)).status_code, 400)


if __name__ == "__main__":
    unittest.main()
