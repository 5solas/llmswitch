import json
import unittest
from typing import Any

from llmswitch.anthropic.count import estimate
from llmswitch.anthropic.dialect import ANTHROPIC, CONVERTING, AnthropicDialect
from llmswitch.translate.common import KEEPALIVE, sse_event
from tests.helpers import make_spec


def sent(dialect: AnthropicDialect, body: dict[str, Any], **spec: Any) -> dict[str, Any]:
    return json.loads(dialect.request(body, make_spec("http://host:8000/v1", **spec), "", {}).content)


class RequestTests(unittest.TestCase):
    def test_thinking_budget_stays_below_the_token_limit(self):
        for max_tokens, budget, expected in (
            (32000, 31999, (1000, 999)),
            (32000, 500, (1000, 500)),
            (800, 700, (800, 700)),
            (800, 900, (800, 799)),
        ):
            with self.subTest(max_tokens=max_tokens, budget=budget):
                setting = {"type": "enabled", "budget_tokens": budget}
                body = {"max_tokens": max_tokens, "thinking": setting, "messages": []}
                out = sent(ANTHROPIC, body, output=1000)
                self.assertEqual((out["max_tokens"], out["thinking"]["budget_tokens"]), expected)
                self.assertEqual(out["thinking"]["type"], "enabled")
                self.assertEqual(setting["budget_tokens"], budget, "the tool's body was changed")

    def test_thinking_level_of_the_model(self):
        body = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}, "messages": []}
        out = sent(ANTHROPIC, body, thinking="off")
        self.assertEqual((out["thinking"], "output_config" in out), ({"type": "disabled"}, False))
        self.assertEqual(sent(CONVERTING, body, thinking="off")["reasoning_effort"], "none")
        out = sent(CONVERTING, body, thinking="high", thinking_style="template")
        self.assertEqual(out["chat_template_kwargs"], {"enable_thinking": True})

    def test_sampling_from_the_config_is_a_default(self):
        for dialect in (ANTHROPIC, CONVERTING):
            with self.subTest(dialect=type(dialect).__name__):
                out = sent(dialect, {"top_p": 0.5, "messages": []}, sampling={"top_p": 0.9, "top_k": 20})
                self.assertEqual((out["top_p"], out["top_k"]), (0.5, 20))

    def test_server_without_a_key(self):
        headers = ANTHROPIC.request({"messages": []}, make_spec("http://host:8000/v1"), "", {}).headers
        self.assertEqual({"x-api-key", "authorization"} & set(headers), set())

    def test_half_a_surrogate_pair_can_be_sent(self):
        messages = [{"role": "user", "content": "\ud83d"}]
        for dialect in (ANTHROPIC, CONVERTING):
            self.assertEqual(sent(dialect, {"messages": messages})["messages"], messages)


class EventTests(unittest.TestCase):
    def test_no_output(self):
        for data in (
            {"type": "ping"},
            {"type": "message_start", "message": {}},
            {"type": "content_block_start", "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_stop"},
            {"type": "message_delta", "delta": {"stop_reason": None}},
        ):
            with self.subTest(data=data):
                self.assertFalse(ANTHROPIC.has_output(sse_event(data)))
        self.assertFalse(ANTHROPIC.has_output(KEEPALIVE))

    def test_status_of_an_error(self):
        for error, expected in (
            ({"type": "overloaded_error"}, 529),
            ({"type": "rate_limit_error"}, 429),
            ({"type": "invalid_request_error"}, 400),
            ({"type": "not_found_error"}, 404),
            ({"type": "server_error", "code": "503"}, 503),
            ({"type": "api_error"}, 500),
            ("dead", 500),
        ):
            with self.subTest(error=error):
                self.assertEqual(ANTHROPIC.error_status(sse_event({"type": "error", "error": error})), expected)
        self.assertIsNone(ANTHROPIC.error_status(sse_event({"type": "ping"})))

    def test_quoted_events_do_not_end_a_stream(self):
        quoted = 'event: error\ndata: {"type": "message_stop", "stop_reason": "end_turn"}'
        event = b"event: content_block_delta\ndata: " + json.dumps({"delta": {"text": quoted}}).encode() + b"\n\n"
        self.assertFalse(ANTHROPIC.is_complete(event))
        self.assertFalse(ANTHROPIC.is_finished(event))
        self.assertFalse(ANTHROPIC.ends_in_error(event))

    def test_ends_are_seen_with_other_line_breaks_and_without_event_names(self):
        for event in (
            b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n',
            b'data:{"type":"message_stop"}\n\n',
        ):
            self.assertTrue(ANTHROPIC.is_complete(event))
            self.assertFalse(ANTHROPIC.ends_in_error(event))


class EstimateTests(unittest.TestCase):
    def test_every_text_counts(self):
        use = {"type": "tool_use", "id": "a", "name": "Write", "input": {"text": "가" * 100}}
        result = {"type": "tool_result", "tool_use_id": "a", "content": [{"type": "text", "text": "x" * 300}]}
        body = {
            "system": [{"type": "text", "text": "s" * 300}],
            "messages": [{"role": "assistant", "content": [use]}, {"role": "user", "content": [result]}],
        }
        self.assertTrue(300 <= estimate(body) <= 310, estimate(body))

    def test_odd_bodies(self):
        for body in ({}, {"messages": "x", "system": 3}, {"messages": [1, {"content": None}, {"content": ["x"]}]}):
            with self.subTest(body=body):
                self.assertLess(estimate(body), 5)


if __name__ == "__main__":
    unittest.main()
