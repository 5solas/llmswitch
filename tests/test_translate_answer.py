import json
import unittest
from typing import Any

from llmswitch.translate.answer import AnswerJudge, judge_text, mid_switch
from llmswitch.translate.common import DONE, NOTICE_TEXT, SseEvent, sse_event
from llmswitch.translate.defaults import DEFAULT_TRANSLATION

DEFAULT_META: dict[str, Any] = {
    "id": "chatcmpl-test-1",
    "object": "chat.completion.chunk",
    "created": 1700000000,
    "model": "nemotron-test",
}


def make_answer_config(**overrides: Any) -> dict[str, Any]:
    config = dict(DEFAULT_TRANSLATION["answer"])
    config.update(overrides)
    return config


def chunks(
    *deltas: dict[str, Any],
    finish: str | None = "stop",
    finish_delta: dict[str, Any] | None = None,
    include_done: bool = True,
    usage_on_every: bool = False,
    meta: dict[str, Any] | None = None,
) -> list[SseEvent]:
    header = dict(DEFAULT_META if meta is None else meta)
    events: list[SseEvent] = []
    for index, delta in enumerate(deltas):
        payload: dict[str, Any] = {
            **header,
            "choices": [{"index": 0, "delta": dict(delta), "finish_reason": None}],
        }
        if usage_on_every:
            payload["usage"] = {"prompt_tokens": 10, "completion_tokens": index + 1, "total_tokens": 11 + index}
        events.append(sse_event(payload))
    if finish is not None:
        final_payload: dict[str, Any] = {
            **header,
            "choices": [{"index": 0, "delta": dict(finish_delta or {}), "finish_reason": finish}],
        }
        if usage_on_every:
            final_payload["usage"] = {
                "prompt_tokens": 10,
                "completion_tokens": len(deltas) + 1,
                "total_tokens": 11 + len(deltas),
            }
        events.append(sse_event(final_payload))
    if include_done:
        events.append(DONE)
    return events


PARA = chr(10) * 2


def long_code_block() -> str:
    return "```python" + chr(10) + ("x = 1" + chr(10)) * 45 + "```" + PARA


def join_raw(events: list[SseEvent]) -> bytes:
    return b"".join(event.raw for event in events)


