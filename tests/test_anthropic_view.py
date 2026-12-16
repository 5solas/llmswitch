"""The shared translation functions must work unchanged on Claude Code request bodies seen through the view."""

import copy
import unittest
from typing import Any

from llmswitch.anthropic.view import apply_view, inject_system, strip_thinking, to_view
from llmswitch.translate.messages import (
    SegmentPlan,
    apply_translations,
    last_message_is_user,
    plan_segments,
    strip_opt_out,
)

MIN_SHARE = 0.2
CACHE = {"type": "ephemeral"}
FIRST_KO = "로그인 모듈에서 오류가 나는 이유를 찾아 주세요."
FIRST_EN = "Please find out why the login module fails."
SECOND_KO = "이 파일만 고치고 나머지는 건드리지 마세요."
SECOND_EN = "Fix only this file and do not touch the rest."
ENGLISH = {FIRST_KO: FIRST_EN, SECOND_KO: SECOND_EN}
REMINDER = (
    "<system-reminder>\nAs you answer the user's questions, you can use the following context:\n# claudeMd\n\n"
    "커밋 메시지는 한국어로 씁니다.\n\n시험을 먼저 작성합니다.\n</system-reminder>\n"
)
HOOK_REMINDER = "<system-reminder>\n할 일 목록이 비어 있습니다.\n</system-reminder>"


def _text(text: str, **extra: Any) -> dict[str, Any]:
    return {"type": "text", "text": text, **extra}


def _tool_turn(
    tool_id: str, *more: dict[str, Any], result: Any = "오류: 비밀번호가 틀렸습니다"
) -> list[dict[str, Any]]:
    """An assistant tool call with signed thinking, and the user message that carries its result."""
    return [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "먼저 파일을 읽자.", "signature": "c2lnbmF0dXJl"},
                _text("파일을 확인하겠습니다."),
                {"type": "tool_use", "id": tool_id, "name": "Read", "input": {"file_path": "C:\\작업\\auth.py"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": result}, *more],
        },
    ]


def _body(*messages: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": "claude-opus-4-8",
        "max_tokens": 32000,
        "stream": True,
        "system": [
            _text("You are Claude Code, Anthropic's official CLI for Claude.", cache_control=CACHE),
            _text("# Environment\n사용자는 한국어를 씁니다.", cache_control=CACHE),
        ],
        "thinking": {"type": "adaptive"},
        "tools": [{"name": "Read", "description": "파일을 읽는다", "input_schema": {"type": "object"}}],
        "messages": list(messages),
    }


def _question(text: str = FIRST_KO) -> dict[str, Any]:
    return {"role": "user", "content": [_text(REMINDER), _text(text, cache_control=CACHE)]}


def _translate(body: dict[str, Any]) -> tuple[dict[str, Any], SegmentPlan, bool]:
    """The relay's input steps, with a dictionary standing in for the translator."""
    view, opt_out = strip_opt_out(to_view(body))
    plan = plan_segments(view, MIN_SHARE)
    return apply_view(body, apply_translations(view, plan, ENGLISH)), plan, opt_out


