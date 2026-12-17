"""Tests for answers on their way back: Korean passes untouched, English is translated, the rest is not checked."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

from llmswitch import answercheck, exchange
from tests.fakes.fake_model_server import Call, delta, finish
from tests.server_helpers import chat, content_of, wait_until
from tests.translation_helpers import (
    CORRECTED,
    ENGLISH,
    HANGUL_RE,
    INSTRUCTION,
    KOREAN,
    QUESTION,
    TranslationCase,
    completion,
    system,
    to_korean,
    users,
)


class TestKoreanAnswers(TranslationCase):
    async def test_korean_stream_bytes_identical(self):
        events = [
            (delta(role="assistant", content=""), b"\n\n"),
            (delta(reasoning="생각"), b"\r\n\r\n: comment\n\n"),
            *((delta(content=KOREAN[start : start + 5]), b"\n\n") for start in range(0, len(KOREAN), 5)),
            (delta(content=" " + ENGLISH), b"\n\n"),
            (finish(), b"\n\n"),
        ]
        wire = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode() + end for event, end in events)
        wire += b"data: [DONE]\n\n"

        async def answer(call: Call) -> None:
            await call.start()
            for start in range(0, len(wire), 61):
                await call.chunk(wire[start : start + 61])
                await asyncio.sleep(0)

        self.answer = answer
        await self.start_relay()
        response = await self.post(chat("nemotron", QUESTION))
        self.assertEqual(response.content, wire)
        self.assertEqual((await self.record())["answer"], "korean")

    async def test_nothing_is_parsed_once_the_answer_is_known(self):
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            await call.start()
            for _ in range(50):
                await call.event(delta(reasoning="thinking"))
                await asyncio.sleep(0)
            await call.event(delta(content=KOREAN * 5))
            await go_on.wait()
            for _ in range(400):
                await call.event(delta(content="가나다"))
                await asyncio.sleep(0)
            await call.event(finish())
            await call.end()

        self.answer = answer
        await self.start_relay()
        with mock.patch.object(answercheck, "split_events", wraps=answercheck.split_events) as split:
            received = b""
            async with self.open(chat("nemotron", QUESTION)) as response:
                async for piece in response.aiter_bytes():
                    received += piece
                    if KOREAN.encode() in received:
                        go_on.set()
        self.assertEqual(content_of(received), KOREAN * 5 + "가나다" * 400)
        self.assertEqual(split.call_count, 1)  # the reasoning is not read either

    async def test_answer_that_may_not_be_judged_passes_at_once(self):
        tool_call = delta(tool_calls=[{"index": 0, "id": "c1", "function": {"name": "f", "arguments": "{}"}}])
        go_on = asyncio.Event()

        async def answer(call: Call) -> None:
            if not call.body["stream"]:
                return await call.reply(200, completion(ENGLISH, tool_calls=[{"id": "c1"}]))
            await call.start()
            await call.event(delta(content=ENGLISH * 3))
            await call.event(tool_call)
            await go_on.wait()
            await call.event(finish("tool_calls"))
            await call.end()

        self.answer = answer
        await self.start_relay()
        received = b""
        async with self.open(chat("nemotron", QUESTION)) as response:
            async for piece in response.aiter_bytes():
                received += piece
                if b"tool_calls" in received:
                    go_on.set()
        self.assertEqual(content_of(received), ENGLISH * 3)
        self.assertIn(json.dumps(tool_call).encode(), received)
        self.assertEqual((await self.record())["answer"], "not-checked")
        response = await self.post(chat("nemotron", QUESTION, stream=False))
        self.assertEqual(response.json()["choices"][0]["message"]["content"], ENGLISH)
        self.assertEqual((await self.record())["answer"], "not-checked")

    async def test_answers_that_are_not_checked(self):
        self.text = ENGLISH
        await self.start_relay()
        self.relay.state.set_role("quick", "nemotron")
        for model, fields in (
            ("quick", {}),
            ("build", {"response_format": {"type": "json_object"}}),
            ("build", {"n": 2}),
        ):
            for stream in (True, False):
                with self.subTest(model=model, fields=fields, stream=stream):
                    body = {**chat(model, QUESTION, stream=stream), **fields}
                    self.assertIn(ENGLISH[:30].encode(), (await self.post(body)).content)
                    self.assertEqual((await self.record())["answer"], "not-checked")
                    self.assertEqual(system(self.asked[-1]), INSTRUCTION)

    async def test_answer_korean_switched_off(self):
        self.text = ENGLISH
        await self.start_relay()
        with self.cfg_path.open("a", encoding="utf-8") as file:
            file.write("[translation]\nanswer_korean = false\n")
        response = await self.post(chat("nemotron", QUESTION))
        self.assertEqual(content_of(response.content), ENGLISH)
        self.assertEqual(system(self.asked[0]), "")
        self.assertNotRegex(users(self.asked[0])[0], HANGUL_RE)
        self.assertEqual((await self.record())["answer"], "not-checked")

    async def test_short_answer_is_not_judged(self):
        self.text = "OK"
        await self.start_relay()
        self.assertEqual(content_of((await self.post(chat("nemotron", QUESTION))).content), "OK")
        self.assertEqual((await self.record())["answer"], "not-checked")


class TestEnglishAnswers(TranslationCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.text = ENGLISH

    async def test_english_stream_translated(self):
        await self.start_relay()
        response = await self.post(chat("nemotron", QUESTION))
        self.assertTrue(content_of(response.content).startswith(CORRECTED))
        self.assertNotIn(b"Sure", response.content)
        *_, finished, usage, done, rest = response.content.split(b"\n\n")
        self.assertEqual(json.loads(finished[6:]), finish())
        self.assertIn(b'"completion_tokens"', usage)
        self.assertEqual((done, rest), (b"data: [DONE]", b""))
        record = await self.record()
        self.assertEqual((record["answer"], record["error"], record["out_tokens"]), ("corrected", "", 4))

    async def test_nonstreaming_english_corrected(self):
        await self.start_relay()
        data = (await self.post(chat("nemotron", QUESTION, stream=False))).json()
        self.assertTrue(data["choices"][0]["message"]["content"].startswith(CORRECTED))
        self.assertEqual((data["id"], data["usage"]), ("c1", {"completion_tokens": 7}))
        self.assertEqual((await self.record())["answer"], "corrected")
        self.text = KOREAN
        response = await self.post(chat("nemotron", QUESTION, stream=False))
        self.assertEqual(response.content, json.dumps(completion(KOREAN), ensure_ascii=False).encode())
        self.assertEqual((await self.record())["answer"], "korean")

    async def test_failed_correction_passes_the_english_on(self):
        async def translate(call: Call) -> None:
            await (self.translate_badly(call) if to_korean(call) else self.translate_well(call))

        self.translate = translate
        await self.start_relay()
        with self.assertLogs("llmswitch", "WARNING"):
            response = await self.post(chat("nemotron", QUESTION))
            self.assertEqual(content_of(response.content), ENGLISH)
            self.assertTrue(response.content.endswith(b"data: [DONE]\n\n"))
            self.assertEqual((await self.record())["answer"], "failed")
            response = await self.post(chat("nemotron", QUESTION, stream=False))
            self.assertEqual(response.json(), completion(ENGLISH))
            self.assertEqual((await self.record())["answer"], "failed")

    async def test_slot_is_free_and_the_tool_hears_something_while_correcting(self):
        slots = []

        async def translate(call: Call) -> None:
            if to_korean(call):
                slots.append(self.slots_used())
                await asyncio.sleep(0.25)
            await self.translate_well(call)

        async def answer(call: Call) -> None:
            await call.start()
            for _ in range(15):
                await call.event(delta(content=ENGLISH))
                await asyncio.sleep(0.02)  # it never falls silent, but the tool gets nothing
            await call.event(finish())
            await call.end()

        self.translate = translate
        self.answer = answer
        await self.start_relay()
        with mock.patch.object(exchange, "KEEPALIVE_S", 0.05):
            response = await self.post(chat("nemotron", QUESTION))
        self.assertEqual(slots, [0])
        self.assertIn(response.content.count(b": keep-alive\n\n"), range(6, 20))
        self.assertTrue(content_of(response.content).startswith(CORRECTED))

    async def test_hanging_up_while_correcting(self):
        async def translate(call: Call) -> None:
            await (self.translate_never(call) if to_korean(call) else self.translate_well(call))

        self.translate = translate
        await self.start_relay()
        asking = asyncio.create_task(self.post(chat("nemotron", QUESTION)))
        await wait_until(lambda: len(self.sources) == 2)
        asking.cancel()
        await asyncio.wait_for(self.upstream.calls[-1].closed.wait(), 2)
        self.assertRegex((await self.record())["error"], "도구")
        await wait_until(lambda: not self.pool()._requests)

    async def test_stream_that_breaks_while_it_is_held_back(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content=ENGLISH))
            await call.event(delta(content=ENGLISH * 3))
            await asyncio.sleep(0.05)
            if call.body["seed"]:
                await call.raw(b"0\r\n\r\n")
            else:
                call.drop()

        self.answer = answer
        await self.start_relay()
        for seed in (0, 1):
            with self.subTest(seed=seed):
                response = await self.post(chat("nemotron", QUESTION, seed=seed))
                self.assertEqual(content_of(response.content), ENGLISH * 4)
                last = response.content.split(b"\n\n")[-2]
                self.assertRegex(json.loads(last[6:])["error"]["message"], "끊")
                record = await self.record()
                self.assertRegex(record["error"], "끊")
                self.assertEqual(record["answer"], "not-checked")
        self.assertEqual(len(self.sources), 1)

    async def test_finished_stream_without_done_is_corrected_too(self):
        async def answer(call: Call) -> None:
            await call.start()
            await call.event(delta(content=ENGLISH * 3))
            await call.event(finish())
            await call.raw(b"0\r\n\r\n")

        self.answer = answer
        await self.start_relay()
        response = await self.post(chat("nemotron", QUESTION))
        self.assertTrue(content_of(response.content).startswith(CORRECTED))
        self.assertNotIn(b'"error"', response.content)
        self.assertEqual((await self.record())["answer"], "corrected")


if __name__ == "__main__":
    unittest.main()
