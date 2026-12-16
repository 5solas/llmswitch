import copy
import json
import time
import unittest
from typing import Any

from llmswitch.translate.common import OPT_OUT_MARKER
from llmswitch.translate.messages import (
    PAYLOAD_MARKERS,
    Segment,
    SegmentPlan,
    apply_translations,
    inject_instruction,
    is_structured_request,
    last_message_is_user,
    plan_segments,
    strip_opt_out,
)

# An English slash-command file: a tool puts the Korean request in place of $ARGUMENTS.
COMMAND_TEMPLATE = """\
---
# {{fingerprint_line}}
description: Turn a request into a short spec and wait for the user to confirm it
---
Turn the request below into a short spec. Do not change any file yet.

Request:
$ARGUMENTS

Steps:
1. Read the files the request names. If the request leaves out something whose answer changes what gets built, ask the user first, one question at a time, as the `llmm-draft` skill describes.
2. Write the spec with exactly these five sections:
   - Goal: what must exist or change. Two to four sentences.
   - Non-goals: what is out of scope.
   - Deliverables: the files that must exist at the end.
   - Check commands: one single command per line. Each one exits with code 0 when the work is right.
   - Acceptance criteria: statements a reviewer can check by reading the files.
3. Start every guess with `ASSUMPTION:`.
4. Show the spec. Then stop and ask the user to confirm or correct it.
5. Do not start the work before the user confirms.
6. After the user confirms, save the spec to the Markdown file the user names.
7. Tell the user the next step: `/llmm-split <spec file>`.
"""


def _baseline_conversation() -> dict[str, Any]:
    return {
        "model": "nemotron-ko",
        "messages": [
            {"role": "system", "content": "You are a helpful coding assistant."},
            {"role": "user", "content": "이전 질문입니다. 로그인 모듈을 확인해 주세요."},
            {
                "role": "assistant",
                "content": None,
                "reasoning": "Checking the login module first.",
                "reasoning_content": "Checking the login module first.",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "auth.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "def login():\n    return False\n"},
            {"role": "user", "content": "로그인 버그를 고쳐 주세요."},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": "read_file", "parameters": {"type": "object", "properties": {}}},
            }
        ],
        "chat_template_kwargs": {"enable_thinking": True},
        "temperature": 0.6,
        "custom_vendor_flag": {"nested": [1, 2, 3]},
    }