class TranslationTests(unittest.TestCase):
    def assert_only_changed(self, body: dict[str, Any], changes: dict[tuple[int, int], str]) -> SegmentPlan:
        """Every byte of the body stays except the text of the listed (message, block) pairs."""
        before = copy.deepcopy(body)
        expected = copy.deepcopy(body)
        for (message, block), text in changes.items():
            expected["messages"][message]["content"][block]["text"] = text
        sent, plan, _ = _translate(body)
        self.assertEqual(sent, expected)
        self.assertEqual(body, before, "the input body was mutated")
        return plan

    def test_only_the_question_becomes_english(self):
        plan = self.assert_only_changed(_body(_question()), {(0, 1): FIRST_EN})
        self.assertTrue(plan.korean_turn)
        self.assertEqual([(seg.text, seg.latest) for seg in plan.segments], [(FIRST_KO, True)])

    def test_string_content(self):
        sent, plan, _ = _translate(_body({"role": "user", "content": FIRST_KO}))
        self.assertEqual(sent["messages"], [{"role": "user", "content": FIRST_EN}])
        self.assertTrue(plan.korean_turn)

    def test_tool_loop_keeps_question_turn_and_same_english(self):
        bodies = [_body(_question())]
        for number in range(3):
            step = _tool_turn("toolu_%d" % number, _text(HOOK_REMINDER))
            bodies.append(_body(*bodies[-1]["messages"], *step))
        first = _translate(bodies[0])[0]["messages"][0]
        for body in bodies[1:]:
            with self.subTest(messages=len(body["messages"])):
                plan = self.assert_only_changed(body, {(0, 1): FIRST_EN})
                self.assertTrue(plan.korean_turn)
                # The question is history now: nothing new is sent to the translator in a tool loop.
                self.assertFalse(any(seg.latest for seg in plan.segments))
                self.assertEqual(_translate(body)[0]["messages"][0], first)

    def test_korean_tool_result_is_not_a_user_turn(self):
        result = [_text("한국어 파일 내용입니다."), {"type": "image", "source": {"type": "base64", "data": "AA=="}}]
        body = _body(_question("Why does login fail?"), *_tool_turn("toolu_1", result=result))
        plan = self.assert_only_changed(body, {})
        self.assertFalse(plan.korean_turn)
        self.assertEqual(plan.segments, [])

    def test_korean_text_beside_tool_result_is_the_latest_question(self):
        step = _tool_turn("toolu_1", _text("[Request interrupted by user for tool use]"), _text(SECOND_KO))
        plan = self.assert_only_changed(_body(_question(), *step), {(0, 1): FIRST_EN, (2, 2): SECOND_EN})
        self.assertTrue(plan.korean_turn)
        self.assertEqual([seg.text for seg in plan.segments if seg.latest], [SECOND_KO])

    def test_english_text_beside_tool_result_keeps_the_korean_turn(self):
        body = _body(_question(), *_tool_turn("toolu_1", _text("Tool loaded.")))
        self.assertTrue(self.assert_only_changed(body, {(0, 1): FIRST_EN}).korean_turn)

    def test_trailing_system_message_does_not_hide_the_question(self):
        notice = {"role": "system", "content": "사용 가능한 도구가 바뀌었습니다."}
        notices = {"role": "system", "content": [_text("# 새 안내\n한국어 안내문", cache_control=CACHE)]}
        body = _body(_question(), notice, *_tool_turn("toolu_1"), _question(SECOND_KO), notice, notices)
        plan = self.assert_only_changed(body, {(0, 1): FIRST_EN, (4, 1): SECOND_EN})
        self.assertTrue(plan.korean_turn)
        self.assertTrue(last_message_is_user(to_view(body)))
        self.assertEqual([seg.text for seg in plan.segments if seg.latest], [SECOND_KO])

    def test_trailing_system_message_in_a_tool_loop(self):
        body = _body(_question(), *_tool_turn("toolu_1"), {"role": "system", "content": "안내문"})
        plan = self.assert_only_changed(body, {(0, 1): FIRST_EN})
        self.assertTrue(plan.korean_turn)
        self.assertFalse(last_message_is_user(to_view(body)))

    def test_message_holding_only_reminders_is_not_a_user_turn(self):
        for content in (HOOK_REMINDER, [_text(HOOK_REMINDER), _text(REMINDER)]):
            with self.subTest(content=type(content).__name__):
                plan = self.assert_only_changed(
                    _body(_question(), {"role": "user", "content": content}), {(0, 1): FIRST_EN}
                )
                self.assertTrue(plan.korean_turn)
                self.assertTrue(plan.segments[0].latest)

    def test_images_stay(self):
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
        body = _body({"role": "user", "content": [_text(REMINDER), image, _text(FIRST_KO), image]})
        self.assert_only_changed(body, {(0, 2): FIRST_EN})

    def test_opt_out_after_reminder_blocks(self):
        sent, plan, opt_out = _translate(_body(_question("!en " + FIRST_KO)))
        self.assertTrue(opt_out)
        self.assertTrue(plan.korean_turn)
        self.assertEqual(sent["messages"][0]["content"], [_text(REMINDER), _text(FIRST_EN, cache_control=CACHE)])

    def test_opt_out_lasts_through_the_tool_loop_and_ends_with_the_next_question(self):
        loop = [_question("!en " + FIRST_KO), *_tool_turn("toolu_1", _text(HOOK_REMINDER))]
        sent, _, opt_out = _translate(_body(*loop))
        self.assertTrue(opt_out)
        self.assertEqual(sent["messages"][0]["content"][1]["text"], FIRST_EN)
        sent, _, opt_out = _translate(_body(*loop, _question(SECOND_KO)))
        self.assertFalse(opt_out)
        self.assertEqual(sent["messages"][0]["content"][1]["text"], FIRST_EN)

    def test_english_opt_out_beside_tool_result(self):
        sent, _, opt_out = _translate(_body(_question(), *_tool_turn("toolu_1", _text("!en Explain this."))))
        self.assertTrue(opt_out)
        self.assertEqual(sent["messages"][2]["content"][1], _text("Explain this."))

    def test_reminder_that_quotes_its_own_tag_stays(self):
        for quoted in ("`<system-reminder>`", "`<system-reminder>x</system-reminder>`"):
            with self.subTest(quoted=quoted):
                reminder = "<system-reminder>\n%s 블록은 그대로 둡니다.\n\n%s\n</system-reminder>" % (quoted, SECOND_KO)
                body = _body({"role": "user", "content": [_text(reminder), _text("!en " + FIRST_KO)]})
                sent, _, opt_out = _translate(body)
                self.assertTrue(opt_out)
                self.assertEqual(sent["messages"][0]["content"], [_text(reminder), _text(FIRST_EN)])

    def test_question_in_the_same_block_as_reminders(self):
        text = "%s\n\n%s\n\n%s"
        body = _body({"role": "user", "content": [_text(text % (HOOK_REMINDER, FIRST_KO, HOOK_REMINDER))]})
        self.assert_only_changed(body, {(0, 0): text % (HOOK_REMINDER, FIRST_EN, HOOK_REMINDER)})

    def test_untranslated_question_is_sent_as_is(self):
        body = _body(_question("번역 사전에 없는 질문입니다."))
        self.assertTrue(self.assert_only_changed(body, {}).korean_turn)

    def test_malformed_messages_pass_through(self):
        for messages in (None, "text", [], ["x", {"role": "user"}, {"role": "user", "content": [1, {"type": "text"}]}]):
            with self.subTest(messages=messages):
                body = {"model": "lead", "messages": messages}
                self.assertEqual(_translate(body)[0], body)
        self.assertEqual(_translate({"model": "lead"})[0], {"model": "lead"})


