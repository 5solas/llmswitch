import asyncio
import contextlib
import json
import time
import unittest
from collections.abc import Awaitable, Callable
from typing import Any
from unittest import mock

import httpx

from llmswitch import exchange, health, relay
from llmswitch.config import data_dir
from tests.fakes.fake_model_server import Call, answer_ok, delta, finish, stay_silent
from tests.server_helpers import ANY_ROLE, NAMES, RelayCase, chat, content_of, wait_until

FALLBACK = 'fallback = ["nemotron", "inkling", "gemma"]'
BUSY = {"error": {"message": "overloaded", "type": "server_error", "code": 503}}


TOO_LONG = "This model's maximum context length is %d tokens. However, your prompt contains more."


def failing(**statuses: int) -> Callable[[Call], Awaitable[None]]:
    """The named models answer with that status, the others work."""

    async def answer(call: Call) -> None:
        if call.model in statuses:
            await call.reply(statuses[call.model], BUSY)
        else:
            await answer_ok(call)

    return answer


async def cut_off(call: Call) -> None:
    call.drop()


class TestRouting(RelayCase):
    def turn_fallback_off(self) -> None:
        """What the README says to do while the relay runs."""
        text = self.cfg_path.read_text(encoding="utf-8")
        self.assertIn(FALLBACK, text)
        self.cfg_path.write_text(text.replace(FALLBACK, "fallback = []"), encoding="utf-8")

    async def test_record_says_whether_tools_were_offered(self):
        await self.start_relay()
        tool = {"type": "function", "function": {"name": "read", "parameters": {}}}
        cases: list[tuple[dict[str, Any], bool]] = [
            ({"tools": [tool]}, True),
            ({}, False),
            ({"tools": []}, False),
            ({"tools": None}, False),
        ]
        for fields, wanted in cases:
            with self.subTest(fields=fields):
                await self.post(chat("build", **fields))
                self.assertIs((await self.record())["tools"], wanted)

    @ANY_ROLE
    async def test_role_change_applies_to_next_request(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model != "nemotron":
                return await answer_ok(call)
            await call.start()
            await call.event(delta(content="first "))
            await go_on.wait()
            await call.event(delta(content="second"))
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        async with self.open(chat("build")) as running:
            self.relay.state.set_role("build", "gemma")
            after = await self.post(chat("build"))
            go_on.set()
            self.assertEqual(content_of(await running.aread()), "first second")
        self.assertEqual(running.headers["x-llmswitch-model"], "nemotron")
        self.assertEqual(content_of(after.content), "from gemma")
        self.assertEqual(after.headers["x-llmswitch-model"], "gemma")

    async def test_fallback_before_first_output(self):
        self.upstream.answer = failing(inkling=503)
        await self.start_relay()
        self.relay.state.use_preset("inkling")
        response = await self.post(chat("lead"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(content_of(response.content), "from nemotron")
        record = await self.record()
        self.assertEqual(record["fallback_from"], "inkling")
        self.assertEqual(record["model"], "nemotron")
        self.assertEqual(record["error"], "")

    async def test_no_fallback_for_direct_name(self):
        self.upstream.answer = failing(inkling=503)
        await self.start_relay()
        response = await self.post(chat("inkling"))
        self.assertEqual((response.status_code, response.json()), (503, BUSY))
        self.assertEqual(self.upstream.models_called(), ["inkling"])
        self.assertIsNone((await self.record())["fallback_from"])

    async def test_empty_fallback_turns_replacing_off_from_the_next_request(self):
        self.upstream.answer = failing(nemotron=503)
        await self.start_relay()
        self.assertEqual(content_of((await self.post(chat("lead"))).content), "from inkling")
        self.turn_fallback_off()
        for stream in (True, False):
            with self.subTest(stream=stream):
                self.upstream.calls.clear()
                response = await self.post(chat("lead", stream=stream))
                self.assertEqual((response.status_code, response.json()), (503, BUSY))
                self.assertEqual(self.upstream.models_called(), ["nemotron"])
                self.assertIsNone((await self.record())["fallback_from"])

    async def test_empty_fallback_waits_for_a_slow_model(self):
        async def slow(call: Call) -> None:
            await asyncio.sleep(0.5)
            await answer_ok(call)

        self.upstream.answer = slow
        await self.start_relay(first_output_timeout_s=0.1)
        self.turn_fallback_off()
        response = await self.post(chat("lead"))
        self.assertEqual(content_of(response.content), "from nemotron")
        self.assertEqual(self.upstream.models_called(), ["nemotron"])

    async def test_statuses_that_move_on_and_that_do_not(self):
        await self.start_relay()
        for status, calls in ((404, 2), (429, 2), (500, 2), (502, 2), (400, 1), (413, 1), (422, 1)):
            for stream in (True, False):
                with self.subTest(status=status, stream=stream):
                    self.upstream.calls.clear()
                    self.upstream.answer = failing(nemotron=status)
                    response = await self.post(chat("lead", stream=stream))
                    self.assertEqual(len(self.upstream.calls), calls)
                    self.assertEqual(response.status_code, 200 if calls == 2 else status)
                    self.relay.health.record("nemotron", True, None, 0)

    @ANY_ROLE
    async def test_every_model_failing_returns_the_last_error(self):
        self.upstream.answer = failing(nemotron=500, inkling=503, gemma=429)
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual((response.status_code, response.json()), (429, BUSY))
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling", "gemma"])

    async def test_failing_model_is_tried_last_for_a_while(self):
        self.upstream.answer = failing(nemotron=503)
        await self.start_relay()
        with mock.patch.object(health, "BURST_S", 0.0):
            for _ in range(4):
                await self.post(chat("lead"))
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling"] * 3 + ["inkling"])
        self.assertEqual((await self.record())["fallback_from"], "nemotron")

    async def test_unreachable_server(self):
        await self.start_relay(base_url="http://127.0.0.1:9/v1")
        # Windows needs about 2 s to report a refused port, so both ask at the same time
        answers = await asyncio.gather(*(self.post(chat("gemma", stream=stream)) for stream in (True, False)))
        for stream, response in zip((True, False), answers, strict=True):
            with self.subTest(stream=stream):
                self.assertEqual(response.status_code, 502)
                self.assertRegex(response.json()["error"]["message"], "연결")

    async def test_unknown_model_lists_names(self):
        await self.start_relay()
        response = await self.post(chat("gpt-4"))
        self.assertEqual(response.status_code, 404)
        for name in NAMES:
            self.assertIn(name, response.json()["error"]["message"])
        self.assertEqual(self.upstream.calls, [])
        self.assertEqual((await self.record())["status"], 404)

    async def test_vllm_like_server(self):
        context = 2000

        async def answer(call: Call) -> None:
            if any(message["role"] == "developer" for message in call.body["messages"]):
                return await call.reply(400, {"error": {"message": "Unexpected message role.", "code": 400}})
            prompt = sum(len(message["content"]) for message in call.body["messages"])
            if prompt + call.body["max_tokens"] > context:
                text = "This model's maximum context length is 2000 tokens."
                return await call.reply(400, {"error": {"message": text, "code": 400}})
            await call.start()
            await call.event(delta(role="assistant", content=""))
            await call.event(delta(reasoning="thinking"))
            await asyncio.sleep(0.7)  # longer than the time allowed for a first output
            await call.event(delta(content="done"))
            await call.event(finish())
            await call.end()

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.17)
        body = chat("lead", max_tokens=32000)
        body["messages"].insert(0, {"role": "developer", "content": "x"})
        response = await self.post(body)
        self.assertEqual((response.status_code, content_of(response.content)), (200, "done"))
        self.assertIn(b'"reasoning": "thinking"', response.content)
        response = await self.post(chat("lead", "x" * 1500, max_tokens=32000))
        self.assertEqual(response.status_code, 400)
        self.assertIn("maximum context length", response.json()["error"]["message"])
        self.assertEqual(self.upstream.models_called(), ["nemotron", "nemotron"])


def limited(**limits: int) -> Callable[[Call], Awaitable[None]]:
    """Models that take as many characters as given here, or that fail when the number is a negative HTTP status."""

    async def answer(call: Call) -> None:
        limit = limits.get(call.model)
        size = sum(len(message["content"]) for message in call.body["messages"])
        if limit is not None and limit < 0:
            await call.reply(-limit, BUSY)
        elif limit is not None and size > limit:
            await call.reply(400, {"error": {"message": TOO_LONG % limit, "code": 400}})
        else:
            await answer_ok(call)

    return answer


class TestMovedRole(RelayCase):
    """The user gives a role to another model while a request for it waits."""

    def turn_fallback_off(self) -> None:
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(text.replace(FALLBACK, "fallback = []"), encoding="utf-8")

    async def waiting(self, count: int = 1) -> None:
        await wait_until(lambda: len(self.upstream.calls) >= count)

    def silent(self, *models: str) -> None:
        async def answer(call: Call) -> None:
            await (stay_silent if call.model in models else answer_ok)(call)

        self.upstream.answer = answer

    async def test_an_answer_that_has_not_begun_comes_from_the_new_model(self):
        self.silent("inkling")
        await self.start_relay()
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        self.relay.state.use_preset("nemotron")
        response = await asking
        self.assertEqual((response.status_code, content_of(response.content)), (200, "from nemotron"))
        self.assertEqual(response.headers["x-llmswitch-model"], "nemotron")
        self.assertEqual(self.upstream.models_called(), ["inkling", "nemotron"])
        await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 5)
        record = await self.record()
        self.assertEqual((record["model"], record["fallback_from"], record["error"]), ("nemotron", None, ""))
        self.assertEqual(self.relay.health._models["inkling"].failures, 0)

    async def test_an_open_stream_still_follows_the_role(self):
        self.enterContext(mock.patch.multiple(exchange, REVIEW_START_S=0.05, KEEPALIVE_S=0.05))
        self.silent("inkling")
        await self.start_relay()
        asking = asyncio.create_task(self.post(chat("review")))
        await self.waiting()
        await asyncio.sleep(0.2)
        self.relay.state.set_role("review", "nemotron")
        response = await asking
        self.assertEqual((response.status_code, content_of(response.content)), (200, "from nemotron"))
        self.assertIn("keep-alive", response.text)

    async def test_an_edit_of_the_config_moves_it_too(self):
        self.silent("inkling")
        await self.start_relay()
        asking = asyncio.create_task(self.post(chat("review")))
        await self.waiting()
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(text.replace('review = "inkling"', 'review = "nemotron"'), encoding="utf-8")
        await self.post(chat("quick"))  # any other request makes the relay read the file
        self.assertEqual(content_of((await asking).content), "from nemotron")
        self.assertIsNone((await self.record())["fallback_from"])

    async def test_a_model_named_directly_stays(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            await go_on.wait()
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("inkling")))
        await self.waiting()
        self.relay.state.use_preset("nemotron")
        await asyncio.sleep(0.05)
        go_on.set()
        self.assertEqual(content_of((await asking).content), "from inkling")
        self.assertEqual(self.upstream.models_called(), ["inkling"])

    async def test_waiting_for_a_slot(self):
        """Nobody can see whether an answer that is not streamed has begun, so only the one in the queue moves."""
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model == "inkling":
                await go_on.wait()
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay(parallel=1)
        self.relay.state.set_role("build", "inkling")
        sent = asyncio.create_task(self.post(chat("build", stream=False)))
        await self.waiting()
        queued = asyncio.create_task(self.post(chat("build", stream=False)))
        await wait_until(lambda: self.relay.limiter.snapshot()["inkling"]["waiting"] == 1)
        self.relay.state.set_role("build", "nemotron")
        self.assertEqual((await queued).json()["choices"][0]["message"]["content"], "from nemotron")
        self.assertFalse(sent.done())
        go_on.set()
        self.assertEqual((await sent).json()["choices"][0]["message"]["content"], "from inkling")
        self.assertEqual(self.upstream.models_called(), ["inkling", "nemotron"])
        await self.record()

    async def test_the_stand_in_goes_on_when_it_gets_the_role(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model == "inkling":
                return await stay_silent(call)
            await go_on.wait()
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.1)
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting(2)
        self.relay.state.use_preset("nemotron")
        await asyncio.sleep(0.05)
        go_on.set()
        self.assertEqual(content_of((await asking).content), "from nemotron")
        self.assertEqual(self.upstream.models_called(), ["inkling", "nemotron"])

    async def test_a_stand_in_that_got_the_role_and_failed_is_named_as_its_model(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                await go_on.wait()
            call.drop()

        self.upstream.answer = answer
        await self.start_relay()
        self.relay.state.set_role("build", "inkling")
        asking = asyncio.create_task(self.post(chat("build")))
        await self.waiting(2)
        self.relay.state.set_role("build", "nemotron")
        await asyncio.sleep(0.05)
        go_on.set()
        self.assertIn("build 역할에 지정된 모델은 nemotron입니다", (await asking).json()["error"]["message"])

    async def test_an_edit_may_give_the_new_model_more_time(self):
        async def answer(call: Call) -> None:
            if call.model == "inkling":
                return await stay_silent(call)
            await asyncio.sleep(0.6)
            await answer_ok(call)

        self.upstream.answer = answer
        self.enterContext(mock.patch.object(exchange, "REVIEW_WAIT_S", 0.6))
        await self.start_relay(first_output_timeout_s=0.3, total_wait_s=0.6)
        self.turn_fallback_off()
        asking = asyncio.create_task(self.post(chat("review")))
        await self.waiting()
        text = self.cfg_path.read_text(encoding="utf-8")
        text = text.replace("first_output_timeout_s = 0.3", "first_output_timeout_s = 3")
        text = text.replace("total_wait_s = 0.6", "total_wait_s = 3")
        self.cfg_path.write_text(text.replace('review = "inkling"', 'review = "nemotron"'), encoding="utf-8")
        self.relay.reload_if_changed()
        self.assertEqual(self.relay.cfg.first_output_timeout_s, 3)
        self.assertEqual(content_of((await asking).content), "from nemotron")

    async def test_the_new_model_gets_its_time(self):
        async def answer(call: Call) -> None:
            if call.model == "inkling":
                return await stay_silent(call)
            await asyncio.sleep(0.4)
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=1, total_wait_s=1)
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        await asyncio.sleep(0.8)
        self.relay.state.use_preset("nemotron")
        self.assertEqual(content_of((await asking).content), "from nemotron")

    async def test_a_new_model_that_stays_silent_is_to_blame(self):
        self.silent("inkling", "nemotron")
        await self.start_relay(first_output_timeout_s=0.3, total_wait_s=0.6)
        self.turn_fallback_off()
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        await asyncio.sleep(0.4)
        self.relay.state.use_preset("nemotron")
        response = await asking
        self.assertEqual(response.status_code, 503)
        self.assertIn(
            "nemotron 모델이 0.3초 안에 답을 시작하지 않았습니다(config.toml의 first_output_timeout_s)",
            response.json()["error"]["message"],
        )
        failures = {name: model.failures for name, model in self.relay.health._models.items()}
        self.assertEqual((failures.get("inkling", 0), failures["nemotron"]), (0, 1))

    async def test_the_new_model_comes_first_even_when_it_failed_lately(self):
        self.silent("inkling")
        await self.start_relay()
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        with mock.patch.object(self.relay.health, "cooling", lambda model, now: model == "nemotron"):
            self.relay.state.use_preset("nemotron")
            self.assertEqual(content_of((await asking).content), "from nemotron")
        self.assertEqual(self.upstream.models_called(), ["inkling", "nemotron"])

    @ANY_ROLE
    async def test_after_a_failure_the_new_model_is_asked_and_not_the_old_stand_in(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model == "inkling":
                await go_on.wait()
                return await call.reply(503, BUSY)
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                if not fallback:
                    self.turn_fallback_off()
                self.upstream.calls.clear()
                go_on.clear()
                self.relay.state.set_role("lead", "inkling")
                asking = asyncio.create_task(self.post(chat("lead", stream=False)))
                await self.waiting()
                self.relay.state.set_role("lead", "gemma")
                await asyncio.sleep(0.05)
                go_on.set()
                self.assertEqual((await asking).json()["choices"][0]["message"]["content"], "from gemma")
                self.assertEqual(self.upstream.models_called(), ["inkling", "gemma"])

    async def test_a_stand_in_that_left_the_config(self):
        """The request goes on with the config that it began with."""
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                await go_on.wait()
                return await call.reply(503, BUSY)
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay()
        text = self.cfg_path.read_text(encoding="utf-8").replace(FALLBACK, 'fallback = ["inkling"]')
        self.cfg_path.write_text(text, encoding="utf-8")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        block = text[text.index("[models.inkling]") : text.index("[presets.inkling]")]
        text = text.replace(block, "").replace('"inkling"', '"nemotron"')
        self.cfg_path.write_text(text, encoding="utf-8")
        await self.post(chat("quick"))
        self.assertEqual(self.relay.config_problems, [])
        go_on.set()
        self.assertEqual(content_of((await asking).content), "from inkling")

    @ANY_ROLE
    async def test_every_further_change_counts(self):
        self.silent("inkling", "nemotron")
        await self.start_relay()
        asking = asyncio.create_task(self.post(chat("lead")))
        for count, model in enumerate(("inkling", "nemotron", "gemma"), 1):
            await self.waiting(count)
            self.relay.state.set_role("lead", model)
        self.assertEqual(content_of((await asking).content), "from gemma")
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling", "nemotron", "gemma"])

    async def test_a_tool_that_hangs_up_frees_both(self):
        self.silent("inkling", "nemotron")
        await self.start_relay()
        self.relay.state.use_preset("inkling")
        asking = asyncio.create_task(self.post(chat("lead")))
        await self.waiting()
        self.relay.state.use_preset("nemotron")
        await self.waiting(2)
        asking.cancel()
        for call in self.upstream.calls:
            await asyncio.wait_for(call.closed.wait(), 5)
        self.assertEqual((await self.record())["status"], 499)


class TestTooLong(RelayCase):
    """A question that one model cannot hold goes to a model that is configured with a longer context."""

    async def start(self, **contexts: int) -> None:
        await self.start_relay()
        text = self.cfg_path.read_text(encoding="utf-8")
        for name, context in contexts.items():
            text = text.replace('model_id = "org/%s"' % name, 'model_id = "org/%s"\ncontext = %d' % (name, context))
        self.cfg_path.write_text(text, encoding="utf-8")

    async def test_a_longer_model_takes_over(self):
        self.upstream.answer = limited(gemma=100)
        await self.start(nemotron=1048576, gemma=131072, inkling=1048576)
        for stream in (True, False):
            with self.subTest(stream=stream):
                self.upstream.calls.clear()
                response = await self.post(chat("quick", "x" * 200, stream=stream))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.upstream.models_called(), ["gemma", "nemotron"])
                record = await self.record()
                self.assertEqual((record["model"], record["fallback_from"]), ("nemotron", "gemma"))
                self.assertEqual((record["status"], record["error"]), (200, ""))
        self.upstream.calls.clear()
        await self.post(chat("quick", "short"))  # the model is not at fault, so it is asked first again
        self.assertEqual(self.upstream.models_called(), ["gemma"])

    async def test_words_of_other_servers(self):
        await self.start(gemma=131072)
        for status, words in (
            (400, "Input too long: 290029 input tokens, limit is 262144 for this model"),
            (400, "The input (290029 tokens) is longer than the model's context length (131072 tokens)."),
            (413, "prompt is too long: 270000 tokens > 131072 maximum"),
            (400, "The decoder prompt (length 290029) is longer than the maximum model length of 131072."),
            (400, "Your input exceeds the context window of this model."),
        ):
            with self.subTest(words=words):

                async def answer(call: Call, status: int = status, words: str = words) -> None:
                    if call.model == "gemma":
                        await call.reply(status, {"error": {"message": words}})
                    else:
                        await answer_ok(call)

                self.upstream.answer = answer
                self.assertEqual(content_of((await self.post(chat("quick"))).content), "from nemotron")

    async def test_without_a_longer_model_the_tool_gets_the_words_of_the_server(self):
        self.upstream.answer = limited(nemotron=100, gemma=100, inkling=100)
        await self.start(nemotron=1048576, gemma=131072, inkling=1048576)
        for model, asked in (("lead", ["nemotron"]), ("quick", ["gemma", "nemotron"]), ("gemma", ["gemma"])):
            with self.subTest(model=model):
                self.upstream.calls.clear()
                response = await self.post(chat(model, "x" * 200))
                self.assertEqual(response.status_code, 400)
                self.assertIn("maximum context length", response.json()["error"]["message"])
                self.assertEqual(self.upstream.models_called(), asked)

    async def test_a_failure_before_it_is_what_the_tool_hears(self):
        """It tries again after a 503, but would shorten the conversation after the 400 of the smaller model."""
        self.upstream.answer = limited(nemotron=-503, inkling=100, gemma=100)
        await self.start(nemotron=1048576, gemma=131072, inkling=262144)
        response = await self.post(chat("lead", "x" * 200))
        self.assertEqual((response.status_code, response.json()), (503, BUSY))
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling"])  # gemma is shorter still
        self.assertEqual((await self.record())["model"], "nemotron")

    async def test_the_refusal_of_the_roles_own_model_beats_every_error_after_it(self):
        """That model is well: once the tool has shortened the conversation, it can answer."""
        await self.start(nemotron=1048576, gemma=131072, inkling=1048576)
        for status in (503, 401, 422):
            with self.subTest(status=status):
                self.upstream.calls.clear()
                self.upstream.answer = limited(gemma=100, nemotron=-status, inkling=-status)
                response = await self.post(chat("quick", "x" * 200))
                self.assertEqual(response.status_code, 400)
                self.assertIn("maximum context length", response.json()["error"]["message"])
                self.assertEqual(self.upstream.models_called()[0], "gemma")
                record = await self.record()
                self.assertEqual((record["model"], record["fallback_from"]), ("gemma", None))
        self.upstream.answer = limited(gemma=100, nemotron=-422)
        self.assertEqual(content_of((await self.post(chat("quick", "x" * 200))).content), "from inkling")

    async def test_the_last_model_that_is_long_enough_gets_all_the_time(self):
        async def answer(call: Call) -> None:
            if call.model == "gemma":
                return await call.reply(400, {"error": {"message": TOO_LONG % 100}})
            await asyncio.sleep(0.5)
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start(nemotron=1048576, gemma=131072, inkling=131072)  # inkling would refuse it like gemma
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(
            text.replace("first_output_timeout_s = 5", "first_output_timeout_s = 0.1"), encoding="utf-8"
        )
        self.assertEqual(content_of((await self.post(chat("quick"))).content), "from nemotron")


