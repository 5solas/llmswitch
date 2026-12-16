import json
import unittest
from typing import Any

from llmswitch.dialect import OPENAI
from llmswitch.translate.common import DONE, KEEPALIVE, sse_event
from tests.helpers import make_spec


def sent(body: dict[str, Any], **spec: Any) -> dict[str, Any]:
    return json.loads(OPENAI.request(body, make_spec("http://host:8000/v1", **spec), "").content)


def choice(**fields: Any) -> Any:
    return sse_event({"choices": [{"index": 0, **fields}]})


class TestOpenAIRequest(unittest.TestCase):
    def test_address_and_headers(self):
        request = OPENAI.request({"messages": []}, make_spec("http://host:8000/v1", model_id="org/x"), "the-key")
        self.assertEqual(request.url, "http://host:8000/v1/chat/completions")
        self.assertEqual(request.headers["authorization"], "Bearer the-key")
        self.assertEqual(request.headers["content-type"], "application/json")
        self.assertEqual(json.loads(request.content)["model"], "org/x")
        self.assertNotIn("the-key", repr(request))

    def test_body_is_adapted_without_touching_the_original(self):
        body = {
            "model": "lead",
            "messages": [{"role": "developer", "content": "a"}, {"role": "user", "content": "developer"}],
            "max_tokens": 32000,
            "temperature": 0,
            "reasoning_effort": "low",
        }
        before = json.dumps(body)
        out = sent(body, output=16384, thinking="off", sampling={"temperature": 0.6, "top_p": 0.95})
        self.assertEqual([message["role"] for message in out["messages"]], ["system", "user"])
        self.assertEqual(out["max_tokens"], 16384)
        self.assertEqual((out["temperature"], out["top_p"]), (0, 0.95))  # the tool's own choice wins
        self.assertEqual(out["reasoning_effort"], "none")
        self.assertEqual(json.dumps(body), before)

    def test_answer_length_is_only_ever_lowered(self):
        for given, expected in ((10, 10), (16384, 16384), (99999, 16384), (None, None), ("many", "many")):
            for key in ("max_tokens", "max_completion_tokens"):
                with self.subTest(given=given, key=key):
                    self.assertEqual(sent({key: given}, output=16384)[key], expected)
        self.assertNotIn("max_tokens", sent({}))

    def test_odd_messages_pass_through(self):
        for messages in ("text", None, [5, "x", {"role": ["developer"]}, {"content": "\ud800"}]):
            with self.subTest(messages=messages):
                self.assertEqual(sent({"messages": messages})["messages"], messages)


class TestOpenAIStream(unittest.TestCase):
    def test_what_counts_as_output(self):
        for fields, expected in (
            ({"delta": {"role": "assistant", "content": ""}}, False),
            ({"delta": {"content": None}}, False),
            ({"delta": {}}, False),
            ({"delta": None}, False),
            ({"delta": {"content": "x"}}, True),
            ({"delta": {"reasoning": "x"}}, True),
            ({"delta": {"reasoning_content": "x"}}, True),
            ({"delta": {"tool_calls": [{"index": 0, "function": {"name": "f"}}]}}, True),
            ({"delta": {"tool_calls": []}}, False),
            ({"delta": {}, "finish_reason": None}, False),
            ({"delta": {}, "finish_reason": "stop"}, True),
        ):
            with self.subTest(fields=fields):
                self.assertIs(OPENAI.has_output(choice(**fields)), expected)
        for event in (DONE, KEEPALIVE, sse_event({"choices": []}), sse_event({"choices": "x"}), sse_event({})):
            self.assertIs(OPENAI.has_output(event), False)

    def test_error_status(self):
        for data, expected in (
            ({"error": {"code": 400}}, 400),
            ({"error": {"code": "429"}}, 429),
            ({"error": {"code": "context_length_exceeded"}}, 500),
            ({"error": {"code": 200}}, 500),
            ({"error": "text"}, 500),
            ({"error": None, "choices": []}, None),
            ({"choices": []}, None),
        ):
            with self.subTest(data=data):
                self.assertEqual(OPENAI.error_status(sse_event(data)), expected)
        self.assertIsNone(OPENAI.error_status(DONE))

    def test_reading_the_end_of_a_stream(self):
        usage = b'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":%d}}\n\n'
        self.assertEqual(OPENAI.output_tokens(usage % 5 + usage % 42 + b"data: [DONE]\n\n"), 42)
        self.assertEqual(OPENAI.output_tokens(b'{"content": "\\"completion_tokens\\": 7"}'), 0)
        self.assertTrue(OPENAI.is_complete(b'data: {"choices":[]}\n\ndata: [DONE]\n\n'))
        self.assertFalse(OPENAI.is_complete(b'data: {"choices":[{"delta":{"content":"data: [DONE]"}}]}\n\n'))
        self.assertFalse(OPENAI.is_complete(b'data: {"choices":[]}\n\n: [DONE]\n\n'))
        self.assertTrue(OPENAI.is_finished(b'data: {"choices":[{"delta":{},"finish_reason": "stop"}]}\n\n'))
        self.assertFalse(OPENAI.is_finished(b'data: {"choices":[{"delta":{},"finish_reason":null}]}\n\n'))
        self.assertFalse(OPENAI.is_finished(b'{"delta":{"content":"\\"finish_reason\\": \\"stop\\""}}'))
        self.assertTrue(OPENAI.ends_in_error(b'data: {"choices":[]}\n\ndata: {"error": {"code": 500}}\n\n'))
        self.assertFalse(OPENAI.ends_in_error(b'data: {"choices":[{"delta":{"content":"data: {\\"error\\""}}]}\n\n'))

    def test_errors_the_relay_writes(self):
        body = json.loads(OPENAI.error(404, "없습니다"))
        self.assertEqual(body["error"]["message"], "없습니다")
        self.assertEqual(body["error"]["type"], "invalid_request_error")
        self.assertEqual(json.loads(OPENAI.error(503, "x"))["error"]["type"], "server_error")
        event = OPENAI.error_event("끊김")
        self.assertTrue(event.startswith(b"data: ") and event.endswith(b"\n\n"))
        self.assertEqual(json.loads(event[6:])["error"]["message"], "끊김")
        self.assertEqual(json.loads(OPENAI.error(404, "\ud800"))["error"]["message"], "\ud800")
        self.assertEqual(json.loads(OPENAI.error_event("\ud800")[6:])["error"]["message"], "\ud800")


if __name__ == "__main__":
    unittest.main()
