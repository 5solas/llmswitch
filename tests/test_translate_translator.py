"""Tests for the Gemma translator client, validation, chunking and circuit breaker."""

from __future__ import annotations

import asyncio
import copy
import re
import socket
import threading
import time
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import httpx

from llmswitch.translate.common import build_request_body
from llmswitch.translate.defaults import DEFAULT_TRANSLATION
from llmswitch.translate.mask import mask, split_chunks
from llmswitch.translate.translator import SYSTEM_PROMPTS, Translator, polarity_ok, strip_thought
from tests.fakes.fake_openai_server import FakeOpenAIServer
from tests.helpers import make_spec


def _make_translation(**overrides: Any) -> dict[str, Any]:
    config = copy.deepcopy(DEFAULT_TRANSLATION)
    for section, values in overrides.items():
        if isinstance(values, dict) and isinstance(config.get(section), dict):
            config[section].update(values)
        else:
            config[section] = values
    return config


def _completion(content: str | None, *, finish_reason: str = "stop", model: str = "gemma-4-26b") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
    }


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class TestTranslator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # The debug mode of asyncio keeps the stack of every task and callback; checking the files for changes on each
        # of them takes most of the time of a test. The files do not change while the tests run.
        self.enterContext(patch("linecache.checkcache"))

    async def test_request_body(self) -> None:
        source = "`a.py` 파일의 버그를 고쳐 주세요"
        expected_masked = mask(source, "ko-en").text

        with FakeOpenAIServer(responder=lambda body: _completion("Please fix the bug in ⟦0⟧.")) as server:
            spec = make_spec(server.base_url, model_id="gemma-4-custom", output=4096, sampling={"top_p": 0.9})
            translation = _make_translation(input={"temperature": 0.2})

            async with httpx.AsyncClient(trust_env=False) as client:
                with_key = Translator(spec, translation, client, api_key="k")
                result_with_key = await with_key.translate(source, "ko-en", time.monotonic() + 10.0)
                self.assertTrue(result_with_key.ok)

                without_key = Translator(spec, translation, client, api_key=None)
                result_without_key = await without_key.translate(source, "ko-en", time.monotonic() + 10.0)
                self.assertTrue(result_without_key.ok)

        self.assertEqual(len(server.requests), 2)
        request_body = server.requests[0]
        self.assertEqual(request_body["model"], spec.model_id)
        self.assertIs(request_body["stream"], False)
        self.assertEqual(request_body["reasoning_effort"], "none")
        self.assertNotIn("chat_template_kwargs", request_body)
        template = replace(spec, thinking_style="template", thinking="high")
        self.assertEqual(
            build_request_body(template, {}, source, "ko-en")["chat_template_kwargs"], {"enable_thinking": False}
        )
        self.assertEqual(request_body["temperature"], 0.2)
        self.assertEqual(request_body["max_tokens"], spec.output)
        self.assertEqual(request_body["top_p"], 0.9)
        self.assertEqual(
            request_body["messages"],
            [
                {"role": "system", "content": SYSTEM_PROMPTS["ko-en"]},
                {"role": "user", "content": expected_masked},
            ],
        )

        self.assertEqual(server.request_headers[0].get("authorization"), "Bearer k")
        self.assertNotIn("authorization", server.request_headers[1])

    async def test_server_that_refuses_the_thinking_switch_is_asked_without_it(self) -> None:
        refused = {"reasoning_effort": "none"}

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            if refused.items() <= body.items():
                return {"_status": 400}
            return _completion("Fix the bug")

        with FakeOpenAIServer(responder=responder) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), _make_translation(), client, api_key=None)
                for _ in range(2):
                    result = await translator.translate("버그를 고쳐", "ko-en", time.monotonic() + 10.0)
                    self.assertEqual((result.ok, result.text), (True, "Fix the bug"))
        switches = [body.get("reasoning_effort") for body in server.requests]
        self.assertEqual(switches, ["none", None, None])  # it is not asked the refused way again

    async def test_half_a_surrogate_pair_is_not_a_failed_connection(self) -> None:
        with FakeOpenAIServer(responder=lambda body: _completion("Fix the bug")) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), _make_translation(), client, api_key=None)
                result = await translator.translate("버그를 고쳐 \ud83d", "ko-en", time.monotonic() + 10.0)
        self.assertEqual((result.ok, result.text), (True, "Fix the bug"))

    async def test_parallel_limit_holds_for_all_calls_together(self) -> None:
        running: list[int] = [0, 0]
        lock = threading.Lock()

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            with lock:
                running[0] += 1
                running[1] = max(running)
            time.sleep(0.05)
            with lock:
                running[0] -= 1
            return _completion("Fix the bug")

        with FakeOpenAIServer(responder=responder) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translation = _make_translation(input={"parallel": 2})
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                deadline = time.monotonic() + 10.0
                calls = (
                    translator.translate("버그 %s 고쳐" % chr(ord("가") + number), "ko-en", deadline)
                    for number in range(8)
                )
                results = await asyncio.gather(*calls)
        self.assertTrue(all(result.ok for result in results))
        self.assertEqual(running[1], 2)

    async def test_strips_empty_thought_block(self) -> None:
        self.assertEqual(strip_thought("<|channel>thought\n<channel|>Fix the bug."), "Fix the bug.")

        with FakeOpenAIServer(
            responder=lambda body: _completion("<|channel>thought\n<channel|>Fix the bug.")
        ) as server:
            spec = make_spec(server.base_url)
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(spec, _make_translation(), client, api_key=None)
                result = await translator.translate("버그를 고쳐 줘.", "ko-en", time.monotonic() + 10.0)

        self.assertTrue(result.ok)
        self.assertEqual(result.text, "Fix the bug.")

    async def test_restores_placeholders(self) -> None:
        source = "`a.py` 고쳐"

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            user_text = body["messages"][1]["content"]
            self.assertIn("⟦0⟧", user_text)
            self.assertNotIn("`a.py`", user_text)
            return _completion("Fix ⟦0⟧")

        with FakeOpenAIServer(responder=responder) as server:
            spec = make_spec(server.base_url)
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(spec, _make_translation(), client, api_key=None)
                result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)

        self.assertTrue(result.ok)
        self.assertEqual(result.text, "Fix `a.py`")

    async def test_validation_failures(self) -> None:
        cases: list[tuple[str, str, str, dict[str, Any]]] = [
            (
                "empty",
                "버그를 고쳐 주세요",
                "empty",
                {"responder": lambda body: _completion("   ")},
            ),
            (
                "placeholder",
                "`a.py` 고쳐",
                "placeholder",
                {"responder": lambda body: _completion("Fix the file")},
            ),
            (
                "language",
                "이 버그를 고쳐 주세요",
                "language",
                {"responder": lambda body: _completion("이 버그를 고쳐 주세요")},
            ),
            (
                "length",
                "이 파일의 모든 함수를 검토하고 잘못된 로직을 수정해 주세요.",
                "length",
                {"responder": lambda body: _completion("Fix.")},
            ),
            (
                "truncated",
                "버그를 고쳐 주세요",
                "truncated",
                {"responder": lambda body: _completion("Please fix the bug", finish_reason="length")},
            ),
            (
                "http-500",
                "버그를 고쳐 주세요",
                "http-500",
                {"fail_status": 500},
            ),
        ]

        with FakeOpenAIServer() as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                for name, source, expected_reason, server_kwargs in cases:
                    with self.subTest(case=name):
                        translator = Translator(make_spec(server.base_url), _make_translation(), client, api_key=None)
                        server.responder = server_kwargs.get("responder")  # one server, set up for each case
                        server.fail_status = server_kwargs.get("fail_status")
                        result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)
                        self.assertFalse(result.ok)
                        self.assertEqual(result.reason, expected_reason)
                        self.assertEqual(result.text, source)

                with self.subTest(case="connect"):
                    closed_port = _unused_loopback_port()
                    source = "버그를 고쳐 주세요"
                    spec = make_spec("http://127.0.0.1:%d/v1" % closed_port)
                    translator = Translator(spec, _make_translation(), client, api_key=None)
                    result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.reason, "connect")
                    self.assertEqual(result.text, source)

                with self.subTest(case="en-ko-language"):
                    source = "Please fix the bug in this function."
                    server.responder = lambda body: _completion("Please fix the bug.")
                    server.fail_status = None
                    translator = Translator(make_spec(server.base_url), _make_translation(), client, api_key=None)
                    result = await translator.translate(source, "en-ko", time.monotonic() + 10.0)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.reason, "language")
                    self.assertEqual(result.text, source)

    async def test_language_check_ignores_masked_quotes(self) -> None:
        source = '"저장" 버튼 라벨을 바꿔'

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            user_text = body["messages"][1]["content"]
            self.assertIn("⟦0⟧", user_text)
            return _completion("Change the ⟦0⟧ button label")

        with FakeOpenAIServer(responder=responder) as server:
            spec = make_spec(server.base_url)
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(spec, _make_translation(), client, api_key=None)
                result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)

        self.assertTrue(result.ok)
        self.assertEqual(result.text, 'Change the "저장" button label')

    async def test_polarity(self) -> None:
        cases: list[tuple[str, str, bool, bool, str]] = [
            ("X는 고치지 마", "Fix X", True, False, "polarity"),
            ("X는 고치지 마", "Do not fix X", True, True, ""),
            ("Y만 바꿔", "Change Y", True, False, "polarity"),
            ("Y만 바꿔", "Change only Y", True, True, ""),
            ("만들어 줘", "Make it", True, True, ""),
            ("X는 고치지 마", "Fix X", False, True, ""),
            ("10만 건을 처리해 줘", "Process 100,000 items", True, True, ""),
            ("잘못하면 데이터가 날아가니 백업해 줘", "If done wrong, data is lost, so back up", True, True, ""),
            ("그만 해", "Stop it", True, True, ""),
            ("버그만 고쳐", "Fix the bug", True, False, "polarity"),
        ]

        self.assertFalse(polarity_ok("X는 고치지 마", "Fix X"))
        self.assertTrue(polarity_ok("X는 고치지 마", "Do not fix X"))
        self.assertFalse(polarity_ok("Y만 바꿔", "Change Y"))
        self.assertTrue(polarity_ok("Y만 바꿔", "Change only Y"))
        self.assertTrue(polarity_ok("만들어 줘", "Make it"))
        self.assertTrue(polarity_ok("10만 건을 처리해 줘", "Process 100,000 items"))
        self.assertTrue(polarity_ok("잘못하면 데이터가 날아가니 백업해 줘", "If done wrong, data is lost, so back up"))
        self.assertTrue(polarity_ok("그만 해", "Stop it"))
        self.assertFalse(polarity_ok("버그만 고쳐", "Fix the bug"))
        for kept in (
            "Leave X unchanged",
            "Leave X as is.",
            "Leave X as-is",
            "Leave X as-is and fix Y",
            "Keep X as-is, please.",
            "Leave X as it is and fix Y",
            "Leave the X lines as they are",
            "Leave X untouched",
            "Keep X intact",
            "Keep X the same",
            "Keep the value of X exactly the same",
        ):
            with self.subTest(kept=kept):
                self.assertTrue(polarity_ok("X는 고치지 마", kept))
        for limited in ("Restrict the search to X", "The search is restricted to X.", "Fix everything but X"):
            with self.subTest(limited=limited):
                self.assertTrue(polarity_ok("X 안에서만 검색해", limited))
        for other in ("Search the restricted folder X", "Search everything, but start with X", "Raise the limit to X"):
            with self.subTest(other=other):
                self.assertFalse(polarity_ok("X 안에서만 검색해", other))
        for other in (
            "Fix X, as is common",
            "Fix the as-is copy of X",
            "Keep X. Use the same name for Y",
            "Fix X the same way",
        ):
            with self.subTest(other=other):
                self.assertFalse(polarity_ok("X는 고치지 마", other))

        async with httpx.AsyncClient(trust_env=False) as client:
            for source, reply, check_enabled, expect_ok, expect_reason in cases:
                with self.subTest(source=source, reply=reply, polarity_check=check_enabled):
                    with FakeOpenAIServer(responder=lambda body, r=reply: _completion(r)) as server:
                        translation = _make_translation(input={"polarity_check": check_enabled})
                        translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                        result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)
                    self.assertEqual(result.ok, expect_ok)
                    self.assertEqual(result.reason, expect_reason)
                    if expect_ok:
                        self.assertEqual(result.text, reply)
                    else:
                        self.assertEqual(result.text, source)

    async def _answered(self, source: str, *answers: str, **settings: Any) -> tuple[Any, list[dict[str, Any]]]:
        """The result when the translator gives these answers one after the other, and what it was asked."""
        left = list(answers)
        with FakeOpenAIServer(responder=lambda body: _completion(left.pop(0))) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translation = _make_translation(input=settings)
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)
        self.assertEqual(left, [])
        return result, server.requests

    async def test_lost_numbers_and_names_get_one_more_try(self) -> None:
        source = "타임아웃을 30초에서 45초로 바꾸고 retry_count는 건드리지 마."
        bad = "Modify only this file and do not touch the other files."
        good = "Change the timeout from 30 to 45 seconds and do not touch retry_count."
        with self.subTest("the second answer has them"):
            result, requests = await self._answered(source, bad, good)
            self.assertEqual((result.ok, result.text), (True, good))
            self.assertEqual(requests[0]["messages"][0]["content"], SYSTEM_PROMPTS["ko-en"])
            hint = requests[1]["messages"][0]["content"].removeprefix(SYSTEM_PROMPTS["ko-en"])
            for lost in ("30", "45", "retry_count"):
                self.assertIn(lost, hint)
            self.assertEqual(requests[1]["messages"][1], requests[0]["messages"][1])
        with self.subTest("it has not"):
            result, requests = await self._answered(source, bad, bad)
            self.assertEqual((result.ok, result.reason, result.text), (False, "facts", source))
            self.assertEqual(len(requests), 2)
        with self.subTest("the second one is empty"):
            result, _ = await self._answered(source, bad, " ")
            self.assertEqual((result.ok, result.reason), (False, "facts"))
        with self.subTest("a correct answer is asked for once"):
            result, requests = await self._answered(source, good)
            self.assertEqual((result.ok, len(requests)), (True, 1))
        with self.subTest("only the part that lost something is asked again"):
            answers = {"30개를 골라": ["Choose some", "Choose 30"], "버그를 고쳐": ["Fix the bug"]}
            with FakeOpenAIServer(
                responder=lambda body: _completion(answers[body["messages"][1]["content"]].pop(0))
            ) as server:
                async with httpx.AsyncClient(trust_env=False) as client:
                    translation = _make_translation(input={"chunk_chars": 5})
                    translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                    parts = "30개를 골라\n\n버그를 고쳐"
                    result = await translator.translate(parts, "ko-en", time.monotonic() + 10.0)
            self.assertEqual((result.ok, result.text), (True, "Choose 30\n\nFix the bug"))

    async def test_long_input_chunked_and_deadline(self) -> None:
        paragraph = "한국어 문단 내용입니다. 번역기가 이 문단을 영어로 바꿉니다. " * 10
        paragraphs = ["문단 %03d: %s" % (index, paragraph) for index in range(120)]
        long_text = "\n\n".join(paragraphs)
        self.assertGreaterEqual(len(long_text.encode("utf-8")), 100_000)

        chunk_chars = 4000
        parallel = 3
        expected_chunks = split_chunks(mask(long_text, "ko-en").text, chunk_chars)
        self.assertGreater(len(expected_chunks), parallel * 2)

        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0

        def fast_responder(body: dict[str, Any]) -> dict[str, Any]:
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                if in_flight > max_in_flight:
                    max_in_flight = in_flight
            try:
                time.sleep(0.015)
                user_text = body["messages"][1]["content"]
                numbers = " ".join(re.findall(r"(?<!⟦)\d+", user_text))
                return _completion("Translated chunk: %s. " % numbers + "english " * (len(user_text) // 16 + 1))
            finally:
                with lock:
                    in_flight -= 1

        with FakeOpenAIServer(responder=fast_responder) as server:
            translation = _make_translation(input={"chunk_chars": chunk_chars, "parallel": parallel})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                result = await translator.translate(long_text, "ko-en", time.monotonic() + 30.0)

        self.assertTrue(result.ok, msg=result.reason)
        self.assertEqual(len(server.requests), len(expected_chunks))
        self.assertLessEqual(max_in_flight, parallel)
        self.assertEqual(len(result.text.split("\n\n")), len(expected_chunks))

        ended = threading.Event()  # the slow translator is let go when the call has ended

        def slow_responder(body: dict[str, Any]) -> dict[str, Any]:
            ended.wait(0.4)
            return _completion("Slow English translation text for chunk.")

        timeout_s = 0.2
        with FakeOpenAIServer(responder=slow_responder) as server:
            translation = _make_translation(input={"chunk_chars": chunk_chars, "parallel": parallel})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                started = time.monotonic()
                timed_out = await translator.translate(long_text, "ko-en", started + timeout_s)
                elapsed = time.monotonic() - started
                ended.set()

        self.assertFalse(timed_out.ok)
        self.assertEqual(timed_out.reason, "timeout")
        self.assertEqual(timed_out.text, long_text)
        self.assertLess(len(server.requests), len(expected_chunks))
        self.assertLess(elapsed, timeout_s + 1.0)

    async def test_breaker(self) -> None:
        clock = [100.0]
        should_fail = [True]
        failures: list[str] = []

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            if should_fail[0]:
                return _completion("")
            return _completion("Please fix the bug.")

        with FakeOpenAIServer(responder=responder) as server:
            translation = _make_translation(input={"breaker_failures": 3, "breaker_s": 60})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                translator.on_failure = failures.append

                with patch("llmswitch.translate.translator._now", side_effect=lambda: clock[0]):
                    for _ in range(3):
                        result = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                        self.assertFalse(result.ok)
                        self.assertEqual(result.reason, "empty")

                    self.assertEqual(len(server.requests), 3)
                    self.assertTrue(translator.breaker_open(clock[0]))

                    blocked = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    self.assertFalse(blocked.ok)
                    self.assertEqual(blocked.reason, "circuit-open")
                    self.assertEqual(len(server.requests), 3)

                    clock[0] += 60.0
                    self.assertFalse(translator.breaker_open(clock[0]))
                    should_fail[0] = False

                    recovered = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    self.assertTrue(recovered.ok)
                    self.assertEqual(recovered.text, "Please fix the bug.")
                    self.assertEqual(len(server.requests), 4)

                    # Failure count was reset on success, so two failures do not reopen the breaker.
                    should_fail[0] = True
                    for _ in range(2):
                        res = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                        self.assertFalse(res.ok)
                    self.assertFalse(translator.breaker_open(clock[0]))
                    self.assertEqual(len(server.requests), 6)

        self.assertEqual(failures[:4], ["empty", "empty", "empty", "circuit-open"])

    async def test_en_ko_masks_markup(self) -> None:
        source = (
            "<think>internal reasoning</think>\n"
            "Here is the patch:\n"
            "@@ -1,2 +1,2 @@\n"
            "-old_value = 1\n"
            "+new_value = 2\n"
            "Done."
        )

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            self.assertEqual(body["messages"][0]["content"], SYSTEM_PROMPTS["en-ko"])
            user_text = body["messages"][1]["content"]
            self.assertNotIn("<think>", user_text)
            self.assertNotIn("internal reasoning", user_text)
            self.assertNotIn("-old_value = 1", user_text)
            self.assertNotIn("+new_value = 2", user_text)
            self.assertIn("⟦0⟧", user_text)
            self.assertIn("⟦1⟧", user_text)
            return _completion("⟦0⟧\n패치 내용입니다:\n⟦1⟧\n완료되었습니다.")

        with FakeOpenAIServer(responder=responder) as server:
            spec = make_spec(server.base_url)
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(spec, _make_translation(), client, api_key=None)
                result = await translator.translate(source, "en-ko", time.monotonic() + 10.0)

        self.assertTrue(result.ok, msg=result.reason)
        self.assertIn("<think>internal reasoning</think>", result.text)
        self.assertIn("@@ -1,2 +1,2 @@\n-old_value = 1\n+new_value = 2", result.text)
        self.assertIn("패치 내용입니다:", result.text)

    async def test_translate_many_deduplicates_and_respects_parallel(self) -> None:
        texts = ["첫 번째 문장을 고쳐 주세요", "두 번째 문장을 고쳐 주세요", "첫 번째 문장을 고쳐 주세요"]

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            user_text = body["messages"][1]["content"]
            if "첫 번째" in user_text:
                return _completion("Please fix the first sentence.")
            return _completion("Please fix the second sentence.")

        with FakeOpenAIServer(responder=responder) as server:
            spec = make_spec(server.base_url)
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(spec, _make_translation(), client, api_key=None)
                results = await translator.translate_many(texts, "ko-en", time.monotonic() + 10.0)

        self.assertEqual(len(server.requests), 2)
        self.assertTrue(results[texts[0]].ok)
        self.assertEqual(results[texts[0]].text, "Please fix the first sentence.")
        self.assertTrue(results[texts[1]].ok)
        self.assertEqual(results[texts[1]].text, "Please fix the second sentence.")

    async def test_breaker_counts_per_request_in_translate_many(self) -> None:
        failures: list[str] = []
        with FakeOpenAIServer(responder=lambda body: _completion("")) as server:
            translation = _make_translation(input={"breaker_failures": 3, "breaker_s": 60})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                translator.on_failure = failures.append
                results = await translator.translate_many(["가", "나", "다", "라"], "ko-en", time.monotonic() + 10.0)

        self.assertEqual(len(results), 4)
        for text, result in results.items():
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "empty")
            self.assertEqual(result.text, text)
        self.assertEqual(translator._consecutive_failures, 1)
        self.assertFalse(translator.breaker_open(time.monotonic()))
        self.assertEqual(failures, ["empty"])

    async def test_validation_failures_do_not_trip_breaker(self) -> None:
        with FakeOpenAIServer(responder=lambda body: _completion("Fix X")) as server:
            translation = _make_translation(input={"breaker_failures": 3, "breaker_s": 60})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                for _ in range(3):
                    result = await translator.translate("X는 고치지 마", "ko-en", time.monotonic() + 10.0)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.reason, "polarity")

                self.assertEqual(translator._consecutive_failures, 0)
                self.assertFalse(translator.breaker_open(time.monotonic()))

                fourth = await translator.translate("X는 고치지 마", "ko-en", time.monotonic() + 10.0)
                self.assertFalse(fourth.ok)
                self.assertEqual(fourth.reason, "polarity")

        self.assertEqual(len(server.requests), 4)

    async def test_breaker_half_open_single_trial(self) -> None:
        clock = [100.0]
        gate = threading.Event()
        started = threading.Event()
        trial_reply = [""]

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            started.set()
            gate.wait(timeout=5.0)
            return _completion(trial_reply[0])

        with FakeOpenAIServer(responder=responder) as server:
            translation = _make_translation(input={"breaker_failures": 2, "breaker_s": 60})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)

                with patch("llmswitch.translate.translator._now", side_effect=lambda: clock[0]):
                    gate.set()
                    for _ in range(2):
                        res = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                        self.assertFalse(res.ok)
                        self.assertEqual(res.reason, "empty")
                    self.assertTrue(translator.breaker_open(clock[0]))
                    self.assertEqual(len(server.requests), 2)

                    # Advance past cooldown; first concurrent call is the sole trial and fails -> reopens.
                    clock[0] += 60.0
                    gate.clear()
                    started.clear()
                    trial_reply[0] = ""

                    task_trial = asyncio.create_task(
                        translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    )
                    await asyncio.to_thread(started.wait, 5.0)
                    self.assertTrue(translator.breaker_open(clock[0]))

                    concurrent_a, concurrent_b = await asyncio.gather(
                        translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0),
                        translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0),
                    )
                    self.assertFalse(concurrent_a.ok)
                    self.assertEqual(concurrent_a.reason, "circuit-open")
                    self.assertFalse(concurrent_b.ok)
                    self.assertEqual(concurrent_b.reason, "circuit-open")
                    self.assertEqual(len(server.requests), 3)

                    gate.set()
                    failed_trial = await task_trial
                    self.assertFalse(failed_trial.ok)
                    self.assertEqual(failed_trial.reason, "empty")
                    self.assertTrue(translator.breaker_open(clock[0] + 59.0))
                    self.assertFalse(translator.breaker_open(clock[0] + 60.0))

                    # Advance past second cooldown; sole trial succeeds -> closes breaker.
                    clock[0] += 60.0
                    gate.clear()
                    started.clear()
                    trial_reply[0] = "Please fix the bug."

                    task_trial2 = asyncio.create_task(
                        translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    )
                    await asyncio.to_thread(started.wait, 5.0)

                    concurrent_c = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    self.assertFalse(concurrent_c.ok)
                    self.assertEqual(concurrent_c.reason, "circuit-open")
                    self.assertEqual(len(server.requests), 4)

                    gate.set()
                    ok_trial = await task_trial2
                    self.assertTrue(ok_trial.ok)
                    self.assertEqual(ok_trial.text, "Please fix the bug.")
                    self.assertFalse(translator.breaker_open(clock[0]))
                    self.assertEqual(translator._consecutive_failures, 0)

                    after = await translator.translate("버그를 고쳐 주세요", "ko-en", clock[0] + 10.0)
                    self.assertTrue(after.ok)
                    self.assertEqual(len(server.requests), 5)

    async def _burst(self, seconds: float, count: int, deadline_s: float, **settings: Any) -> tuple[Any, list[str]]:
        """Many translations at once by a translator that takes ``seconds`` for each."""
        done = threading.Event()  # set when all calls ended: a translator that is still working then answers

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            done.wait(seconds)
            return _completion("Fix the bug")

        with FakeOpenAIServer(responder=responder) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translation = _make_translation(input={"parallel": 2, **settings})
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                deadline = time.monotonic() + deadline_s
                calls = (
                    translator.translate("버그 %s 고쳐" % chr(ord("가") + number), "ko-en", deadline)
                    for number in range(count)
                )
                try:
                    results = await asyncio.gather(*calls)
                finally:
                    done.set()
        return translator, [result.reason for result in results]

    async def test_time_limit_starts_with_the_call(self) -> None:
        translator, reasons = await self._burst(0.1, 12, 10.0, timeout_s=0.5)
        self.assertEqual(set(reasons), {""})
        self.assertEqual(translator._consecutive_failures, 0)

    async def test_time_in_the_queue_is_counted_once_and_without_the_own_work(self) -> None:
        def slow(body: dict[str, Any]) -> dict[str, Any]:
            time.sleep(0.3)
            return _completion("Fix the bug.")

        with FakeOpenAIServer(responder=slow) as server:
            async with httpx.AsyncClient(trust_env=False) as client:
                translation = _make_translation(input={"parallel": 1})
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                deadline = time.monotonic() + 10.0
                # The second piece waits for the first one of the same question, which is work and no queue.
                both = await translator.translate_many(["버그를 고쳐", "오류를 고쳐"], "ko-en", deadline)
                self.assertTrue(all(result.queued_ms < 250 for result in both.values()), both)

                first = asyncio.create_task(translator.translate("가게", "ko-en", deadline))
                await asyncio.sleep(0.05)
                second = asyncio.create_task(translator.translate_many(["나무", "다리"], "ko-en", deadline))
                late = await translator.translate("라면", "ko-en", time.monotonic() + 0.1)
                queued = [result.queued_ms for result in (await second).values()]
                await first
        self.assertEqual(late.reason, "busy")
        self.assertGreaterEqual(late.queued_ms, 90)
        self.assertEqual(len(set(queued)), 1)
        self.assertTrue(100 <= queued[0] < 450, queued)

    async def test_waiting_is_not_a_failure_of_the_translator(self) -> None:
        translator, reasons = await self._burst(0.15, 12, 0.5, timeout_s=5)
        self.assertEqual(set(reasons), {"", "busy"})
        self.assertFalse(translator.breaker_open(time.monotonic()))

    async def test_queue_ends_when_the_breaker_opens(self) -> None:
        started = time.monotonic()
        translator, reasons = await self._burst(5.0, 20, 10.0, timeout_s=0.2)
        self.assertTrue(translator.breaker_open(time.monotonic()))
        self.assertEqual(set(reasons), {"timeout", "circuit-open"})
        self.assertLess(time.monotonic() - started, 3)

    async def test_trial_that_never_reached_the_translator_proves_nothing(self) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse), trust_env=False) as client:
            slots = asyncio.Semaphore(1)
            spec = make_spec("http://127.0.0.1:1/v1")
            translation = _make_translation(input={"breaker_failures": 1, "breaker_s": 0.1})
            translator = Translator(spec, translation, client, None, slots)
            self.assertEqual((await translator.translate("가", "ko-en", time.monotonic() + 10)).reason, "connect")
            await asyncio.sleep(0.15)
            async with slots:
                trial = await translator.translate("가", "ko-en", time.monotonic() + 0.1)
            self.assertEqual(trial.reason, "busy")
            self.assertIsNotNone(translator._open_until)
            again = translator.translate("가", "ko-en", time.monotonic() + 10)
            other = translator.translate("나", "ko-en", time.monotonic() + 10)
            reasons = [result.reason for result in await asyncio.gather(again, other)]
        self.assertEqual(reasons, ["connect", "circuit-open"])  # still one trial at a time

    async def test_nothing_to_translate_skips_http(self) -> None:
        with FakeOpenAIServer(responder=lambda body: _completion("Please fix the bug.")) as server:
            translation = _make_translation(input={"chunk_chars": 10})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)

                ws_result = await translator.translate("   ", "ko-en", time.monotonic() + 10.0)
                self.assertTrue(ws_result.ok)
                self.assertEqual(ws_result.text, "   ")
                self.assertEqual(len(server.requests), 0)

                code_only = await translator.translate("`x`", "ko-en", time.monotonic() + 10.0)
                self.assertTrue(code_only.ok)
                self.assertEqual(code_only.text, "`x`")
                self.assertEqual(len(server.requests), 0)

                mixed = "`only_code`\n\n버그를 고쳐 주세요"
                mixed_result = await translator.translate(mixed, "ko-en", time.monotonic() + 10.0)
                self.assertTrue(mixed_result.ok, msg=mixed_result.reason)
                self.assertEqual(mixed_result.text, "`only_code`\n\nPlease fix the bug.")
                self.assertEqual(len(server.requests), 1)

    async def test_unexpected_client_exception_cancels_siblings_and_fails_open(self) -> None:
        sibling_started = asyncio.Event()
        sibling_cancelled = asyncio.Event()
        call_count = 0

        async def exploding_send(*args: Any, **kwargs: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await sibling_started.wait()
                raise RuntimeError("unexpected non-httpx failure")
            sibling_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise

        source = "첫 번째 한국어 문단입니다.\n\n두 번째 한국어 문단입니다."
        translation = _make_translation(input={"chunk_chars": 20, "parallel": 2})
        async with httpx.AsyncClient(trust_env=False) as client:
            translator = Translator(make_spec("http://127.0.0.1:9/v1"), translation, client, api_key=None)
            with patch.object(client, "send", side_effect=exploding_send):
                result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "connect")
        self.assertEqual(result.text, source)
        self.assertTrue(sibling_cancelled.is_set())
        self.assertEqual(translator._consecutive_failures, 1)

    async def test_preserves_chunk_leading_and_trailing_whitespace(self) -> None:
        source = "    첫 번째 들여쓴 문장을 고쳐 주세요\n\n\t두 번째 문장을 고쳐 주세요   "
        seen_chunks: list[str] = []

        def responder(body: dict[str, Any]) -> dict[str, Any]:
            chunk = body["messages"][1]["content"]
            seen_chunks.append(chunk)
            if "첫 번째" in chunk:
                return _completion("Fix the first indented sentence.")
            return _completion("Fix the second sentence.")

        with FakeOpenAIServer(responder=responder) as server:
            translation = _make_translation(input={"chunk_chars": 30})
            async with httpx.AsyncClient(trust_env=False) as client:
                translator = Translator(make_spec(server.base_url), translation, client, api_key=None)
                result = await translator.translate(source, "ko-en", time.monotonic() + 10.0)

        self.assertTrue(result.ok, msg=result.reason)
        self.assertEqual(len(seen_chunks), 2)
        first, second = sorted(seen_chunks, key=lambda chunk: "첫 번째" not in chunk)  # sent at once: any order
        self.assertTrue(first.startswith("    "))
        self.assertTrue(second.startswith("\t"))
        self.assertTrue(second.endswith("   "))
        self.assertEqual(
            result.text,
            "    Fix the first indented sentence.\n\n\tFix the second sentence.   ",
        )


if __name__ == "__main__":
    unittest.main()