class TestFirstOutput(RelayCase):
    @ANY_ROLE
    async def test_silent_model_is_given_up(self):
        async def answer(call: Call) -> None:
            if call.model == "gemma":
                return await answer_ok(call)
            if call.model == "nemotron":
                await call.start()
                await call.event(delta(role="assistant", content=""))
            await call.closed.wait()

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.2)
        response = await self.post(chat("lead"))
        self.assertEqual(content_of(response.content), "from gemma")
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling", "gemma"])
        for call in self.upstream.calls[:2]:
            await asyncio.wait_for(call.closed.wait(), 5)

    @ANY_ROLE
    async def test_stream_that_ends_without_an_answer_is_given_up(self):
        async def answer(call: Call) -> None:
            if call.model == "gemma":
                return await answer_ok(call)
            await call.start()
            await call.event(delta(role="assistant", content=""))
            if call.model == "nemotron":
                call.drop()
            else:
                await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual(content_of(response.content), "from gemma")
        self.assertEqual(response.content.count(b'"role": "assistant"'), 1)

    async def test_error_event_before_first_output(self):
        codes = {"nemotron": 503, "inkling": 400}

        async def answer(call: Call) -> None:
            await call.start()
            await call.event({"error": {"message": "text of " + call.model, "code": codes[call.model]}})
            await call.closed.wait()  # the relay must not leave the connection open

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": {"message": "text of inkling", "code": 400}})
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling"])
        for call in self.upstream.calls:
            await asyncio.wait_for(call.closed.wait(), 5)

    async def test_empty_answer_with_a_finish_reason_is_an_answer(self):
        async def answer(call: Call) -> None:
            await call.text()

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(len(self.upstream.calls), 1)

    async def test_response_starts_only_with_the_first_output(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(role="assistant", content=""))
            await go_on.wait()
            await call.event(delta(content="hi"))
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        request = self.client.build_request("POST", "/omo/v1/chat/completions", json=chat("lead"))
        sending = asyncio.create_task(self.client.send(request, stream=True))
        done, _ = await asyncio.wait({sending}, timeout=0.25)
        self.assertEqual((len(self.upstream.calls), len(done)), (1, 0))
        go_on.set()
        await (await sending).aclose()

    async def test_total_wait_returns_503_retry_after(self):
        self.upstream.answer = stay_silent
        await self.start_relay(parallel=1, first_output_timeout_s=5, total_wait_s=0.5)
        answers = await asyncio.gather(self.post(chat("nemotron")), self.post(chat("nemotron")))
        for response in answers:
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["retry-after"], "10")
            self.assertRegex(response.json()["error"]["message"], "[가-힣]")
        self.assertEqual(len(self.upstream.calls), 1)  # the other one waited for a slot until the end
        self.assertEqual(self.relay.health._models["nemotron"].failures, 0)  # it did not get its full time

    async def test_direct_name_that_stays_silent(self):
        """Nobody can take over, so it gets all the time there is. Having had its full time, it counts as failing."""
        self.upstream.answer = stay_silent
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.4)
        started = time.monotonic()
        response = await self.post(chat("inkling"))
        self.assertGreaterEqual(time.monotonic() - started, 0.35)
        self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "10"))
        self.assertIn("inkling", response.json()["error"]["message"])
        self.assertIn(
            "0.4초 안에 답을 시작하지 않았습니다(config.toml의 total_wait_s)", response.json()["error"]["message"]
        )
        self.assertEqual(self.relay.health._models["inkling"].failures, 1)

    async def test_a_request_may_bring_its_own_waiting_time(self):
        async def slow(call: Call) -> None:
            await asyncio.sleep(0.6)
            await answer_ok(call)

        self.upstream.answer = slow
        with mock.patch.object(exchange, "WHOLE_ANSWER_S", 0.2), mock.patch.object(relay, "SILENCE_S", 0.3):
            await self.start_relay(total_wait_s=0.2)
            for stream in (True, False):
                body = chat("inkling") | {"stream": stream}
                with self.subTest("without it", stream=stream):
                    self.assertEqual((await self.post(body)).status_code, 503)
                with self.subTest("longer than the relay's limits", stream=stream):
                    response = await self.post(body, headers={"x-llmswitch-wait-s": "5"})
                    self.assertEqual(response.status_code, 200)
                    text = (
                        content_of(response.content) if stream else response.json()["choices"][0]["message"]["content"]
                    )
                    self.assertEqual(text, "from inkling")
                    self.assertNotIn("x-llmswitch-wait-s", self.upstream.calls[-1].headers)

    async def test_own_waiting_time_that_ends(self):
        self.upstream.answer = stay_silent
        await self.start_relay(first_output_timeout_s=5, total_wait_s=0.1)
        for stream, words in ((True, "0.3초 안에 답을 시작하지"), (False, "0.3초 안에 답을 끝낸")):
            with self.subTest(stream=stream), mock.patch.object(exchange, "WHOLE_ANSWER_S", 0.1):
                response = await self.post(chat("inkling") | {"stream": stream}, headers={"x-llmswitch-wait-s": "0.3"})
                self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "10"))
                message = response.json()["error"]["message"]
                self.assertIn(words, message)
                self.assertNotIn("config.toml", message)
        self.assertEqual(self.relay.health._models["inkling"].failures, 0)  # it did not get its full time

    async def test_own_waiting_time_never_makes_the_wait_shorter(self):
        """A tool that wants less hangs up by itself."""

        async def slow(call: Call) -> None:
            await asyncio.sleep(0.4)
            await answer_ok(call)

        self.upstream.answer = slow
        await self.start_relay()
        for stream in (True, False):
            with self.subTest(stream=stream):
                response = await self.post(chat("inkling") | {"stream": stream}, headers={"x-llmswitch-wait-s": "0.1"})
                self.assertEqual(response.status_code, 200)

    @ANY_ROLE
    async def test_own_waiting_time_holds_for_the_whole_role(self):
        """The others still get their chance after ``first_output_timeout_s``."""

        async def answer(call: Call) -> None:
            if call.model == "gemma":
                await asyncio.sleep(0.5)
                await answer_ok(call)
            else:
                await stay_silent(call)

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.3)
        response = await self.post(chat("lead"), headers={"x-llmswitch-wait-s": "5"})
        self.assertEqual((response.status_code, content_of(response.content)), (200, "from gemma"))

    async def test_a_slow_reviewer_is_waited_for(self):
        """A stand-in overlooks too much. The longest wait of the others does not hold for "review"."""

        async def slow(call: Call) -> None:
            await asyncio.sleep(0.4)
            await answer_ok(call)

        self.upstream.answer = slow
        with mock.patch.object(exchange, "WHOLE_ANSWER_S", 0.2):
            await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.2)
            for stream in (True, False):
                with self.subTest(stream=stream):
                    response = await self.post(chat("review", stream=stream))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["x-llmswitch-model"], "inkling")
        self.assertEqual(self.upstream.models_called(), ["inkling", "inkling"])

    async def test_nobody_stands_in_for_the_reviewer(self):
        async def hang_up(call: Call) -> None:
            call.drop()

        self.enterContext(mock.patch.multiple(exchange, REVIEW_WAIT_S=0.3, WHOLE_ANSWER_S=0.2))
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.2)
        for answer, status in ((stay_silent, 503), (hang_up, 502)):
            for stream in (True, False):
                with self.subTest(status=status, stream=stream):
                    self.upstream.answer = answer
                    self.upstream.calls.clear()
                    response = await self.post(chat("review", stream=stream))
                    message = response.json()["error"]["message"]
                    self.assertEqual((response.status_code, self.upstream.models_called()), (status, ["inkling"]))
                    self.assertIn("llm set review", message)
                    self.assertNotIn("config.toml", message)

    async def test_a_tool_that_waits_less_than_the_reviewer_gets_an_open_stream(self):
        self.enterContext(mock.patch.multiple(exchange, REVIEW_START_S=0.1, KEEPALIVE_S=0.05, REVIEW_WAIT_S=0.5))
        await self.start_relay(first_output_timeout_s=0.5, total_wait_s=0.5)

        async def slow(call: Call) -> None:
            await asyncio.sleep(0.3)
            await answer_ok(call)

        with self.subTest("an answer"):
            self.upstream.answer = slow
            response = await self.post(chat("review"))
            self.assertRegex(response.text, r"\A(: keep-alive\n\n){2,}data: ")
            self.assertEqual((response.status_code, content_of(response.content)), (200, "from inkling"))
            self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
            self.assertNotIn("x-llmswitch-model", response.headers)
            self.assertEqual((await self.record())["error"], "")
        with self.subTest("no answer"):
            self.upstream.answer = stay_silent
            response = await self.post(chat("review"))
            self.assertEqual(response.status_code, 200)
            self.assertIn("llm set review", json.loads(response.text.split("data: ")[1])["error"]["message"])
            self.assertIn("inkling", (await self.record())["error"])
        with self.subTest("an error of the server"):  # its words stay, because tools look for hints in them
            for status, advice in ((400, False), (503, True)):

                async def refuse(call: Call, status: int = status) -> None:
                    await asyncio.sleep(0.3)
                    await call.reply(status, {"error": {"message": "maximum context length is 5"}})

                self.upstream.answer = refuse
                text = (await self.post(chat("review"))).text
                self.assertIn("maximum context length is 5", text)
                self.assertEqual("llm set review" in text, advice)
        with self.subTest("a tool that hangs up"):
            for began in (False, True):
                self.enterContext(mock.patch.object(exchange, "REVIEW_START_S", 0.05 if began else 0.2))
                self.upstream.answer = stay_silent
                self.upstream.calls.clear()
                asking = asyncio.create_task(self.post(chat("review")))
                await wait_until(lambda: len(self.upstream.calls) == 1)
                await asyncio.sleep(0.1)
                asking.cancel()
                self.assertIn("도구가 연결을 끊었습니다", (await self.record())["error"])
                await asyncio.sleep(0.2)  # nothing goes on writing
                holding = [t for t in asyncio.all_tasks() if "_hold_open" in str(t.get_coro())]
                self.assertEqual(holding, [])
        with self.subTest("another role"):
            self.upstream.answer = slow
            response = await self.post(chat("lead"))
            self.assertNotIn("keep-alive", response.text)
            self.assertEqual(response.headers["x-llmswitch-model"], "nemotron")

    async def test_waiting_time_that_cannot_be_used(self):
        await self.start_relay()
        for value in ("", "soon", "0", "-1", "nan", "inf", "3601", "1e999", "1_0", "٣"):
            with self.subTest(value=value):
                response = await self.post(chat("inkling"), headers={"x-llmswitch-wait-s": value.encode()})
                self.assertEqual(response.status_code, 400)
                self.assertIn("x-llmswitch-wait-s", response.json()["error"]["message"])
                self.assertRegex(response.json()["error"]["message"], "[가-힣]")
        self.assertEqual(self.upstream.calls, [])

    async def test_an_answer_that_falls_silent_is_given_up_in_spite_of_a_long_waiting_time(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="begun"))
            await stay_silent(call)

        self.upstream.answer = answer
        with mock.patch.object(exchange, "SILENCE_S", 0.3), mock.patch.object(exchange, "KEEPALIVE_S", 0.1):
            await self.start_relay()
            started = time.monotonic()
            response = await self.post(chat("inkling"), headers={"x-llmswitch-wait-s": "60"})
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn(b"begun", response.content)
        self.assertIn("연결이 끊겼습니다", response.content.decode("utf-8"))

    async def test_a_tool_that_reads_slowly_is_not_a_silent_server(self):
        put = exchange.Exchange._write

        async def slow_write(self: exchange.Exchange, data: bytes) -> None:
            await asyncio.sleep(0.6)
            await put(self, data)

        async def answer(call: Call) -> None:
            await call.start()
            for text in ("one ", "two"):
                await call.event(delta(content=text))
                await asyncio.sleep(0.9)
            await call.event(finish())
            await call.end()

        self.upstream.answer = answer
        with (
            mock.patch.object(exchange, "SILENCE_S", 0.7),
            mock.patch.object(exchange, "KEEPALIVE_S", 0.05),
            mock.patch.object(exchange.Exchange, "_write", slow_write),
        ):
            await self.start_relay()
            response = await self.post(chat("inkling"), headers={"x-llmswitch-wait-s": "60"})
        self.assertEqual(content_of(response.content), "one two")
        self.assertNotIn("끊겼습니다", response.content.decode("utf-8"))

    @ANY_ROLE
    async def test_the_last_model_may_use_the_time_that_is_left(self):
        async def slow(call: Call) -> None:
            await asyncio.sleep(0.7)
            await answer_ok(call)

        self.upstream.answer = slow
        await self.start_relay(first_output_timeout_s=0.17, total_wait_s=5)
        with self.subTest("a role: the others had their time"):
            response = await self.post(chat("lead"))
            self.assertEqual((response.status_code, content_of(response.content)), (200, "from gemma"))
            self.assertEqual(self.upstream.models_called(), ["nemotron", "inkling", "gemma"])
        with self.subTest("a model called by its own name"):
            response = await self.post(chat("inkling"))
            self.assertEqual((response.status_code, content_of(response.content)), (200, "from inkling"))
            self.assertGreaterEqual((await self.record())["first_ms"], 600)

    async def test_models_without_a_key_do_not_count_as_left(self):
        async def slow(call: Call) -> None:
            await asyncio.sleep(0.4)
            await answer_ok(call)

        self.upstream.answer = slow
        self.write_config()
        other = '[providers.other]\nbase_url = "%s"\napi_key_env = "LLMSWITCH_TEST_MISSING"\n' % self.upstream.base_url
        text = self.cfg_path.read_text(encoding="utf-8").replace("[models.nemotron]", other + "[models.nemotron]")
        for name in ("gemma", "inkling"):
            text = text.replace('"org/%s"' % name, '"org/%s"\nprovider = "other"' % name)
        with mock.patch.object(type(self), "write_config", lambda case, **values: None):
            text = text.replace("first_output_timeout_s = 5", "first_output_timeout_s = 0.1")
            self.cfg_path.write_text(text, encoding="utf-8")
            await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual((response.status_code, content_of(response.content)), (200, "from nemotron"))

    async def test_signs_of_life_during_the_longer_wait(self):
        """Those of the server do not end it, and once the answer has begun the tool gets the relay's own."""

        async def answer(call: Call) -> None:
            await call.start()
            for _ in range(8):
                await call.chunk(b": still alive\n\n")
                await asyncio.sleep(0.05)
            await call.event(delta(content="late"))
            await asyncio.sleep(0.5)
            await call.event(finish())
            await call.end()

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.1, total_wait_s=5)
        with mock.patch.object(exchange, "KEEPALIVE_S", 0.05):
            response = await self.post(chat("gemma"))
        self.assertEqual((response.status_code, content_of(response.content)), (200, "late"))
        self.assertEqual(response.content.count(b": still alive\n\n"), 8)
        self.assertGreaterEqual(response.content.partition(b"late")[2].count(b": keep-alive\n\n"), 2)

    @ANY_ROLE
    async def test_refusal_names_the_assigned_model_and_all_that_were_asked(self):
        await self.start_relay()
        for answer, status, reason in ((cut_off, 502, "연결"), (stay_silent, 503, "total_wait_s")):
            with self.subTest(status=status):
                self.upstream.answer = answer
                if status == 503:
                    await self.stop_relay()
                    self.sent = 0  # the new relay has no records yet
                    await self.start_relay(first_output_timeout_s=0.1, total_wait_s=0.4)
                response = await self.post(chat("lead"))
                self.assertEqual(response.status_code, status)
                message = response.json()["error"]["message"]
                self.assertIn("지정된 모델은 nemotron", message)
                self.assertIn("nemotron, inkling, gemma 모델", message)
                self.assertIn(reason, message)
                self.assertEqual("first_output_timeout_s" in message, status == 503)
                self.assertEqual((await self.record())["error"], message)


