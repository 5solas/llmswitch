"""Tests for questions on their way to a model: which model gets English, and what the records say about it."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock

from llmswitch import answercheck
from llmswitch.config import Config, data_dir
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translation import Translation
from tests.fakes.fake_model_server import Call
from tests.server_helpers import chat, content_of, wait_until
from tests.translation_helpers import (
    ENGLISH,
    HANGUL_RE,
    INSTRUCTION,
    KOREAN,
    QUESTION,
    SECOND,
    TranslationCase,
    completion,
    system,
    users,
)


class TestQuestions(TranslationCase):
    async def test_only_marked_model_gets_english(self):
        await self.start_relay()
        for model in ("nemotron", "inkling", "gemma"):
            for stream in (True, False):
                with self.subTest(model=model, stream=stream):
                    body = chat(model, QUESTION, stream=stream)
                    body["messages"].insert(0, {"role": "developer", "content": "You are a coding agent."})
                    self.assertEqual((await self.post(body)).status_code, 200)
                    (sent,) = users(self.asked[-1])
                    record = await self.record()
                    if model == "nemotron":
                        self.assertTrue(sent.startswith("Translated "))
                        self.assertEqual(system(self.asked[-1]), "You are a coding agent.\n\n" + INSTRUCTION)
                        self.assertEqual(len(self.asked[-1].body["messages"]), 2)
                        self.assertEqual(record["input"], "translated" if stream else "cached")
                    else:
                        self.assertEqual((sent, system(self.asked[-1])), (QUESTION, "You are a coding agent."))
                        self.assertEqual((record["input"], record["answer"]), ("model-off", ""))
                    self.assertFalse(record["hangul_left"])
        self.assertEqual(self.sources, [QUESTION])
        (translator,) = (call for call in self.upstream.calls if call not in self.asked)
        self.assertEqual((translator.model, translator.headers["authorization"][:7]), ("gemma", "Bearer "))
        self.assertEqual(translator.body["reasoning_effort"], "none")

    async def test_shortening_a_conversation_is_never_translated(self):
        """A tool sends the conversation as one text or as it was, and looks for its own headings in the answer."""
        await self.start_relay()
        self.text = ENGLISH
        prompt = "Summarize the conversation above. Use the heading ## Objective."
        whole = "<conversation>\n[User]: %s\n\n[Assistant]: %s\n</conversation>\n\n%s" % (QUESTION, KOREAN, prompt)
        turns = [{"role": "user", "content": QUESTION}, {"role": "assistant", "content": KOREAN}]
        await self.converse(("lead", QUESTION))  # its translation is kept, but not used here either
        self.sources.clear()
        for messages in (
            [{"role": "user", "content": whole}],
            [*turns, {"role": "user", "content": prompt}],
            [{"role": "user", "content": QUESTION + "\n\n" + prompt}],
        ):
            messages = [{"role": "system", "content": "You are a coding agent."}, *messages]
            for stream in (True, False):
                with self.subTest(messages=len(messages), stream=stream):
                    response = await self.post({"model": "compact", "messages": messages, "stream": stream})
                    text = (
                        content_of(response.content) if stream else response.json()["choices"][0]["message"]["content"]
                    )
                    self.assertEqual(text, ENGLISH)
                    self.assertEqual(self.asked[-1].model, "nemotron")
                    self.assertEqual(self.asked[-1].body["messages"], messages)
                    record = await self.record()
                    self.assertEqual((record["role"], record["input"], record["answer"]), ("compact", "compaction", ""))
        self.assertEqual(self.sources, [])

    async def test_fallback_to_unmarked_model_sends_original(self):
        async def answer(call: Call) -> None:
            if call.model == "nemotron":
                return await call.reply(503, {"error": {"message": "down"}})
            await call.text(ENGLISH)

        self.answer = answer
        await self.start_relay()
        response = await self.post(chat("lead", QUESTION))
        self.assertEqual(content_of(response.content), ENGLISH)
        first, second = self.asked
        self.assertNotRegex(users(first)[0], HANGUL_RE)
        self.assertEqual((second.model, second.body["messages"]), ("inkling", chat("", QUESTION)["messages"]))
        record = await self.record()
        self.assertEqual((record["model"], record["input"], record["answer"]), ("inkling", "model-off", ""))

    async def test_cached_turns_same_english_after_switching_back(self):
        third = "세 번째 질문입니다."
        await self.start_relay()
        await self.converse(("nemotron", QUESTION), ("inkling", SECOND), ("nemotron", third))
        first, other, last = (users(call) for call in self.asked)
        self.assertEqual(other, [QUESTION, SECOND])
        self.assertEqual(last[:2], [first[0], SECOND])
        self.assertNotRegex(last[2], HANGUL_RE)
        record = await self.record()
        self.assertEqual((record["input"], record["history_uncached"], record["hangul_left"]), ("translated", 1, False))
        self.assertEqual(self.sources, [QUESTION, third])

    async def test_three_turns_stable_bytes(self):
        await self.start_relay()
        messages = [{"role": "system", "content": "You are a coding agent."}]
        turns = [("nemotron", question) for question in (QUESTION, SECOND, "세 번째 질문입니다.")]
        await self.converse(*turns, messages=messages)
        sent = [call.body["messages"] for call in self.asked]
        self.assertEqual(sent[1][:2], sent[0])
        self.assertEqual(sent[2][:4], sent[1])
        self.assertEqual(len(self.sources), 3)
        self.assertEqual((await self.record())["history_uncached"], 0)
        self.assertEqual([record["input"] for record in self.relay.records.recent(3)], ["translated"] * 3)

    async def test_toggle_one_model_leaves_others(self):
        await self.start_relay()
        self.relay.state.set_translate("inkling", True)
        self.relay.state.set_translate("nemotron", False)
        await self.post(chat("nemotron", QUESTION))
        await self.post(chat("inkling", QUESTION))
        self.assertEqual(users(self.asked[0]), [QUESTION])
        self.assertNotRegex(users(self.asked[1])[0], HANGUL_RE)
        await self.record()
        self.assertEqual([record["input"] for record in self.relay.records.recent(2)], ["translated", "model-off"])

    async def test_english_worker_prompt_makes_no_translator_call(self):
        self.text = ENGLISH
        await self.start_relay()
        with mock.patch.object(answercheck, "split_events", side_effect=AssertionError("nothing to check")):
            response = await self.post(chat("build", "Fix the parser in src/a.py and run the tests."))
        self.assertEqual(content_of(response.content), ENGLISH)
        self.assertEqual((self.sources, system(self.asked[0])), ([], ""))
        record = await self.record()
        self.assertEqual((record["input"], record["answer"], record["skipped"]), ("no-korean", "", 0))

    async def test_hangul_left_measured_on_sent_payload(self):
        async def quote(call: Call) -> None:
            source = call.body["messages"][1]["content"]
            await call.reply(200, completion('"%s"' % source))  # the quotes hide it from the translator's own check

        async def quote_first(call: Call) -> None:
            first = "첫 문단" in call.body["messages"][1]["content"]
            await (quote(call) if first else self.translate_well(call))

        self.translate = quote
        await self.start_relay()
        await self.post(chat("nemotron", QUESTION))
        record = await self.record()
        self.assertEqual((record["input"], record["hangul_left"]), ("hangul-left", True))
        with self.subTest("it is tried again"):
            self.translate = self.translate_well
            await self.post(chat("nemotron", QUESTION))
            self.assertEqual((await self.record())["input"], "translated")
        with self.subTest("quoted in the question itself"):
            await self.post(chat("nemotron", '버튼 글자를 "저장하고 닫기를 누르세요"로 바꾸고 알려 주세요.'))
            self.assertIn('"저장하고 닫기를 누르세요"', users(self.asked[-1])[0])
            record = await self.record()
            self.assertEqual((record["input"], record["hangul_left"]), ("translated", False))
        with self.subTest("one Korean paragraph among many"):
            self.translate = quote_first
            text = "이것이 첫 문단입니다.\n\nPlain English here.\n\n" + " ".join([SECOND] * 20)
            await self.post(chat("nemotron", text))
            record = await self.record()
            self.assertEqual((record["input"], record["hangul_left"]), ("hangul-left", True))
        with self.subTest("one paragraph of a long piece that was translated in one go"):

            async def forget_one(call: Call) -> None:
                text = " ".join(["Only these words are English, not all."] * 10)
                await call.reply(200, completion("%s\n\n첫 문단은 그대로 두었습니다.\n\n%s" % (text, text)))

            self.translate = forget_one
            await self.post(chat("nemotron", "\n\n".join([SECOND, QUESTION, SECOND] * 5)))
            record = await self.record()
            self.assertEqual((record["input"], record["hangul_left"]), ("hangul-left", True))

    async def test_intentional_korean_is_counted_not_reported(self):
        await self.start_relay()
        kept = "```\n# 주석은 그대로\n```\n\n<file path=a>\n문서 내용\n</file>\n\nPlease keep the label called 저장"
        await self.post(chat("nemotron", QUESTION + "\n\n" + kept))
        self.assertTrue(users(self.asked[0])[0].endswith(kept))
        record = await self.record()
        self.assertEqual((record["input"], record["skipped"], record["hangul_left"]), ("translated", 3, False))
        await self.post(chat("nemotron", "Please rename the label to 저장 in every file of this repository."))
        record = await self.record()
        self.assertEqual((record["input"], record["skipped"], record["hangul_left"]), ("no-korean", 1, False))

    async def test_pairs_kept_in_memory_only(self):
        await self.start_relay()
        with self.assertNoLogs("llmswitch"):
            for number in range(52):
                await self.post(chat("nemotron", "%d번째 비밀 질문입니다." % number, stream=False))
        pairs = self.relay.pairs.recent(100)
        self.assertEqual(len(pairs), 50)
        self.assertEqual((pairs[0]["source"], pairs[0]["tool"]), ("51번째 비밀 질문입니다.", "omo"))
        self.assertEqual((pairs[0]["english"], pairs[0]["model"]), (users(self.asked[-1])[0], "nemotron"))
        await self.stop_relay()
        for path in self.home.rglob("*"):
            if path.is_file() and not path.name.startswith("cache.sqlite3"):
                self.assertNotIn("비밀", path.read_text("utf-8"), path)
                self.assertNotIn("Translated", path.read_text("utf-8"), path)

    async def test_translations_survive_a_restart(self):
        await self.start_relay()
        await self.post(chat("nemotron", QUESTION))
        await self.stop_relay()
        self.assertTrue((data_dir() / "cache.sqlite3").is_file())
        await self.start_relay()
        self.sent = 0
        await self.post(chat("nemotron", QUESTION))
        self.assertEqual((await self.record())["input"], "cached")
        self.assertEqual(users(self.asked[0]), users(self.asked[1]))

    async def test_no_cache_file_without_a_marked_model(self):
        await self.start_relay()
        await self.post(chat("inkling", QUESTION))
        self.assertFalse((data_dir() / "cache.sqlite3").exists())

    async def test_odd_messages(self):
        await self.start_relay()
        parts = [{"type": "image_url", "image_url": {"url": "data:,"}}, {"type": "text"}, "x", 5]
        for messages in (
            None,
            "안녕하세요",
            [],
            [1, None, {"role": "user"}, {"content": "역할 없음"}],
            [{"role": "user", "content": parts}],
        ):
            with self.subTest(messages=messages):
                response = await self.post({"model": "nemotron", "messages": messages, "n": "2"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.asked[-1].body["messages"], messages)
                self.assertIn((await self.record())["input"], ("not-applicable", "no-korean"))


class TestMarkerAndReminder(TranslationCase):
    async def test_opt_out_turn(self):
        self.text = ENGLISH
        await self.start_relay()
        response = await self.post(chat("nemotron", "!en " + QUESTION))
        self.assertEqual(content_of(response.content), ENGLISH)
        self.assertEqual((self.sources, system(self.asked[0])), ([QUESTION], ""))
        record = await self.record()
        self.assertEqual((record["input"], record["answer"]), ("translated", "not-checked"))
        with self.subTest("the next turn is a normal one, with the same English before it"):
            messages = [{"role": "user", "content": "!en " + QUESTION}, {"role": "assistant", "content": ENGLISH}]
            await self.converse(("nemotron", SECOND), messages=messages)
            self.assertEqual(users(self.asked[1])[0], users(self.asked[0])[0])
            self.assertEqual(system(self.asked[1]), INSTRUCTION)

    async def test_marker_is_removed_for_every_model(self):
        await self.start_relay()
        reminder = "<system-reminder>\nToday is Monday.\n</system-reminder>\n\n"
        for model in ("inkling", "nemotron", "gemma"):
            for front in ("", reminder, "LLMSWITCH-TEST-0a1b "):
                with self.subTest(model=model, front=front):
                    await self.post(chat(model, front + "!en Say hello"))
                    self.assertEqual(users(self.asked[-1]), [front + "Say hello"])
        parts = [{"type": "text", "text": reminder}, {"type": "text", "text": "!en Say hello"}]
        await self.post({"model": "inkling", "messages": [{"role": "user", "content": parts}], "stream": True})
        self.assertEqual(users(self.asked[-1]), [[parts[0], {"type": "text", "text": "Say hello"}]])
        await self.post(chat("inkling", "Write !en here"))
        self.assertEqual(users(self.asked[-1]), ["Write !en here"])

    async def test_canary_and_reminder_survive(self):
        canary = "LLMSWITCH-TEST-0a1b2c3d4e5f"
        reminder = "<system-reminder>\nToday is Monday. 규칙입니다.\n</system-reminder>"
        await self.start_relay()
        for text in (
            "%s\n%s %s" % (reminder, canary, QUESTION),
            "%s %s %s" % (reminder, QUESTION, canary),
            "%s\n\n%s\n안녕하세요 반가워요" % (canary, reminder),
            "안녕 %s 세계" % canary,
            "알려 주세요(%s)를요." % canary,
        ):
            with self.subTest(text=text):
                await self.post(chat("nemotron", text))
                sent = users(self.asked[-1])[0]
                self.assertEqual(sent.count(canary), 1)
                self.assertEqual(reminder in sent, reminder in text)
                self.assertNotRegex(sent.replace(reminder, ""), HANGUL_RE)
                record = await self.record()
                self.assertEqual((record["canary"], record["input"]), (canary, "translated"))
        self.assertNotIn(canary, "".join(self.sources))

    async def test_reminder_in_a_part_of_its_own(self):
        await self.start_relay()
        reminder = "<system-reminder>규칙</system-reminder>"
        parts = [{"type": "text", "text": text} for text in (reminder, QUESTION)]
        await self.post({"model": "nemotron", "messages": [{"role": "user", "content": parts}], "stream": True})
        ((first, second),) = users(self.asked[0])
        self.assertEqual(first, parts[0])
        self.assertTrue(second["text"].startswith("Translated "))
        parts[0]["text"] += "\n" + SECOND
        await self.post({"model": "nemotron", "messages": [{"role": "user", "content": parts}], "stream": True})
        self.assertNotRegex(users(self.asked[1])[0][0]["text"].replace(reminder, ""), HANGUL_RE)


class TestTranslatorTrouble(TranslationCase):
    async def test_translator_failure_fails_open(self):
        self.translate = self.translate_badly
        await self.start_relay()
        with self.assertLogs("llmswitch", "WARNING") as logs:
            response = await self.post(chat("nemotron", QUESTION))
        self.assertEqual(content_of(response.content), KOREAN)
        self.assertEqual((users(self.asked[0]), system(self.asked[0])), ([QUESTION], INSTRUCTION))
        record = await self.record()
        self.assertEqual((record["status"], record["input"], record["error"]), (200, "failed", ""))
        self.assertIn("http-500", logs.output[0])
        self.assertNotIn("비밀", "".join(logs.output))
        self.assertNotIn("저장소", "".join(logs.output))

    async def test_slow_translator(self):
        self.translate = self.translate_never
        await self.start_relay(total_wait_s=5)
        with mock.patch.dict(DEFAULT_TRANSLATION["input"], {"timeout_s": 0.1}), self.assertLogs("llmswitch"):
            response = await self.post(chat("nemotron", QUESTION))
        self.assertEqual((response.status_code, users(self.asked[0])), (200, [QUESTION]))
        self.assertEqual((await self.record())["input"], "failed")

    async def test_tool_loop_reuses_failed_bytes(self):
        self.translate = self.translate_badly
        await self.start_relay()
        body = chat("nemotron", QUESTION)
        with self.assertLogs("llmswitch", "WARNING"):
            await self.post(body)
        self.translate = self.translate_well
        tool_call = {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}
        body["messages"] += [
            {"role": "assistant", "content": None, "tool_calls": [tool_call]},
            {"role": "tool", "tool_call_id": "c1", "content": "결과입니다"},
        ]
        await self.post(body)
        self.assertEqual(len(self.sources), 1)
        self.assertEqual([users(call) for call in self.asked], [[QUESTION], [QUESTION]])
        self.assertEqual(self.asked[1].body["messages"][2:], body["messages"][1:])
        record = await self.record()
        self.assertEqual((record["input"], record["history_uncached"]), ("not-applicable", 1))
        self.assertEqual((record["hangul_left"], record["answer"]), (False, "korean"))

    async def test_tool_loop_of_a_translated_question(self):
        await self.start_relay()
        body = chat("nemotron", QUESTION)
        await self.post(body)
        body["messages"] += [{"role": "assistant", "content": "x"}, {"role": "tool", "content": "결과입니다"}]
        await self.post(body)
        self.assertEqual(self.asked[1].body["messages"][:2], self.asked[0].body["messages"])
        record = await self.record()
        self.assertEqual((record["input"], record["history_uncached"]), ("cached", 0))
        self.assertEqual(len(self.relay.pairs.recent(50)), 1)

    async def test_tool_loop_of_a_half_translated_question(self):
        async def forget_one(call: Call) -> None:
            text = " ".join(["Only these words are English, not all."] * 10)
            await call.reply(200, completion("%s\n\n첫 문단은 그대로 두었습니다. %d" % (text, len(self.sources))))

        self.translate = forget_one
        await self.start_relay()
        question = "\n\n".join([SECOND, QUESTION] * 4)
        first = chat("nemotron", question)
        step = chat("nemotron", question)
        step["messages"] += [{"role": "assistant", "content": "x"}, {"role": "tool", "content": "결과입니다"}]
        await self.post(first)
        await self.post(step)
        sent = [users(call) for call in self.asked]
        self.assertIn("Only these words", sent[0][0])
        self.assertEqual(sent[1], sent[0])
        record = await self.record()
        self.assertEqual((record["input"], record["hangul_left"]), ("hangul-left", True))
        self.assertEqual((record["history_uncached"], len(self.sources)), (0, 1))
        for name, translate in (("no better", forget_one), ("failed", self.translate_badly)):
            with self.subTest("asked again, but the new translation is %s" % name):
                self.translate = translate
                tried = len(self.sources)
                await self.post(first)
                self.assertEqual(len(self.sources), tried + 1)
                self.assertEqual(users(self.asked[-1]), sent[0])
                self.assertEqual((await self.record())["input"], "hangul-left")
        with self.subTest("asked again and translated well"):
            self.translate = self.translate_well
            await self.post(first)
            self.assertNotRegex(users(self.asked[-1])[0], HANGUL_RE)
            self.assertEqual((await self.record())["input"], "translated")
            await self.post(step)
            self.assertEqual(users(self.asked[-1]), users(self.asked[-2]))

    async def test_breaker_stops_asking_a_dead_translator(self):
        self.translate = self.translate_badly
        await self.start_relay()
        with self.assertLogs("llmswitch", "WARNING"):
            for number in range(5):
                await self.post(chat("nemotron", "%s\n\nNext:\n\n%d번째로 다시 묻습니다." % (QUESTION, number)))
        self.assertEqual(len(self.sources), 6)  # both parts of a question fail, which counts once
        await self.record()
        self.assertEqual({record["input"] for record in self.relay.records.recent(5)}, {"failed"})

    async def test_translator_without_a_key(self):
        await self.start_relay()
        text = self.cfg_path.read_text("utf-8")
        server = '[providers.other]\nbase_url = "%s"\napi_key_env = "LLMSWITCH_TEST_UNSET"\n' % self.upstream.base_url
        text = text.replace("[models.gemma]\n", server + '[models.gemma]\nprovider = "other"\n')
        self.cfg_path.write_text(text, encoding="utf-8")
        with self.assertLogs("llmswitch", "WARNING") as logs:
            self.assertEqual((await self.post(chat("nemotron", QUESTION))).status_code, 200)
        self.assertIn("LLMSWITCH_TEST_UNSET", logs.output[0])
        self.assertEqual((self.sources, users(self.asked[0])), ([], [QUESTION]))
        self.assertEqual((await self.record())["input"], "failed")
        with self.subTest("the key is added"), mock.patch.dict(os.environ, {"LLMSWITCH_TEST_UNSET": "k2"}):
            await self.post(chat("nemotron", QUESTION))
            self.assertEqual((await self.record())["input"], "translated")
            self.assertEqual(self.upstream.calls[-2].headers["authorization"], "Bearer k2")

    async def test_broken_cache_is_survived(self):
        (data_dir() / "cache.sqlite3").mkdir(parents=True)
        await self.start_relay()
        with self.assertLogs("llmswitch", "WARNING"):
            await self.post(chat("nemotron", QUESTION))
        self.assertEqual((await self.record())["input"], "translated")

    async def test_half_a_surrogate_pair(self):
        await self.start_relay()
        content = json.dumps(chat("nemotron", QUESTION + " \ud83d")).encode("ascii")
        for expected in ("translated", "cached"):
            self.sent += 1
            headers = {"content-type": "application/json"}
            await self.client.post("/omo/v1/chat/completions", content=content, headers=headers)
            self.assertEqual((await self.record())["input"], expected)
        json.dumps(self.relay.pairs.recent(1), ensure_ascii=False).encode("utf-8")


class TestLostFacts(TranslationCase):
    async def test_the_question_stays_korean_when_numbers_or_names_are_lost(self):
        source = "타임아웃을 30초에서 45초로 바꾸고 retry_count는 건드리지 마."

        async def translate(call: Call) -> None:
            text = "Modify only this file and do not touch the other files."
            await call.reply(200, completion(text))

        self.translate = translate
        await self.start_relay()
        with self.assertLogs("llmswitch", "WARNING"):
            await self.post(chat("lead", source))
        self.assertEqual(users(self.asked[0]), [source])
        record = await self.record()
        self.assertEqual((record["input"], record["hangul_left"]), ("failed", True))
        self.assertEqual(len(self.sources), 2)


class TestTimeAndSlots(TranslationCase):
    def translate_after(self, seconds: float) -> None:
        async def translate(call: Call) -> None:
            await asyncio.sleep(seconds)
            await self.translate_well(call)

        self.translate = translate

    async def test_translating_holds_no_slot_and_is_not_the_models_time(self):
        slots = []

        async def translate(call: Call) -> None:
            slots.append(self.slots_used())
            await asyncio.sleep(0.35)
            await self.translate_well(call)

        self.translate = translate
        await self.start_relay(first_output_timeout_s=0.15, total_wait_s=5)
        self.assertEqual((await self.post(chat("lead", QUESTION))).headers["x-llmswitch-model"], "nemotron")
        self.assertEqual(slots, [0])
        record = await self.record()
        self.assertGreaterEqual(record["first_ms"], 340)
        self.assertLess(record["wait_ms"], 175)

    async def test_waiting_for_the_translator_is_shown_and_recorded(self):
        release = asyncio.Event()

        async def translate(call: Call) -> None:
            await release.wait()
            await self.translate_well(call)

        self.translate = translate
        await self.start_relay()
        asking = [asyncio.create_task(self.post(chat("build", "%d번 질문입니다." % n))) for n in range(6)]
        await wait_until(lambda: len(self.sources) == 4)
        await asyncio.sleep(0.2)
        status = (await self.client.get("/api/status")).json()
        waiting = {model["name"]: model["waiting"] for model in status["models"]}
        self.assertEqual(waiting, {"nemotron": 0, "gemma": 2, "inkling": 0})
        release.set()
        await asyncio.gather(*asking)
        await self.record()
        waits = sorted(record["wait_ms"] for record in self.relay.records.recent(6))
        self.assertLess(waits[3], 100)
        self.assertGreaterEqual(waits[4], 150)
        status = (await self.client.get("/api/status")).json()
        self.assertEqual({model["waiting"] for model in status["models"]}, {0})

    async def test_translating_counts_toward_the_total_wait(self):
        self.translate = self.translate_never
        await self.start_relay(total_wait_s=0.2)
        started = time.monotonic()
        with self.assertLogs("llmswitch", "WARNING"):
            response = await self.post(chat("lead", QUESTION))
        self.assertEqual(response.status_code, 503)
        self.assertLess(time.monotonic() - started, 2)

    async def test_a_long_wait_is_for_the_model_and_not_for_the_translator(self):
        given: list[float] = []
        to_english = Translation.to_english

        async def noted(self: Translation, cfg: Config, texts: list[str], until: float) -> tuple[dict[str, str], int]:
            given.append(until - time.monotonic())
            return await to_english(self, cfg, texts, until)

        await self.start_relay(total_wait_s=100)
        long = {"x-llmswitch-wait-s": "3600"}
        with mock.patch.object(Translation, "to_english", noted):
            for n, (stream, headers) in enumerate(((True, {}), (True, long), (False, {}), (False, long))):
                body = chat("nemotron", "%d번 질문입니다." % n) | {"stream": stream}
                self.assertEqual((await self.post(body, headers=headers)).status_code, 200)
        self.assertEqual([round(seconds, -1) for seconds in given], [50, 50, 300, 300])

    async def test_at_most_four_translations_at_a_time(self):
        self.translate_after(0.05)
        await self.start_relay()
        answers = await asyncio.gather(*(self.post(chat("build", "%d번 질문입니다." % n)) for n in range(16)))
        self.assertEqual({response.status_code for response in answers}, {200})
        self.assertEqual(self.upstream.peak["gemma"], 4)
        await self.record()
        self.assertEqual({record["input"] for record in self.relay.records.recent(16)}, {"translated"})

    async def test_waiting_for_the_translator_is_not_its_failure(self):
        self.translate_after(0.1)
        await self.start_relay()
        with mock.patch.dict(DEFAULT_TRANSLATION["input"], {"timeout_s": 0.5}):
            await asyncio.gather(*(self.post(chat("build", "%d번 질문입니다." % n)) for n in range(24)))
            await self.record()
            self.assertEqual({record["input"] for record in self.relay.records.recent(24)}, {"translated"})

    async def test_a_long_queue_leaves_the_model_time_and_the_translator_usable(self):
        self.translate_after(0.1)
        with mock.patch.dict(DEFAULT_TRANSLATION["input"], {"parallel": 2}):
            await self.start_relay(total_wait_s=1.5)
        with (
            mock.patch.dict(DEFAULT_TRANSLATION["input"], {"timeout_s": 0.5}),
            self.assertLogs("llmswitch", "WARNING") as logs,
        ):
            answers = await asyncio.gather(*(self.post(chat("build", "%d번 질문입니다." % n)) for n in range(36)))
            self.assertEqual({response.status_code for response in answers}, {200})
            await self.record()
            results = [record["input"] for record in self.relay.records.recent(36)]
            self.assertEqual(set(results), {"translated", "failed"})
            self.assertIn("밀려", logs.output[0])
            await self.post(chat("nemotron", QUESTION))
            self.assertEqual((await self.record())["input"], "translated")

    async def test_same_question_at_the_same_time_is_translated_once(self):
        self.translate_after(0.1)
        await self.start_relay()
        await asyncio.gather(*(self.post(chat("build", QUESTION)) for _ in range(6)))
        self.assertEqual(self.sources, [QUESTION])
        self.assertEqual(len({users(call)[0] for call in self.asked}), 1)

    async def test_second_marked_model_does_not_translate_again(self):
        async def answer(call: Call) -> None:
            await (call.reply(503, {}) if call.model == "nemotron" else call.text(KOREAN))

        self.answer = answer
        self.translate = self.translate_badly
        await self.start_relay()
        self.relay.state.set_translate("inkling", True)
        with self.assertLogs("llmswitch", "WARNING"):
            await self.post(chat("lead", QUESTION))
        self.assertEqual((len(self.sources), len(self.asked)), (1, 2))
        self.assertEqual((await self.record())["input"], "failed")

    async def test_hanging_up_while_translating(self):
        self.translate = self.translate_never
        await self.start_relay()
        asking = asyncio.create_task(self.post(chat("nemotron", QUESTION)))
        await wait_until(lambda: len(self.sources) == 1)
        asking.cancel()
        await asyncio.wait_for(self.upstream.calls[0].closed.wait(), 2)
        self.assertRegex((await self.record())["error"], "도구")
        self.assertEqual(self.asked, [])


class TestOldTextsLeave(TranslationCase):
    """The README promises that old questions go away, also while translation is off."""

    def make_file(self, rows: dict[str, float]) -> Path:
        """Each row gets its own source text, so a search of the bytes can tell old from recent."""
        path = data_dir() / "cache.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "CREATE TABLE translations (key TEXT PRIMARY KEY, direction TEXT NOT NULL, source TEXT NOT NULL,"
                " target TEXT NOT NULL, created REAL NOT NULL, used REAL NOT NULL)"
            )
            for key, used in rows.items():
                connection.execute(
                    "INSERT INTO translations VALUES (?, 'ko-en', ?, 'x', ?, ?)", (key, key + QUESTION, used, used)
                )
            connection.commit()
        return path

    def keys(self, path: Path) -> list[str]:
        with contextlib.closing(sqlite3.connect(path)) as connection:
            return [row[0] for row in connection.execute("SELECT key FROM translations ORDER BY key")]

    async def test_old_row_is_deleted_at_start_and_recent_one_stays(self):
        path = self.make_file({"old": time.time() - 31 * 86400, "recent": time.time() - 86400})
        await self.start_relay()
        await wait_until(lambda: self.keys(path) == ["recent"])
        # the relay still runs: the old text must be gone from the main file, not only from the log beside it
        self.assertNotIn(("old" + QUESTION).encode(), path.read_bytes())

    async def test_cleaning_does_not_keep_a_locked_file_as_memory(self):
        translation = Translation(mock.Mock())
        path = self.make_file({"old": time.time() - 31 * 86400})
        with mock.patch("llmswitch.translation.TranslationCache") as cache_class:
            cache_class.return_value.memory_fallback = True
            translation._clean_once(path)
        self.assertIsNone(translation._cache)
        cache_class.return_value.close.assert_called_once()

    async def test_cleaning_after_close_opens_nothing(self):
        translation = Translation(mock.Mock())
        path = self.make_file({"old": time.time() - 31 * 86400})
        translation.close()
        translation._clean_once(path)
        self.assertIsNone(translation._cache)

    async def test_missing_file_stays_missing(self):
        await self.start_relay()
        await self.stop_relay()
        self.assertFalse((data_dir() / "cache.sqlite3").exists())

    async def test_damaged_file_does_not_stop_the_relay(self):
        path = data_dir() / "cache.sqlite3"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"this is not a database" * 100)
        await self.start_relay()
        self.assertEqual((await self.client.get("/health")).status_code, 200)


if __name__ == "__main__":
    unittest.main()