class AnswerJudgeTest(unittest.TestCase):
    def test_korean_passthrough_in_order(self) -> None:
        answer = make_answer_config(hold_chars=40)
        korean_part_one = "요청하신 설정 파일을 모두 확인했고 "
        korean_part_two = "문제가 있던 부분을 깔끔하게 수정했습니다."
        korean_part_three = " 모든 단위 테스트도 정상 통과했습니다."
        stream = chunks(
            {"role": "assistant"},
            {"content": korean_part_one},
            {"content": korean_part_two},
            {"content": korean_part_three},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        timestamps = [0.1, 1.0, 1.35, 1.5, 1.6, 1.7]
        for event, now in zip(stream, timestamps, strict=True):
            emitted.extend(judge.feed(event, now))

        self.assertEqual(join_raw(emitted), join_raw(stream))
        self.assertEqual(judge.label, "korean")
        self.assertIsNotNone(judge.share)
        assert judge.share is not None
        self.assertGreaterEqual(judge.share, 0.3)
        self.assertEqual(judge.hold_ms, 350)
        self.assertFalse(judge.wants_remedy)
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.mid_switch)

    def test_english_buffered_then_corrected(self) -> None:
        answer = make_answer_config(hold_chars=50)
        part_one = "I checked all the configuration files carefully "
        part_two = "and fixed the bug in the streaming handler."
        stream = chunks({"content": part_one}, {"content": part_two})
        judge = AnswerJudge(answer, notice=False, now=0.0)

        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            out = judge.feed(event, 1.0 + index * 0.1)
            emitted.extend(out)
            if index < len(stream) - 1:
                self.assertEqual(out, [])

        self.assertEqual(emitted, [])
        self.assertTrue(judge.is_holding())
        self.assertTrue(judge.wants_remedy)
        self.assertEqual(judge.label, "english")
        self.assertEqual(judge.remedy_text(), part_one + part_two)

        corrected_events = judge.finish_remedy("한국어 답")
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)
        self.assertEqual(len(corrected_events), 3)

        synth, finish_event, done_event = corrected_events
        assert synth.data is not None
        for key, value in DEFAULT_META.items():
            self.assertEqual(synth.data[key], value)
        self.assertEqual(synth.data["choices"][0]["delta"]["content"], "한국어 답")
        self.assertIsNone(synth.data["choices"][0]["finish_reason"])

        assert finish_event.data is not None
        self.assertEqual(finish_event.data["choices"][0]["finish_reason"], "stop")
        self.assertNotIn("content", finish_event.data["choices"][0]["delta"])
        self.assertTrue(done_event.done)
        self.assertEqual(done_event.raw, DONE.raw)

    def test_finish_chunk_content_folded_into_correction(self) -> None:
        answer = make_answer_config(hold_chars=40)
        part_one = "Here is the complete explanation of the root cause "
        final_token = "in the parser module."
        stream = chunks({"content": part_one}, finish="stop", finish_delta={"content": final_token})
        judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(stream):
            self.assertEqual(judge.feed(event, 0.5 + index * 0.1), [])

        self.assertTrue(judge.wants_remedy)
        self.assertEqual(judge.remedy_text(), part_one + final_token)

        corrected_events = judge.finish_remedy("파서 모듈의 근본 원인 설명입니다.")
        self.assertEqual(len(corrected_events), 3)
        synth, finish_event, done_event = corrected_events
        assert synth.data is not None
        assert finish_event.data is not None
        self.assertEqual(synth.data["choices"][0]["delta"]["content"], "파서 모듈의 근본 원인 설명입니다.")
        self.assertEqual(finish_event.data["choices"][0]["finish_reason"], "stop")
        self.assertNotIn("content", finish_event.data["choices"][0]["delta"])
        self.assertNotIn(final_token.encode(), join_raw(corrected_events))
        self.assertTrue(done_event.done)

    def test_usage_only_chunk_ordering(self) -> None:
        usage_chunk = sse_event(
            {
                **DEFAULT_META,
                "choices": [],
                "usage": {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46},
            }
        )
        # Korean passthrough with usage-only chunk after finish
        answer = make_answer_config(hold_chars=30)
        korean_stream = chunks(
            {"content": "한국어 답변이 충분히 길게 이어져서 판정 기준을 넘깁니다."}, include_done=False
        ) + [usage_chunk, DONE]
        korean_judge = AnswerJudge(answer, notice=False, now=0.0)
        korean_out: list[SseEvent] = []
        for index, event in enumerate(korean_stream):
            korean_out.extend(korean_judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(korean_out), join_raw(korean_stream))
        self.assertEqual(korean_judge.label, "korean")

        # English corrected with usage-only chunk before finish
        english_before = [
            *chunks(
                {"content": "This English answer is definitely long enough to buffer."},
                finish=None,
                include_done=False,
            ),
            usage_chunk,
            sse_event({**DEFAULT_META, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            DONE,
        ]
        judge_before = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(english_before):
            self.assertEqual(judge_before.feed(event, index * 0.1), [])
        self.assertTrue(judge_before.wants_remedy)
        out_before = judge_before.finish_remedy("교정된 한국어 답변")
        self.assertEqual(len(out_before), 4)
        assert out_before[0].data is not None
        assert out_before[1].data is not None
        assert out_before[2].data is not None
        self.assertEqual(out_before[0].data["choices"][0]["delta"]["content"], "교정된 한국어 답변")
        self.assertEqual(out_before[1].raw, usage_chunk.raw)
        self.assertEqual(out_before[2].data["choices"][0]["finish_reason"], "stop")
        self.assertTrue(out_before[3].done)

        # English corrected with usage-only chunk after finish (OpenAI include_usage order)
        english_after = chunks(
            {"content": "This English answer is definitely long enough to buffer."}, include_done=False
        ) + [usage_chunk, DONE]
        judge_after = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(english_after):
            self.assertEqual(judge_after.feed(event, index * 0.1), [])
        self.assertTrue(judge_after.wants_remedy)
        out_after = judge_after.finish_remedy("교정된 한국어 답변")
        self.assertEqual(len(out_after), 4)
        assert out_after[0].data is not None
        assert out_after[1].data is not None
        self.assertEqual(out_after[0].data["choices"][0]["delta"]["content"], "교정된 한국어 답변")
        self.assertEqual(out_after[1].data["choices"][0]["finish_reason"], "stop")
        self.assertEqual(out_after[2].raw, usage_chunk.raw)
        self.assertTrue(out_after[3].done)

    def test_usage_on_every_chunk(self) -> None:
        answer = make_answer_config(hold_chars=30)
        korean_stream = chunks(
            {"content": "모든 청크에 usage가 포함되어 있어도 "},
            {"content": "한국어 답변은 정상적으로 통과합니다."},
            usage_on_every=True,
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(korean_stream):
            emitted.extend(judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(emitted), join_raw(korean_stream))
        self.assertEqual(judge.label, "korean")

        english_stream = chunks(
            {"content": "Every single chunk carries continuous usage statistics "},
            {"content": "yet this English answer is still buffered and corrected."},
            usage_on_every=True,
        )
        english_judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(english_stream):
            self.assertEqual(english_judge.feed(event, index * 0.1), [])
        self.assertTrue(english_judge.wants_remedy)
        out = english_judge.finish_remedy("한국어 교정")
        assert out[1].data is not None
        self.assertIn("usage", out[1].data)

    def test_midstream_error_event(self) -> None:
        answer = make_answer_config(hold_chars=100)
        first = chunks({"content": "Partial answer before error"}, finish=None, include_done=False)[0]
        error_event = sse_event({"error": {"message": "upstream failure", "type": "server_error"}})

        judge = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge.feed(first, 0.1), [])
        self.assertTrue(judge.is_holding())
        out = judge.feed(error_event, 0.2)
        self.assertEqual(join_raw(out), join_raw([first, error_event]))
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)

        # Also in buffer state
        long_english = chunks(
            {"content": "This English response is long enough to move from hold into buffer state right away."},
            finish=None,
            include_done=False,
        )[0]
        buffer_judge = AnswerJudge(make_answer_config(hold_chars=40), notice=False, now=0.0)
        self.assertEqual(buffer_judge.feed(long_english, 0.1), [])
        self.assertEqual(buffer_judge.label, "english")
        out_buffer = buffer_judge.feed(error_event, 0.2)
        self.assertEqual(join_raw(out_buffer), join_raw([long_english, error_event]))
        self.assertFalse(buffer_judge.is_holding())
        self.assertFalse(buffer_judge.wants_remedy)

    def test_reasoning_before_content_flows(self) -> None:
        answer = make_answer_config(hold_chars=30)
        stream = chunks(
            {"reasoning": "Thinking step 1..."},
            {"reasoning_content": "Thinking step 2..."},
            {"content": "한국어 답변이 시작되고 "},
            {"content": "충분히 길어서 바로 판정됩니다."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)

        out0 = judge.feed(stream[0], 0.5)
        out1 = judge.feed(stream[1], 1.5)
        self.assertEqual(join_raw(out0), stream[0].raw)
        self.assertEqual(join_raw(out1), stream[1].raw)
        self.assertFalse(judge.is_holding())

        out2 = judge.feed(stream[2], 5.0)
        self.assertEqual(out2, [])
        self.assertTrue(judge.is_holding())

        out3 = judge.feed(stream[3], 5.25)
        self.assertEqual(join_raw(out3), join_raw([stream[2], stream[3]]))
        self.assertEqual(judge.label, "korean")
        self.assertEqual(judge.hold_ms, 250)

        emitted = out0 + out1 + out2 + out3
        for event in stream[4:]:
            emitted.extend(judge.feed(event, 5.5))
        self.assertEqual(join_raw(emitted), join_raw(stream))

    def test_reasoning_after_content_held_in_order(self) -> None:
        answer = make_answer_config(hold_chars=30)
        stream = chunks(
            {"content": "한국어 앞부분 "},
            {"reasoning": "late reasoning token"},
            {"content": "그리고 이어지는 충분히 긴 한국어 뒷부분입니다."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge.feed(stream[0], 0.1), [])
        self.assertEqual(judge.feed(stream[1], 0.2), [])
        flushed = judge.feed(stream[2], 0.3)
        self.assertEqual(join_raw(flushed), join_raw(stream[:3]))

        # English corrected keeps held reasoning chunk after synthesized chunk and before finish
        english_stream = chunks(
            {"content": "English opening that triggers buffering right away."},
            {"reasoning": "late reasoning in english turn"},
            {"content": " More English text."},
        )
        english_judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(english_stream):
            self.assertEqual(english_judge.feed(event, index * 0.1), [])
        self.assertTrue(english_judge.wants_remedy)
        out = english_judge.finish_remedy("교정된 한국어")
        self.assertEqual(len(out), 4)
        assert out[0].data is not None
        assert out[2].data is not None
        self.assertEqual(out[0].data["choices"][0]["delta"]["content"], "교정된 한국어")
        self.assertEqual(out[1].raw, english_stream[1].raw)
        self.assertEqual(out[2].data["choices"][0]["finish_reason"], "stop")
        self.assertTrue(out[3].done)

    def test_content_and_tool_calls_same_delta(self) -> None:
        answer = make_answer_config(hold_chars=50)
        stream = chunks(
            {
                "content": "Let me read the file.",
                "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "read"}}],
            },
            finish="tool_calls",
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        out0 = judge.feed(stream[0], 0.1)
        self.assertEqual(join_raw(out0), stream[0].raw)
        self.assertEqual(judge.label, "tool")
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)

    def test_tool_calls_first_passthrough(self) -> None:
        answer = make_answer_config()
        stream = chunks(
            {"role": "assistant"},
            {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "bash"}}]},
            finish="tool_calls",
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            out = judge.feed(event, index * 0.1)
            self.assertEqual(join_raw(out), event.raw)
            emitted.extend(out)
        self.assertEqual(join_raw(emitted), join_raw(stream))
        self.assertEqual(judge.label, "tool")
        self.assertFalse(judge.english_preface_tool_turn)
        self.assertFalse(judge.is_holding())

    def test_english_preface_then_tool_calls(self) -> None:
        answer = make_answer_config(hold_chars=40)
        stream = chunks(
            {"content": "I will inspect the repository files first to understand the structure."},
            {"tool_calls": [{"index": 0, "id": "call_2", "type": "function", "function": {"name": "read"}}]},
            finish="tool_calls",
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge.feed(stream[0], 0.1), [])
        self.assertEqual(judge.label, "english")
        self.assertTrue(judge.is_holding())

        out1 = judge.feed(stream[1], 0.2)
        self.assertEqual(join_raw(out1), join_raw([stream[0], stream[1]]))
        self.assertEqual(judge.label, "tool")
        self.assertTrue(judge.english_preface_tool_turn)
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)

        rest = []
        for event in stream[2:]:
            rest.extend(judge.feed(event, 0.3))
        self.assertEqual(join_raw(out1 + rest), join_raw(stream))

    def test_code_only_answer_few_letters(self) -> None:
        answer = make_answer_config(hold_chars=20)
        code = "```python\ndef add(left, right):\n    return left + right\n```"
        stream = chunks({"content": code})
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            emitted.extend(judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(emitted), join_raw(stream))
        self.assertEqual(judge.label, "none-few-letters")
        self.assertFalse(judge.wants_remedy)

    def test_fence_then_english_deferred(self) -> None:
        answer = make_answer_config(hold_chars=200, hold_max_s=2.0, hold_extend_s=10.0)
        fence = "```python\n" + ("value = compute_item(index)\n" * 12) + "```"
        self.assertGreater(len(fence), 300)
        english_tail = "\n\nThis function iterates over the items and computes each transformed value."
        stream = chunks({"content": fence}, {"content": english_tail})
        judge = AnswerJudge(answer, notice=False, now=0.0)

        self.assertEqual(judge.feed(stream[0], 0.1), [])
        self.assertTrue(judge.is_holding())
        self.assertIsNone(judge.label)

        # Ruling R12: short English prose after code is judged at stream end, not as soon as letters accrue.
        self.assertEqual(judge.feed(stream[1], 0.5), [])
        self.assertTrue(judge.is_holding())
        self.assertIsNone(judge.label)

        for index, event in enumerate(stream[2:], start=2):
            self.assertEqual(judge.feed(event, 0.5 + index * 0.1), [])
        self.assertEqual(judge.label, "english")
        self.assertTrue(judge.wants_remedy)
        self.assertEqual(judge.remedy_text(), fence + english_tail)

    def test_korean_after_code_with_identifier_start(self) -> None:
        answer = make_answer_config()
        code = long_code_block()
        stream = chunks(
            {"content": code},
            {"content": "TranslationProxyConfigur"},
            {"content": "ation 클래스를 고쳤습니다. 이제 설정을 다시 읽습니다."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            emitted.extend(judge.feed(event, 0.1 * (index + 1)))
        self.assertEqual(judge.label, "korean")
        self.assertFalse(judge.wants_remedy)
        self.assertEqual(join_raw(emitted), join_raw(stream))

    def test_korean_after_code_released_at_paragraph_break(self) -> None:
        answer = make_answer_config()
        code = long_code_block()
        stream = chunks(
            {"content": code},
            {"content": "TranslationProxyConfigur"},
            {"content": "ation 클래스를 고쳤습니다. 이제 설정을 다시 읽습니다." + PARA},
            {"content": "다음 단계"},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge.feed(stream[0], 0.1), [])
        self.assertEqual(judge.feed(stream[1], 0.2), [])
        self.assertIsNone(judge.label)
        released = judge.feed(stream[2], 0.3)
        self.assertEqual(judge.label, "korean")
        self.assertEqual(len(released), 3)

    def test_english_prose_after_code_still_buffers(self) -> None:
        answer = make_answer_config()
        code = long_code_block()
        stream = chunks(
            {"content": code},
            {"content": "I updated the configuration loader and reran the checks." + PARA},
            {"content": "Everything passes now."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(stream):
            self.assertEqual(judge.feed(event, 0.1 * (index + 1)), [])
        self.assertEqual(judge.label, "english")
        self.assertTrue(judge.wants_remedy)

    def test_usage_between_finish_and_done_precedes_done(self) -> None:
        usage_chunk = sse_event({**DEFAULT_META, "choices": [], "usage": {"total_tokens": 46}})
        stream = chunks({"content": "This English answer is definitely long enough to buffer."}, include_done=False)
        judge = AnswerJudge(make_answer_config(hold_chars=30), notice=False, now=0.0)
        for index, event in enumerate(stream):
            self.assertEqual(judge.feed(event, index * 0.1), [])
        self.assertFalse(judge.wants_remedy)
        self.assertEqual(judge.feed(usage_chunk, 0.5), [])
        self.assertFalse(judge.wants_remedy)
        self.assertEqual(judge.feed(DONE, 0.6), [])
        self.assertTrue(judge.wants_remedy)
        out = judge.finish_remedy("교정된 답변")
        self.assertEqual(len(out), 4)
        self.assertEqual(out[2].raw, usage_chunk.raw)
        self.assertTrue(out[3].done)
        self.assertEqual(judge.feed(usage_chunk, 0.7), [usage_chunk])

    def test_multiple_choices_not_judged(self) -> None:
        judge = AnswerJudge(make_answer_config(hold_chars=30), notice=True, now=0.0)
        first = chunks({"content": "This English answer is definitely long enough"}, finish=None, include_done=False)[0]
        self.assertEqual(judge.feed(first, 0.0), [])
        second = sse_event(
            {**DEFAULT_META, "choices": [{"index": 1, "delta": {"content": "Other"}, "finish_reason": None}]}
        )
        out = judge.feed(second, 0.1)
        self.assertEqual(join_raw(out), first.raw + second.raw)
        self.assertEqual(judge.label, "not-judged:n>1")
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)

    def test_markup_leak_passthrough(self) -> None:
        answer = make_answer_config(hold_chars=100)
        samples = [
            "<think>internal english thought process</think>Answer here.",
            '<tool_call>{"name": "bash", "arguments": {}}</tool_call>',
            "<|channel>thought\n<channel|>English text after leaked channel tag.",
            '{"name": "read_file", "arguments": {"path": "foo.py"}}',
        ]
        for sample in samples:
            stream = chunks({"content": sample})
            judge = AnswerJudge(answer, notice=False, now=0.0)
            emitted: list[SseEvent] = []
            for index, event in enumerate(stream):
                emitted.extend(judge.feed(event, index * 0.1))
            self.assertEqual(join_raw(emitted), join_raw(stream), msg=f"failed for {sample!r}")
            self.assertEqual(judge.label, "markup-leak", msg=f"failed for {sample!r}")
            self.assertFalse(judge.wants_remedy)

    def test_json_answer_not_corrected(self) -> None:
        answer = make_answer_config(hold_chars=40)
        json_with_strings = json.dumps(
            {"status": "ok", "summary": "All verification steps succeeded without any errors."}
        )
        json_with_booleans = json.dumps(
            {
                "flags": [True, False, True, False, True, False],
                "detail": "Structured payload containing many boolean keywords.",
            }
        )
        for payload in (json_with_strings, json_with_booleans):
            midpoint = len(payload) // 2
            stream = chunks({"content": payload[:midpoint]}, {"content": payload[midpoint:]})
            judge = AnswerJudge(answer, notice=False, now=0.0)
            emitted: list[SseEvent] = []
            for index, event in enumerate(stream):
                emitted.extend(judge.feed(event, index * 0.1))
            self.assertEqual(join_raw(emitted), join_raw(stream))
            self.assertEqual(judge.label, "not-judged:structured")
            self.assertFalse(judge.wants_remedy)

    def test_failure_notice_on_off(self) -> None:
        answer = make_answer_config(hold_chars=30)
        korean_stream = chunks({"content": "한국어 답변이 충분히 길어서 바로 통과합니다."})

        judge_on = AnswerJudge(answer, notice=True, now=0.0)
        out_on: list[SseEvent] = []
        for index, event in enumerate(korean_stream):
            out_on.extend(judge_on.feed(event, index * 0.1))
        assert out_on[0].data is not None
        self.assertEqual(out_on[0].data["choices"][0]["delta"]["content"], NOTICE_TEXT)
        self.assertEqual(join_raw(out_on[1:]), join_raw(korean_stream))

        judge_off = AnswerJudge(answer, notice=False, now=0.0)
        out_off: list[SseEvent] = []
        for index, event in enumerate(korean_stream):
            out_off.extend(judge_off.feed(event, index * 0.1))
        self.assertEqual(join_raw(out_off), join_raw(korean_stream))

        # English corrected with notice=True prepends NOTICE_TEXT first
        english_stream = chunks({"content": "This English answer will be translated into Korean."})
        judge_en_on = AnswerJudge(answer, notice=True, now=0.0)
        for index, event in enumerate(english_stream):
            self.assertEqual(judge_en_on.feed(event, index * 0.1), [])
        self.assertTrue(judge_en_on.wants_remedy)
        out_en = judge_en_on.finish_remedy("한국어 교정")
        assert out_en[0].data is not None
        assert out_en[1].data is not None
        self.assertEqual(out_en[0].data["choices"][0]["delta"]["content"], NOTICE_TEXT)
        self.assertEqual(out_en[1].data["choices"][0]["delta"]["content"], "한국어 교정")

        # Tool turn (immediate or after English preface) must NOT emit notice even if notice=True
        tool_stream = chunks(
            {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "read"}}]},
            finish="tool_calls",
        )
        judge_tool = AnswerJudge(answer, notice=True, now=0.0)
        tool_out: list[SseEvent] = []
        for index, event in enumerate(tool_stream):
            tool_out.extend(judge_tool.feed(event, index * 0.1))
        self.assertEqual(join_raw(tool_out), join_raw(tool_stream))

        preface_tool_stream = chunks(
            {"content": "Let me inspect the source file before making any edits."},
            {"tool_calls": [{"index": 0, "id": "call_2", "type": "function", "function": {"name": "read"}}]},
            finish="tool_calls",
        )
        judge_preface_tool = AnswerJudge(answer, notice=True, now=0.0)
        preface_out: list[SseEvent] = []
        for index, event in enumerate(preface_tool_stream):
            preface_out.extend(judge_preface_tool.feed(event, index * 0.1))
        self.assertEqual(join_raw(preface_out), join_raw(preface_tool_stream))
        self.assertTrue(judge_preface_tool.english_preface_tool_turn)

    def test_stream_ends_before_hold_chars(self) -> None:
        answer = make_answer_config(hold_chars=200, min_letters=20)
        short_korean = "짧지만 스무 글자가 넘는 완전한 한국어 답변입니다. 확인해 주세요."
        korean_stream = chunks({"content": short_korean})
        korean_judge = AnswerJudge(answer, notice=False, now=0.0)
        out_ko: list[SseEvent] = []
        for index, event in enumerate(korean_stream):
            out_ko.extend(korean_judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(out_ko), join_raw(korean_stream))
        self.assertEqual(korean_judge.label, "korean")

        short_english = "Short English answer with more than twenty letters."
        english_stream = chunks({"content": short_english})
        english_judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(english_stream):
            self.assertEqual(english_judge.feed(event, index * 0.1), [])
        self.assertEqual(english_judge.label, "english")
        self.assertTrue(english_judge.wants_remedy)
        self.assertEqual(english_judge.remedy_text(), short_english)

    def test_mid_switch_recorded(self) -> None:
        answer = make_answer_config(hold_chars=30, min_letters=20)
        stream = chunks(
            {"content": "먼저 문제의 원인을 한국어로 충분히 설명하겠습니다.\n\n"},
            {"content": "Now switching into an English paragraph that is clearly long enough."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            emitted.extend(judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(emitted), join_raw(stream))
        self.assertEqual(judge.label, "korean")
        self.assertFalse(judge.wants_remedy)
        self.assertTrue(judge.mid_switch)

    def test_hold_max_and_extend(self) -> None:
        answer = make_answer_config(hold_chars=200, hold_max_s=2.0, hold_extend_s=10.0, min_letters=20)

        # hold_max_s triggers judgment for short text with >= min_letters
        short_korean_chunk = chunks(
            {"content": "짧지만 스무 글자 이상인 한국어 답변 문장입니다."}, finish=None, include_done=False
        )[0]
        judge_max = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge_max.feed(short_korean_chunk, 1.0), [])
        self.assertEqual(judge_max.tick(2.9), [])
        self.assertTrue(judge_max.is_holding())
        released = judge_max.tick(3.0)
        self.assertEqual(join_raw(released), short_korean_chunk.raw)
        self.assertEqual(judge_max.label, "korean")
        self.assertEqual(judge_max.hold_ms, 2000)

        # hold_extend_s holds code/few-letters past hold_max_s and releases at hold_extend_s
        few_letters_chunk = chunks({"content": "```py\nx = 1\n```"}, finish=None, include_done=False)[0]
        judge_extend = AnswerJudge(answer, notice=False, now=0.0)
        self.assertEqual(judge_extend.feed(few_letters_chunk, 1.0), [])
        self.assertEqual(judge_extend.tick(3.0), [])
        self.assertTrue(judge_extend.is_holding())
        self.assertIsNone(judge_extend.label)
        self.assertEqual(judge_extend.tick(10.9), [])
        released_ext = judge_extend.tick(11.0)
        self.assertEqual(join_raw(released_ext), few_letters_chunk.raw)
        self.assertEqual(judge_extend.label, "none-few-letters")
        self.assertEqual(judge_extend.hold_ms, 10000)
        self.assertFalse(judge_extend.is_holding())

    def test_remedy_failed_returns_original(self) -> None:
        answer = make_answer_config(hold_chars=40)
        stream = chunks(
            {"content": "This English response could not be translated "},
            {"content": "because the translator timed out."},
            finish="stop",
            finish_delta={"content": " Sorry."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        for index, event in enumerate(stream):
            self.assertEqual(judge.feed(event, index * 0.1), [])
        self.assertTrue(judge.wants_remedy)

        fallback_events = judge.finish_remedy(None)
        self.assertEqual(join_raw(fallback_events), join_raw(stream))
        self.assertFalse(judge.is_holding())
        self.assertFalse(judge.wants_remedy)

    def test_remedy_none_records_only(self) -> None:
        answer = make_answer_config(hold_chars=40, remedy="none")
        stream = chunks(
            {"content": "This English response is long enough to be judged English "},
            {"content": "but remedy is none so it flows unchanged."},
        )
        judge = AnswerJudge(answer, notice=False, now=0.0)
        emitted: list[SseEvent] = []
        for index, event in enumerate(stream):
            emitted.extend(judge.feed(event, index * 0.1))
        self.assertEqual(join_raw(emitted), join_raw(stream))
        self.assertEqual(judge.label, "english")
        self.assertFalse(judge.wants_remedy)
        self.assertFalse(judge.is_holding())


class JudgeTextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.answer = make_answer_config()

    def test_judge_text_korean(self) -> None:
        label, share, letters = judge_text("요청하신 기능을 구현하고 모든 테스트를 통과시켰습니다.", self.answer)
        self.assertEqual(label, "korean")
        self.assertEqual(share, 1.0)
        self.assertGreaterEqual(letters, 20)

    def test_judge_text_english(self) -> None:
        label, share, letters = judge_text(
            "I have implemented the requested feature and verified all tests.", self.answer
        )
        self.assertEqual(label, "english")
        self.assertEqual(share, 0.0)
        self.assertGreaterEqual(letters, 20)

    def test_judge_text_code_only(self) -> None:
        label, share, letters = judge_text("```python\ndef hello():\n    return 'world'\n```", self.answer)
        self.assertEqual(label, "none-few-letters")
        self.assertEqual(share, 0.0)
        self.assertEqual(letters, 0)

    def test_judge_text_markup_leak(self) -> None:
        for sample in (
            "<think>reasoning</think>This is English text with enough letters.",
            '<tool_call>{"name": "read"}</tool_call>',
            "<|channel>thought\n<channel|>Hello world",
            '{"name": "bash", "arguments": {"command": "ls"}}',
            '[{"name": "bash", "arguments": {"command": "ls"}}]',
        ):
            label, _, _ = judge_text(sample, self.answer)
            self.assertEqual(label, "markup-leak", msg=f"failed for {sample!r}")

    def test_judge_text_json_structured(self) -> None:
        for sample in (
            '{"status": "ok", "message": "All checks passed cleanly."}',
            '{"items": [true, false, true, false, true, false]}',
            '[1, 2, {"ok": true}]',
        ):
            label, _, _ = judge_text(sample, self.answer)
            self.assertEqual(label, "not-judged:structured", msg=f"failed for {sample!r}")

    def test_mid_switch_detection(self) -> None:
        self.assertTrue(
            mid_switch("한국어 문단입니다.\n\nEnglish paragraph that is long enough to trigger detection.", self.answer)
        )
        self.assertFalse(mid_switch("첫 번째 한국어 문단입니다.\n\n두 번째 한국어 문단입니다.", self.answer))
        self.assertFalse(
            mid_switch(
                "First English paragraph with enough letters.\n\nSecond English paragraph with enough letters.",
                self.answer,
            )
        )
        self.assertFalse(
            mid_switch(
                "한국어 설명입니다.\n\n```python\ndef very_long_english_function():\n\n    return True\n```",
                self.answer,
            )
        )
        self.assertFalse(mid_switch("한국어 설명입니다.\n\nDone.", self.answer))


if __name__ == "__main__":
    unittest.main()
