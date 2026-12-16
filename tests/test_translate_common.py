import unittest

from llmswitch.translate.common import DONE, KEEPALIVE, sse_event


class SseTest(unittest.TestCase):
    def test_sse_event_bytes(self):
        self.assertEqual(sse_event({"a": "한"}).raw, 'data: {"a": "한"}\n\n'.encode())
        self.assertEqual(sse_event({"a": 1}).data, {"a": 1})
        self.assertEqual(KEEPALIVE.raw, b": keep-alive\n\n")
        self.assertTrue(KEEPALIVE.comment)
        self.assertIs(DONE.done, True)