class TestRelaying(RelayCase):
    async def test_bytes_arrive_unchanged(self):
        odd = (
            b': comment\r\n\r\ndata:{"choices":[{"delta":{"content":"\xed\x95\x9c"}}]}\r\n\r\n'
            b'data: not json\n\ndata: {"choices": []}\r\n\r\ndata: [DONE]\n\n'
        )

        async def answer(call: Call) -> None:
            await call.start()
            for start in range(0, len(odd), 7):
                await call.chunk(odd[start : start + 7])
            await call.raw(b"0\r\n\r\n")

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual(response.content, odd)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))

    async def test_midstream_failure_does_not_switch(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="half"))
            await call.chunk(b'data: {"choices": [{"del')
            await asyncio.sleep(0.1)
            call.drop()

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertEqual(response.status_code, 200)
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line]
        self.assertEqual(events[0], delta(content="half"))
        self.assertRegex(events[1]["error"]["message"], "끊")
        self.assertEqual(len(events), 2)
        self.assertEqual(self.upstream.models_called(), ["nemotron"])
        record = await self.record()
        self.assertEqual(record["status"], 200)
        self.assertRegex(record["error"], "끊")

    async def test_error_event_midstream_is_passed_on_and_recorded(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="half"))
            await call.event({"error": {"message": "engine died", "code": 500}})
            await call.raw(b"0\r\n\r\n")

        self.upstream.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead"))
        self.assertIn(b"engine died", response.content)
        record = await self.record()
        self.assertRegex(record["error"], "도중")
        self.assertNotIn("engine died", json.dumps(record))

    async def test_hanging_up_after_the_end_is_not_a_failure(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="a"))
            await call.event({"choices": [], "usage": {"completion_tokens": 9}})
            await call.chunk(b"data: [DONE]\n\n")
            if call.model == "gemma":
                await asyncio.sleep(0.1)  # cutting at once would also destroy what is still on its way
                call.drop()
            await call.closed.wait()

        self.upstream.answer = answer
        await self.start_relay()
        with self.subTest("the server hangs up"):
            response = await self.post(chat("gemma"))
            self.assertTrue(response.content.endswith(b"data: [DONE]\n\n"))
            record = await self.record()
            self.assertEqual((record["status"], record["error"], record["out_tokens"]), (200, "", 9))
        with self.subTest("the tool hangs up, as many do"):
            async with self.open(chat("nemotron")) as response:
                async for line in response.aiter_lines():
                    if line == "data: [DONE]":
                        break
            record = await self.record()
            self.assertEqual((record["status"], record["error"], record["out_tokens"]), (200, "", 9))

    async def test_keep_alive_while_the_model_is_silent(self):
        self.assertEqual(exchange.KEEPALIVE_S, 15)

        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="a"))
            await call.chunk(b'data: {"choices": ')  # a comment must not land inside an event
            await asyncio.sleep(0.5)
            await call.chunk(b"[]}\n\n")
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        with mock.patch.object(exchange, "KEEPALIVE_S", 0.05):
            response = await self.post(chat("lead"))
        self.assertGreaterEqual(response.content.count(b": keep-alive\n\n"), 2)
        rest = response.content.replace(b": keep-alive\n\n", b"")
        self.assertTrue(rest.endswith(b'\n\ndata: {"choices": []}\n\ndata: [DONE]\n\n'), rest)

    async def test_speed_of_an_answer(self):
        async def answer(call: Call) -> None:
            await asyncio.sleep(0.3)  # the time to the first output does not count
            await call.start()
            await call.event(delta(content="first"))
            await asyncio.sleep(0.5)
            await call.event(finish())
            await call.event({"choices": [], "usage": {"completion_tokens": 100}})
            if call.body["messages"][0]["content"] == "broken":
                return call.drop()
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        with mock.patch.object(health, "SPEED_S", 0.4):
            with contextlib.suppress(httpx.HTTPError):
                await self.post(chat("nemotron", "broken"))
            await self.record()
            self.assertIsNone(self.relay.health.median_speed("nemotron", time.monotonic()))
            await self.post(chat("nemotron"))
            await self.record()
        speed = self.relay.health.median_speed("nemotron", time.monotonic())
        assert speed is not None
        self.assertTrue(100 < speed <= 201, speed)

    async def test_a_tool_that_reads_slowly_does_not_change_the_speed(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="first"))
            await asyncio.sleep(0.2)
            await call.event(finish())
            await call.event({"choices": [], "usage": {"completion_tokens": 100}})
            await call.end()

        writing = exchange.Exchange._write

        async def slowly(self: exchange.Exchange, data: bytes) -> None:
            await writing(self, data)
            await asyncio.sleep(0.3)

        self.upstream.answer = answer
        await self.start_relay()
        with mock.patch.object(health, "SPEED_S", 0.1), mock.patch.object(exchange.Exchange, "_write", slowly):
            await self.post(chat("nemotron"))
            await self.record()
        speed = self.relay.health.median_speed("nemotron", time.monotonic())
        assert speed is not None
        self.assertGreater(speed, 300)

    async def test_non_streaming(self):
        self.upstream.answer = failing(nemotron=500)
        await self.start_relay()
        response = await self.post(chat("lead", stream=False))
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "from inkling")
        self.assertEqual(response.headers["x-llmswitch-model"], "inkling")
        record = await self.record()
        self.assertEqual((record["out_tokens"], record["fallback_from"]), (7, "nemotron"))

    async def test_an_answer_cut_at_its_longest_is_recorded(self):
        for reason, cut in (("length", True), ("stop", False)):
            for stream in (True, False):
                with self.subTest(reason=reason, stream=stream):

                    async def answer(call: Call, reason: str = reason, stream: bool = stream) -> None:
                        if not stream:
                            message = {"role": "assistant", "content": 'half of "finish_reason": "length"'}
                            choice = {"index": 0, "message": message, "finish_reason": reason}
                            return await call.reply(200, {"choices": [choice], "usage": {"completion_tokens": 7}})
                        await call.start()
                        await call.event(delta(content='half of "finish_reason": "length"'))
                        await call.event(finish(reason))
                        await call.end()

                    self.upstream.answer = answer
                    if not hasattr(self, "relay"):
                        await self.start_relay()
                    await self.post(chat("lead", stream=stream))
                    record = await self.record()
                    self.assertEqual((record["cut"], record["error"]), (cut, ""))

    async def test_an_answer_that_used_all_it_was_allowed_is_cut_whatever_the_server_calls_it(self):
        """vLLM up to 0.30 says "tool_calls" for a call that it cut in the middle."""

        async def answer(call: Call) -> None:
            if not call.body.get("stream"):
                choice = {"index": 0, "message": {"role": "assistant", "content": "x"}, "finish_reason": "tool_calls"}
                return await call.reply(200, {"choices": [choice], "usage": {"completion_tokens": 700}})
            await call.start()
            await call.event(delta(content="x"))
            await call.event(finish("tool_calls"))
            await call.event({"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 700}})
            await call.end()

        self.upstream.answer = answer
        await self.start_relay()
        cases: tuple[tuple[dict[str, Any], int, bool], ...] = (
            ({"max_tokens": 700}, 700, True),
            ({"max_completion_tokens": 700}, 700, True),
            ({"max_tokens": 701}, 701, False),
            ({"max_tokens": 5000}, 1000, False),  # lowered to what config.toml allows
            ({}, 0, False),
        )
        for asked, limit, cut in cases:
            for stream in (True, False):
                with self.subTest(asked=asked, stream=stream):
                    await self.post(chat("lead", stream=stream, **asked))
                    record = await self.record()
                    self.assertEqual((record["limit"], record["output"], record["cut"]), (limit, 1000, cut))

    async def test_non_streaming_has_its_own_time_limit(self):
        self.assertEqual(exchange.WHOLE_ANSWER_S, 600)

        async def answer(call: Call) -> None:
            await asyncio.sleep(0.4)
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay(first_output_timeout_s=0.05, total_wait_s=0.1)
        self.assertEqual((await self.post(chat("lead", stream=False))).status_code, 200)
        self.assertEqual(self.upstream.models_called(), ["nemotron"])
        with mock.patch.object(exchange, "WHOLE_ANSWER_S", 0.1):
            response = await self.post(chat("lead", stream=False))
        self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "10"))

    async def test_context_error_status_and_text_unchanged(self):
        text = '{"error": {"message": "maximum context length is 262144 tokens",\n "code": "context_length_exceeded"}}'

        async def answer(call: Call) -> None:
            await call.reply(400, text.encode(), {"x-request-id": "r1"})

        self.upstream.answer = answer
        await self.start_relay()
        for stream in (True, False):
            with self.subTest(stream=stream):
                response = await self.post(chat("lead", stream=stream))
                self.assertEqual((response.status_code, response.text), (400, text))
                self.assertEqual(response.headers["x-request-id"], "r1")
                self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(self.upstream.models_called(), ["nemotron"] * 2)

    async def test_redirect_is_never_handed_to_the_tool(self):
        async def answer(call: Call) -> None:
            await call.reply(302, b"", {"location": "http://elsewhere.test/v1"})

        self.upstream.answer = answer
        await self.start_relay()
        for stream in (True, False):
            with self.subTest(stream=stream):
                response = await self.post(chat("gemma", stream=stream))
                self.assertEqual(response.status_code, 502)
                self.assertNotIn("location", response.headers)


