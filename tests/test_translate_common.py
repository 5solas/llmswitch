import json
import unittest

from llmswitch.translate.common import DONE, KEEPALIVE, RequestRecord, sse_event


class RequestRecordTest(unittest.TestCase):
    def test_record_hides_text_unless_log_text(self):
        rec = RequestRecord(ts="t", rid="r", model="m", kind="alias", stream=True, path="/v1/chat/completions")
        rec.input_text = "안녕"
        hidden = rec.to_json(False)
        self.assertNotIn("안녕", hidden)
        data = json.loads(hidden)
        self.assertEqual(data["input_text_len"], 2)
        self.assertEqual(len(data["input_text_sha"]), 12)
        self.assertNotIn("input_text", data)
        self.assertIn("안녕", rec.to_json(True))


class SseTest(unittest.TestCase):
    def test_sse_event_bytes(self):
        self.assertEqual(sse_event({"a": "한"}).raw, 'data: {"a": "한"}\n\n'.encode())
        self.assertEqual(sse_event({"a": 1}).data, {"a": 1})
        self.assertEqual(KEEPALIVE.raw, b": keep-alive\n\n")
        self.assertTrue(KEEPALIVE.comment)
        self.assertIs(DONE.done, True)