class MessagesPlanTest(unittest.TestCase):
    def test_latest_user_segments_marked_latest(self) -> None:
        body = _baseline_conversation()
        self.assertTrue(last_message_is_user(body))

        plan = plan_segments(body, min_share=0.2)
        self.assertIsInstance(plan, SegmentPlan)
        self.assertTrue(plan.korean_turn)
        self.assertEqual(plan.parts_skipped_payload, 0)
        self.assertEqual(len(plan.segments), 2)

        older, latest = plan.segments
        self.assertIsInstance(older, Segment)
        self.assertEqual(older.msg_index, 1)
        self.assertIsNone(older.part_index)
        self.assertEqual(older.text, "이전 질문입니다. 로그인 모듈을 확인해 주세요.")
        self.assertFalse(older.latest)

        self.assertEqual(latest.msg_index, 4)
        self.assertIsNone(latest.part_index)
        self.assertEqual(latest.text, "로그인 버그를 고쳐 주세요.")
        self.assertTrue(latest.latest)

        english_latest = _baseline_conversation()
        english_latest["messages"][-1] = {"role": "user", "content": "Please fix the login bug."}
        english_plan = plan_segments(english_latest, min_share=0.2)
        self.assertFalse(english_plan.korean_turn)
        self.assertEqual(len(english_plan.segments), 1)
        self.assertFalse(english_plan.segments[0].latest)

    def test_tool_tail_has_no_latest(self) -> None:
        body = _baseline_conversation()
        body["messages"].pop()
        self.assertFalse(last_message_is_user(body))

        plan = plan_segments(body, min_share=0.2)
        self.assertTrue(plan.korean_turn)
        self.assertEqual(len(plan.segments), 1)
        self.assertTrue(all(not segment.latest for segment in plan.segments))
        self.assertEqual(plan.segments[0].msg_index, 1)

    def test_mixed_template_only_korean_segment(self) -> None:
        template = COMMAND_TEMPLATE
        korean_request = "로그인 버그 고쳐 줘"
        english_request = "Fix the login bug"
        user_text = template.replace("$ARGUMENTS", korean_request)
        body = {"model": "nemotron-ko", "messages": [{"role": "user", "content": user_text}]}

        plan = plan_segments(body, min_share=0.2)
        self.assertTrue(plan.korean_turn)
        self.assertEqual(len(plan.segments), 1)
        segment = plan.segments[0]
        self.assertEqual(segment.text, korean_request)
        self.assertEqual(user_text[segment.start : segment.end], korean_request)
        self.assertTrue(segment.latest)

        translated = apply_translations(body, plan, {korean_request: english_request})
        expected = template.replace("$ARGUMENTS", english_request)
        self.assertEqual(translated["messages"][0]["content"], expected)
        self.assertEqual(body["messages"][0]["content"], user_text)

    def test_mixed_paragraph_below_threshold_descends_to_lines(self) -> None:
        user_text = (
            "Follow all repository conventions carefully and do not touch unrelated files.\n"
            "Keep every existing public interface intact when updating modules.\n"
            "로그인 버그 고쳐 줘"
        )
        body = {"messages": [{"role": "user", "content": user_text}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertTrue(plan.korean_turn)
        self.assertEqual([segment.text for segment in plan.segments], ["로그인 버그 고쳐 줘"])

    def test_korean_paragraph_with_mixed_identifier_line_stays_whole(self) -> None:
        user_text = "아래 설정을 고쳐 줘:\nenable_thinking 옵션을 false로\n바꿔야 합니다."
        body = {"messages": [{"role": "user", "content": user_text}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertTrue(plan.korean_turn)
        self.assertEqual([segment.text for segment in plan.segments], [user_text])

    def test_consecutive_korean_paragraphs_merge_and_preserve_separators(self) -> None:
        user_text = "첫 번째 문단입니다.\n\n두 번째 문단입니다.\n\nEnglish paragraph.\n\n세 번째 문단입니다."
        body = {"messages": [{"role": "user", "content": user_text}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual(
            [segment.text for segment in plan.segments],
            ["첫 번째 문단입니다.\n\n두 번째 문단입니다.", "세 번째 문단입니다."],
        )

    def test_fence_with_blank_lines_not_split(self) -> None:
        fence = "```python\ndef first():\n    # 한국어 주석\n    return 1\n\ndef second():\n    return 2\n```"
        user_text = f"앞 문단입니다.\n\n{fence}\n\n뒤 문단입니다."
        body = {"messages": [{"role": "user", "content": user_text}]}

        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["앞 문단입니다.", "뒤 문단입니다."])
        for segment in plan.segments:
            self.assertNotIn("```", segment.text)

        translated = apply_translations(
            body,
            plan,
            {"앞 문단입니다.": "First paragraph.", "뒤 문단입니다.": "Second paragraph."},
        )
        self.assertEqual(
            translated["messages"][0]["content"],
            f"First paragraph.\n\n{fence}\n\nSecond paragraph.",
        )

    def test_shapes_preserved(self) -> None:
        image_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        body = {
            "messages": [
                {"role": "user", "content": "첫 번째 질문입니다."},
                {
                    "role": "user",
                    "content": [
                        image_part,
                        {"type": "text", "text": "이 이미지의 오류를 설명해 주세요."},
                        {"type": "text", "text": "Keep this English part untouched."},
                    ],
                },
            ]
        }
        snapshot = copy.deepcopy(body)

        plan = plan_segments(body, min_share=0.2)
        translated = apply_translations(
            body,
            plan,
            {
                "첫 번째 질문입니다.": "First question.",
                "이 이미지의 오류를 설명해 주세요.": "Explain the error in this image.",
            },
        )

        self.assertEqual(body, snapshot)
        self.assertIsInstance(translated["messages"][0]["content"], str)
        self.assertEqual(translated["messages"][0]["content"], "First question.")

        parts = translated["messages"][1]["content"]
        self.assertIsInstance(parts, list)
        self.assertEqual(len(parts), 3)
        self.assertIs(parts[0], image_part)
        self.assertEqual(parts[0], image_part)
        self.assertEqual(parts[1], {"type": "text", "text": "Explain the error in this image."})
        self.assertEqual(parts[2], {"type": "text", "text": "Keep this English part untouched."})

    def test_untouched_fields(self) -> None:
        body = _baseline_conversation()
        snapshot = copy.deepcopy(body)
        plan = plan_segments(body, min_share=0.2)
        translated = apply_translations(
            body,
            plan,
            {
                "이전 질문입니다. 로그인 모듈을 확인해 주세요.": "Previous question. Check the login module.",
                "로그인 버그를 고쳐 주세요.": "Please fix the login bug.",
            },
        )

        self.assertEqual(body, snapshot)
        checks = {
            "system_message": (translated["messages"][0], snapshot["messages"][0]),
            "assistant_tool_calls": (
                translated["messages"][2]["tool_calls"],
                snapshot["messages"][2]["tool_calls"],
            ),
            "tool_message": (translated["messages"][3], snapshot["messages"][3]),
            "reasoning": (translated["messages"][2]["reasoning"], snapshot["messages"][2]["reasoning"]),
            "reasoning_content": (
                translated["messages"][2]["reasoning_content"],
                snapshot["messages"][2]["reasoning_content"],
            ),
            "unknown_top_level_key": (translated["custom_vendor_flag"], snapshot["custom_vendor_flag"]),
            "tools": (translated["tools"], snapshot["tools"]),
            "chat_template_kwargs": (translated["chat_template_kwargs"], snapshot["chat_template_kwargs"]),
            "sampling_temperature": (translated["temperature"], snapshot["temperature"]),
        }
        for name, (actual, expected) in checks.items():
            with self.subTest(field=name):
                self.assertEqual(actual, expected)

    def test_payload_parts_skipped(self) -> None:
        self.assertEqual(
            PAYLOAD_MARKERS,
            ("<file", "</file>", "Called the Read tool", "<system-reminder>"),
        )
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": '<file path="README.md">\n한국어 문서 내용입니다.\n</file>'},
                        {"type": "text", "text": "  1| 첫 번째 줄\n  2| 두 번째 줄\n  3| 세 번째 줄"},
                    ],
                }
            ]
        }
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual(plan.segments, [])
        self.assertFalse(plan.korean_turn)
        self.assertEqual(plan.parts_skipped_payload, 2)

        mixed_body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "이 파일 설명해 줘"},
                        {"type": "text", "text": "<system-reminder>\n한국어 규칙\n</system-reminder>"},
                        {"type": "text", "text": "Called the Read tool\n한국어 출력"},
                        {"type": "text", "text": "1. 첫 번째\n2. 두 번째\n3. 세 번째"},
                    ],
                }
            ]
        }
        mixed_plan = plan_segments(mixed_body, min_share=0.2)
        self.assertTrue(mixed_plan.korean_turn)
        self.assertEqual(mixed_plan.parts_skipped_payload, 2)
        self.assertEqual(
            [segment.text for segment in mixed_plan.segments],
            ["이 파일 설명해 줘", "1. 첫 번째\n2. 두 번째\n3. 세 번째"],
        )

    def test_mixed_string_skips_only_payload_paragraphs(self) -> None:
        reminder = "<system-reminder>\nPlan mode active\n\n규칙을 지켜라\n</system-reminder>"
        content = f"{reminder}\n\n로그인 버그를 고쳐줘"
        body = {"messages": [{"role": "user", "content": content}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["로그인 버그를 고쳐줘"])
        self.assertTrue(plan.korean_turn)
        self.assertEqual(plan.parts_skipped_payload, 1)
        rebuilt = apply_translations(body, plan, {"로그인 버그를 고쳐줘": "Fix the login bug"})
        self.assertEqual(rebuilt["messages"][0]["content"], f"{reminder}\n\nFix the login bug")

    def test_mixed_text_part_skips_only_payload_paragraphs(self) -> None:
        text = "Called the Read tool with path=a.py\n\n이 함수를 설명해줘"
        body = {"messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["이 함수를 설명해줘"])
        self.assertTrue(plan.korean_turn)

    def test_file_tag_forms_only(self) -> None:
        body = {"messages": [{"role": "user", "content": "<filename> 처리하는 함수 고쳐줘"}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual(len(plan.segments), 1)
        self.assertEqual(plan.parts_skipped_payload, 0)
        file_body = {"messages": [{"role": "user", "content": '<file path="a">\n한국어 내용\n</file>'}]}
        self.assertEqual(plan_segments(file_body, min_share=0.2).segments, [])

    def test_multi_text_part_marker_part_skipped_whole(self) -> None:
        readme = 'Called the Read tool with input {"filePath": "README.md"}\n\n# 제목\n\n한국어 README 본문입니다.'
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "README 요약해줘"}, {"type": "text", "text": readme}],
                }
            ]
        }
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["README 요약해줘"])
        self.assertEqual(plan.parts_skipped_payload, 1)

    def test_tag_span_skipped_exactly(self) -> None:
        content = "<system-reminder>짧은 규칙</system-reminder>\n로그인 버그를 고쳐줘"
        body = {"messages": [{"role": "user", "content": content}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["로그인 버그를 고쳐줘"])
        self.assertTrue(plan.korean_turn)
        rebuilt = apply_translations(body, plan, {"로그인 버그를 고쳐줘": "Fix login"})
        self.assertEqual(rebuilt["messages"][0]["content"], "<system-reminder>짧은 규칙</system-reminder>\nFix login")

    def test_text_around_a_reminder_on_the_same_line(self) -> None:
        reminder = "<system-reminder>짧은 규칙</system-reminder>"
        content = "%s 로그인을 고쳐줘 %s 그리고 알려줘" % (reminder, reminder)
        for part in (content, [{"type": "text", "text": content}, {"type": "text", "text": "x"}]):
            body = {"messages": [{"role": "user", "content": part}]}
            plan = plan_segments(body, min_share=0.2)
            self.assertEqual([segment.text.strip() for segment in plan.segments], ["로그인을 고쳐줘", "그리고 알려줘"])

    def test_korean_left_on_purpose_is_counted_in_the_question_only(self) -> None:
        fence = "```\n# 주석\n```"
        file = "<file path=a>\n내용\n</file>"
        low = "Please keep the label called 저장 as it is"
        for content, expected in (
            ("고쳐줘", 0),
            ("Fix it\n\n```\nx = 1\n```", 0),
            ("고쳐줘\n\n%s\n\n%s\n\n%s" % (fence, file, low), 3),
            ([{"type": "text", "text": file}, {"type": "text", "text": low}, {"type": "text", "text": "고쳐줘"}], 2),
        ):
            with self.subTest(content=content):
                question = {"role": "user", "content": content}
                messages = [{"role": "user", "content": fence}, question, {"role": "tool", "content": "결과"}]
                self.assertEqual(plan_segments({"messages": messages}, 0.2).korean_kept, expected)

    def test_unclosed_tag_skips_only_its_paragraph(self) -> None:
        body = {"messages": [{"role": "user", "content": "<system-reminder>\n규칙 문단\n\n로그인 버그를 고쳐줘"}]}
        plan = plan_segments(body, min_share=0.2)
        self.assertEqual([segment.text for segment in plan.segments], ["로그인 버그를 고쳐줘"])
        self.assertTrue(plan.korean_turn)

    def test_cached_history_replaced_uncached_kept(self) -> None:
        body = {
            "messages": [
                {"role": "user", "content": "캐시에 있는 예전 질문입니다."},
                {"role": "assistant", "content": "답변 1"},
                {"role": "user", "content": "캐시에 없는 예전 질문입니다."},
                {"role": "assistant", "content": "답변 2"},
                {"role": "user", "content": "최신 질문입니다."},
            ]
        }
        plan = plan_segments(body, min_share=0.2)
        translated = apply_translations(
            body,
            plan,
            {
                "캐시에 있는 예전 질문입니다.": "Cached older question.",
                "최신 질문입니다.": "Latest question.",
            },
        )
        self.assertEqual(translated["messages"][0]["content"], "Cached older question.")
        self.assertEqual(translated["messages"][2]["content"], "캐시에 없는 예전 질문입니다.")
        self.assertEqual(translated["messages"][4]["content"], "Latest question.")

    def test_same_input_same_bytes(self) -> None:
        body = _baseline_conversation()
        mapping = {
            "이전 질문입니다. 로그인 모듈을 확인해 주세요.": "Previous question. Please check the login module.",
            "로그인 버그를 고쳐 주세요.": "Please fix the login bug.",
        }
        first = apply_translations(body, plan_segments(body, 0.2), mapping)
        second = apply_translations(body, plan_segments(body, 0.2), mapping)
        self.assertEqual(
            json.dumps(first, ensure_ascii=False),
            json.dumps(second, ensure_ascii=False),
        )

    def test_opt_out_after_what_a_tool_puts_in_front(self) -> None:
        reminder = "<system-reminder>\nToday is Monday.\n</system-reminder>"
        canary = "LLMSWITCH-TEST-0a1b"
        for front in (reminder + "\n\n", canary + " ", "%s\n%s\n%s " % (reminder, reminder, canary)):
            with self.subTest(front=front):
                stripped, opt_out = strip_opt_out({"messages": [{"role": "user", "content": front + "!en 고쳐줘"}]})
                self.assertTrue(opt_out)
                self.assertEqual(stripped["messages"][0]["content"], front + "고쳐줘")
        for text in ("x !en 고쳐줘", " !en 고쳐줘", reminder + " x !en 고쳐줘", "<system-reminder>\n!en 고쳐줘"):
            with self.subTest(text=text):
                body = {"messages": [{"role": "user", "content": text}]}
                self.assertEqual(strip_opt_out(body), (body, False))

    def test_many_reminders_take_no_time(self) -> None:
        block = "<system-reminder>\nToday is Monday.\n</system-reminder>\n\n"
        for count in (11, 50, 2000):  # the first one already fails when the time doubles with every reminder
            for end in ("고쳐줘", "LLMSWITCH-TEST-0a1b", "<system-reminder> 고쳐줘", " " * 2000 + "x"):
                parts = [{"type": "text", "text": block * count + end}]
                body = {"messages": [{"role": "user", "content": parts}]}
                started = time.perf_counter()
                self.assertEqual(strip_opt_out(body), (body, False))
                self.assertLess(time.perf_counter() - started, 0.3, (count, end[:20]))

    def test_words_between_reminders_come_before_the_marker(self) -> None:
        reminder = "<system-reminder>규칙</system-reminder>"
        for first, expected in ((reminder * 2, True), ("%s 고쳐줘 %s" % (reminder, reminder), False)):
            with self.subTest(first=first):
                parts = [{"type": "text", "text": first}, {"type": "text", "text": "!en 알려줘"}]
                stripped, opt_out = strip_opt_out({"messages": [{"role": "user", "content": parts}]})
                self.assertEqual(opt_out, expected)
                text = "알려줘" if expected else "!en 알려줘"
                self.assertEqual(stripped["messages"][0]["content"][1]["text"], text)

    def test_odd_message_shapes_untouched(self) -> None:
        audio_part = {"type": "input_audio", "input_audio": {"data": "Zm9v", "format": "wav"}}
        file_part = {"type": "file", "file": {"filename": "doc.pdf", "file_data": "YmFy"}}
        body = {
            "messages": [
                {"role": "user", "name": "alice", "content": None},
                {"role": "user", "name": "bob", "content": []},
                {"role": "user", "name": "carol", "content": [audio_part, file_part]},
            ]
        }
        snapshot = copy.deepcopy(body)

        stripped, opt_out = strip_opt_out(body)
        self.assertFalse(opt_out)
        self.assertEqual(stripped, snapshot)

        plan = plan_segments(stripped, min_share=0.2)
        self.assertEqual(plan.segments, [])
        self.assertFalse(plan.korean_turn)
        self.assertEqual(plan.parts_skipped_payload, 0)

        applied = apply_translations(stripped, plan, {"anything": "translated"})
        self.assertEqual(applied, snapshot)
        self.assertEqual(body, snapshot)

    def test_is_structured_request(self) -> None:
        truthy_cases: dict[str, dict[str, Any]] = {
            "response_format_json_object": {"response_format": {"type": "json_object"}},
            "response_format_json_schema": {
                "response_format": {"type": "json_schema", "json_schema": {"name": "out", "schema": {}}}
            },
            "guided_json": {"guided_json": {"type": "object"}},
            "guided_regex": {"guided_regex": r"[A-Z]+"},
            "guided_choice": {"guided_choice": ["PASS", "FAIL"]},
            "guided_grammar": {"guided_grammar": 'root ::= "ok"'},
            "structured_outputs": {"structured_outputs": {"json": {"type": "object"}}},
            "tool_choice_required": {"tool_choice": "required"},
            "tool_choice_function": {"tool_choice": {"type": "function", "function": {"name": "read_file"}}},
        }
        for name, body in truthy_cases.items():
            with self.subTest(case=name, expected=True):
                self.assertTrue(is_structured_request(body))

        falsy_cases: dict[str, dict[str, Any]] = {
            "empty_body": {},
            "tool_choice_auto": {"tool_choice": "auto"},
            "tool_choice_none": {"tool_choice": "none"},
            "response_format_text": {"response_format": {"type": "text"}},
            "guided_json_none": {"guided_json": None},
        }
        for name, body in falsy_cases.items():
            with self.subTest(case=name, expected=False):
                self.assertFalse(is_structured_request(body))


class OptOutTest(unittest.TestCase):
    def test_strip_string_and_part_list_preserve_rest_and_shape(self) -> None:
        image_part = {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}}
        string_body = {"messages": [{"role": "user", "content": f"{OPT_OUT_MARKER}로그인 버그 고쳐 줘"}]}
        string_snapshot = copy.deepcopy(string_body)

        stripped_string, opt_out_string = strip_opt_out(string_body)
        self.assertTrue(opt_out_string)
        self.assertEqual(stripped_string["messages"][0]["content"], "로그인 버그 고쳐 줘")
        self.assertEqual(string_body, string_snapshot)

        marker_only = {"messages": [{"role": "user", "content": OPT_OUT_MARKER}]}
        stripped_empty, opt_out_empty = strip_opt_out(marker_only)
        self.assertTrue(opt_out_empty)
        self.assertEqual(stripped_empty["messages"][0]["content"], "")

        parts_body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        image_part,
                        {"type": "text", "text": f"{OPT_OUT_MARKER}이 오류를 설명해 줘"},
                        {"type": "text", "text": "second part"},
                    ],
                }
            ]
        }
        parts_snapshot = copy.deepcopy(parts_body)
        stripped_parts, opt_out_parts = strip_opt_out(parts_body)
        self.assertTrue(opt_out_parts)
        self.assertEqual(parts_body, parts_snapshot)
        result_parts = stripped_parts["messages"][0]["content"]
        self.assertEqual(len(result_parts), 3)
        self.assertIs(result_parts[0], image_part)
        self.assertEqual(result_parts[1], {"type": "text", "text": "이 오류를 설명해 줘"})
        self.assertEqual(result_parts[2], {"type": "text", "text": "second part"})

    def test_opt_out_with_korean_still_plans_segments(self) -> None:
        body = {"messages": [{"role": "user", "content": "!en 로그인 버그 고쳐 줘"}]}
        stripped, opt_out = strip_opt_out(body)
        plan = plan_segments(stripped, min_share=0.2)
        self.assertTrue(opt_out)
        self.assertTrue(plan.korean_turn)
        self.assertEqual([segment.text for segment in plan.segments], ["로그인 버그 고쳐 줘"])

    def test_opt_out_with_english_has_no_segments(self) -> None:
        body = {"messages": [{"role": "user", "content": "!en Explain the login bug."}]}
        stripped, opt_out = strip_opt_out(body)
        plan = plan_segments(stripped, min_share=0.2)
        self.assertTrue(opt_out)
        self.assertFalse(plan.korean_turn)
        self.assertEqual(plan.segments, [])

    def test_five_non_markers_left_untouched(self) -> None:
        non_markers = [
            " !en 한국어 요청",
            "!EN 한국어 요청",
            "!en",
            "!en한국어 요청",
            "앞 문장 !en 한국어 요청",
        ]
        for text in non_markers:
            with self.subTest(text=text):
                body = {"messages": [{"role": "user", "content": text}]}
                stripped, opt_out = strip_opt_out(body)
                self.assertFalse(opt_out)
                self.assertEqual(stripped["messages"][0]["content"], text)

        second_part_marker = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "첫 파트"},
                        {"type": "text", "text": "!en 둘째 파트"},
                    ],
                }
            ]
        }
        stripped_second, opt_out_second = strip_opt_out(second_part_marker)
        self.assertFalse(opt_out_second)
        self.assertEqual(stripped_second, second_part_marker)

    def test_older_turn_marker_stripped_but_opt_out_false(self) -> None:
        body = {
            "messages": [
                {"role": "user", "content": "!en 예전 한국어 요청"},
                {"role": "assistant", "content": "Old answer."},
                {"role": "user", "content": "새 한국어 요청"},
            ]
        }
        stripped, opt_out = strip_opt_out(body)
        self.assertFalse(opt_out)
        self.assertEqual(stripped["messages"][0]["content"], "예전 한국어 요청")
        self.assertEqual(stripped["messages"][2]["content"], "새 한국어 요청")

        plan = plan_segments(stripped, min_share=0.2)
        translated = apply_translations(
            stripped,
            plan,
            {"예전 한국어 요청": "Old Korean request", "새 한국어 요청": "New Korean request"},
        )
        self.assertEqual(translated["messages"][0]["content"], "Old Korean request")
        self.assertEqual(translated["messages"][2]["content"], "New Korean request")

    def test_three_requests_produce_identical_user_bytes(self) -> None:
        translations = {"로그인 버그 고쳐 줘": "Fix the login bug"}

        turn_one = {"messages": [{"role": "user", "content": "!en 로그인 버그 고쳐 줘"}]}
        tool_loop = {
            "messages": [
                {"role": "user", "content": "!en 로그인 버그 고쳐 줘"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function"}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            ]
        }
        next_turn = {
            "messages": [
                {"role": "user", "content": "!en 로그인 버그 고쳐 줘"},
                {"role": "assistant", "content": "Done."},
                {"role": "user", "content": "다음 작업 진행해 줘"},
            ]
        }

        rendered_user_messages: list[str] = []
        opt_outs: list[bool] = []
        for request_body in (turn_one, tool_loop, next_turn):
            stripped, opt_out = strip_opt_out(request_body)
            opt_outs.append(opt_out)
            plan = plan_segments(stripped, min_share=0.2)
            out = apply_translations(stripped, plan, translations)
            rendered_user_messages.append(json.dumps(out["messages"][0], ensure_ascii=False))

        self.assertEqual(opt_outs, [True, True, False])
        self.assertEqual(rendered_user_messages[0], rendered_user_messages[1])
        self.assertEqual(rendered_user_messages[1], rendered_user_messages[2])

    def test_segment_text_same_with_or_without_marker(self) -> None:
        with_marker = {"messages": [{"role": "user", "content": "!en 로그인 버그 고쳐 줘"}]}
        without_marker = {"messages": [{"role": "user", "content": "로그인 버그 고쳐 줘"}]}

        stripped_with, _ = strip_opt_out(with_marker)
        stripped_without, _ = strip_opt_out(without_marker)

        plan_with = plan_segments(stripped_with, min_share=0.2)
        plan_without = plan_segments(stripped_without, min_share=0.2)
        self.assertEqual(
            [segment.text for segment in plan_with.segments],
            [segment.text for segment in plan_without.segments],
        )


class InjectTest(unittest.TestCase):
    INSTRUCTION = "The user reads Korean. Write your replies to the user in Korean."

    def test_append_to_string_system(self) -> None:
        body = {
            "messages": [
                {"role": "system", "content": "Base system prompt."},
                {"role": "user", "content": "Fix the bug."},
            ]
        }
        snapshot = copy.deepcopy(body)
        injected = inject_instruction(body, self.INSTRUCTION)
        self.assertEqual(body, snapshot)
        self.assertEqual(
            injected["messages"][0]["content"],
            f"Base system prompt.\n\n{self.INSTRUCTION}",
        )
        self.assertIs(injected["messages"][1], body["messages"][1])

    def test_append_text_part_to_list_system(self) -> None:
        existing_part = {"type": "text", "text": "Base system prompt."}
        body = {
            "messages": [
                {"role": "system", "content": [existing_part]},
                {"role": "user", "content": "Fix the bug."},
            ]
        }
        snapshot = copy.deepcopy(body)
        injected = inject_instruction(body, self.INSTRUCTION)
        self.assertEqual(body, snapshot)
        parts = injected["messages"][0]["content"]
        self.assertEqual(len(parts), 2)
        self.assertIs(parts[0], existing_part)
        self.assertEqual(parts[1], {"type": "text", "text": self.INSTRUCTION})

    def test_insert_system_when_missing(self) -> None:
        body = {"messages": [{"role": "user", "content": "Fix the bug."}]}
        snapshot = copy.deepcopy(body)
        injected = inject_instruction(body, self.INSTRUCTION)
        self.assertEqual(body, snapshot)
        self.assertEqual(len(injected["messages"]), 2)
        self.assertEqual(injected["messages"][0], {"role": "system", "content": self.INSTRUCTION})
        self.assertIs(injected["messages"][1], body["messages"][0])

    def test_developer_message_is_a_system_message(self) -> None:
        body = {"messages": [{"role": "developer", "content": "Base."}, {"role": "user", "content": "Fix it."}]}
        injected = inject_instruction(body, self.INSTRUCTION)
        self.assertEqual(
            injected["messages"],
            [{"role": "developer", "content": "Base.\n\n" + self.INSTRUCTION}, body["messages"][1]],
        )

    def test_no_duplicate_when_already_present(self) -> None:
        string_body = {
            "messages": [
                {"role": "system", "content": f"Rules:\n{self.INSTRUCTION}"},
                {"role": "user", "content": "Fix the bug."},
            ]
        }
        self.assertEqual(inject_instruction(string_body, self.INSTRUCTION), string_body)

        list_body = {
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": self.INSTRUCTION}]},
                {"role": "user", "content": "Fix the bug."},
            ]
        }
        self.assertEqual(inject_instruction(list_body, self.INSTRUCTION), list_body)

    def test_instruction_in_tool_message_does_not_count(self) -> None:
        body = {
            "messages": [
                {"role": "system", "content": "Base."},
                {"role": "user", "content": "Read AGENTS.md"},
                {"role": "tool", "tool_call_id": "1", "content": f"AGENTS.md says: {self.INSTRUCTION}"},
            ]
        }
        injected = inject_instruction(body, self.INSTRUCTION)
        self.assertEqual(injected["messages"][0]["content"], f"Base.\n\n{self.INSTRUCTION}")


if __name__ == "__main__":
    unittest.main()