class TestLimits(RelayCase):
    async def test_48_parallel_queue_and_finish(self):
        async def answer(call: Call) -> None:
            await call.start()
            for _ in range(20):
                await call.event(delta(content="x"))
                await asyncio.sleep(0.01)
            await call.event(finish())
            await call.end()

        self.upstream.answer = answer
        await self.start_relay(parallel=24)
        answers = await asyncio.gather(*(self.post(chat("build")) for _ in range(48)))
        self.assertEqual([response.status_code for response in answers], [200] * 48)
        self.assertEqual({content_of(response.content) for response in answers}, {"x" * 20})
        self.assertEqual(self.upstream.peak["nemotron"], 24)
        record = await self.record()
        self.assertGreater(record["wait_ms"], 100)
        self.assertGreaterEqual(record["first_ms"], record["wait_ms"])
        self.assertGreaterEqual(record["total_ms"], record["first_ms"])

    async def test_raised_limit_is_not_held_back_by_the_connection_pool(self):
        everyone = asyncio.Event()

        async def answer(call: Call) -> None:
            if self.upstream.running["nemotron"] >= 130:
                everyone.set()
            await everyone.wait()
            await answer_ok(call)

        self.upstream.answer = answer
        await self.start_relay(parallel=1)
        requests = asyncio.gather(*(self.post(chat("build")) for _ in range(130)))
        await wait_until(lambda: self.relay.limiter.snapshot()["nemotron"]["waiting"] == 129, 20)
        self.relay.limiter.set_limit("nemotron", 130)
        self.assertEqual({response.status_code for response in await requests}, {200})

    async def test_slot_is_returned_before_the_next_model_is_asked(self):
        seen = []

        async def answer(call: Call) -> None:
            seen.append(self.relay.limiter.snapshot()["nemotron"]["running"])
            await failing(nemotron=503)(call)

        self.upstream.answer = answer
        await self.start_relay()
        await self.post(chat("lead"))
        self.assertEqual(seen, [1, 0])

    async def test_disconnect_frees_the_slot(self):
        async def half_an_answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="a"))
            await call.closed.wait()

        await self.start_relay(parallel=1)
        for name, stream, answer in (
            ("before output", True, stay_silent),
            ("midstream", True, half_an_answer),
            ("not streaming", False, stay_silent),
        ):
            with self.subTest(name):
                self.upstream.answer = answer
                self.upstream.calls.clear()
                running = asyncio.create_task(self.post(chat("gemma", stream=stream)))
                await wait_until(lambda: len(self.upstream.calls) == 1)
                waiting = asyncio.create_task(self.post(chat("gemma", stream=stream)))
                await wait_until(lambda: self.relay.limiter.snapshot()["gemma"]["waiting"] == 1)
                waiting.cancel()
                await wait_until(lambda: self.relay.limiter.snapshot()["gemma"]["waiting"] == 0)
                running.cancel()
                await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 5)
                self.assertRegex((await self.record())["error"], "도구")
                self.assertEqual(len(self.upstream.calls), 1)
                self.assertEqual(self.relay.health._models["gemma"].failures, 0)

    async def test_disconnect_while_the_request_is_still_arriving(self):
        await self.start_relay()
        _, writer = await asyncio.open_connection("127.0.0.1", self.client.base_url.port)
        head = "POST /omo/v1/chat/completions HTTP/1.1\r\nhost: localhost\r\ncontent-type: application/json\r\n"
        writer.write(head.encode() + b'content-length: 1000\r\n\r\n{"model": ')
        await asyncio.sleep(0.1)
        self.assertEqual(self.relay.records.recent(1), [])
        writer.close()
        self.sent += 1
        self.assertRegex((await self.record())["error"], "도구")
        self.assertEqual(self.upstream.calls, [])

    async def test_stopping_the_relay_ends_open_streams(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content="a"))
            await call.closed.wait()

        self.upstream.answer = answer
        await self.start_relay()
        async with self.open(chat("gemma")) as response:
            self.assertEqual(response.status_code, 200)
            self.server.should_exit = True
            await asyncio.wait_for(self.serving, 10)
        self.assertEqual(self.slots_used(), 0)
        await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 5)
        logs = list((data_dir() / "logs").glob("*.jsonl"))
        self.assertEqual(len(logs[0].read_text("utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