class InjectSystemTests(unittest.TestCase):
    TEXT = "Write your replies to the user in Korean."

    def test_every_system_shape_gets_the_instruction_once(self):
        block = _text("You are Claude Code.", cache_control=CACHE)
        cases: list[tuple[dict[str, Any], Any]] = [
            ({"system": "You are Claude Code."}, "You are Claude Code.\n\n" + self.TEXT),
            ({"system": [block]}, [block, _text(self.TEXT)]),
            ({}, self.TEXT),
        ]
        for fields, expected in cases:
            with self.subTest(system=fields.get("system")):
                body = {"model": "lead", "messages": [_question()], **fields}
                before = copy.deepcopy(body)
                once = inject_system(body, self.TEXT)
                self.assertEqual(once, {**before, "system": expected})
                self.assertEqual(inject_system(once, self.TEXT), once)
                self.assertEqual(body, before)

    def test_empty_text_adds_nothing(self):
        self.assertEqual(inject_system({"messages": []}, ""), {"messages": []})


class StripThinkingTests(unittest.TestCase):
    def test_removes_thinking_and_keeps_the_rest(self):
        body = _body(_question(), *_tool_turn("toolu_1"))
        body["messages"][1]["content"].insert(1, {"type": "redacted_thinking", "data": "ZW5j"})
        before = copy.deepcopy(body)
        expected = copy.deepcopy(body)
        del expected["messages"][1]["content"][:2]
        self.assertEqual(strip_thinking(body), expected)
        self.assertEqual(body, before)

    def test_thinking_only_message_keeps_non_empty_content(self):
        thinking = {"type": "thinking", "thinking": "음", "signature": "c2ln"}
        body = _body(_question(), {"role": "assistant", "content": [thinking]}, _question(SECOND_KO))
        stripped = strip_thinking(body)
        self.assertEqual([m["role"] for m in stripped["messages"]], ["user", "assistant", "user"])
        (block,) = stripped["messages"][1]["content"]
        self.assertEqual(block["type"], "text")
        self.assertTrue(block["text"].strip())

    def test_body_without_thinking_is_equal(self):
        body = _body(_question(), {"role": "assistant", "content": "네."}, {"role": "assistant", "content": []})
        self.assertEqual(strip_thinking(body), body)
        self.assertEqual(strip_thinking({"model": "lead"}), {"model": "lead"})


if __name__ == "__main__":
    unittest.main()
