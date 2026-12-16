"""Tests for splitting a byte stream into SSE events."""

from __future__ import annotations

import unittest
from collections.abc import AsyncIterator

from llmswitch.translate.common import SseEvent
from llmswitch.translate.sse import parse_sse, split_events


async def events_of(wire: bytes, size: int = 0) -> list[SseEvent]:
    """The events of ``wire`` when it arrives in pieces of ``size`` bytes (0: all at once)."""

    async def chunks() -> AsyncIterator[bytes]:
        step = size or len(wire) or 1
        for start in range(0, len(wire), step):
            yield wire[start : start + step]

    return [event async for event in parse_sse(chunks())]


class ParseSseTest(unittest.IsolatedAsyncioTestCase):
    async def test_split_anywhere_keeps_raw_bytes(self) -> None:
        wire = b'data: {"a": 1}\n\n: keep-alive\r\n\r\ndata:{"b": "\xed\x95\x9c"}\r\n\r\nevent: x\ndata: [DONE]\n\n'
        for size in (1, 2, 3, 7, len(wire)):
            with self.subTest(size=size):
                events = await events_of(wire, size)
                self.assertEqual(b"".join(event.raw for event in events), wire)
                self.assertEqual([event.data for event in events], [{"a": 1}, None, {"b": "한"}, None])
                self.assertEqual([event.comment for event in events], [False, True, False, False])
                self.assertEqual([event.done for event in events], [False, False, False, True])

    async def test_cr_line_ends(self) -> None:
        wire = b'data: {"a": 1}\r\rdata: {"a": 2}\r\r'
        for size in (1, len(wire)):
            with self.subTest(size=size):
                events = await events_of(wire, size)
                self.assertEqual([event.data for event in events], [{"a": 1}, {"a": 2}])
                self.assertEqual(b"".join(event.raw for event in events), wire)

    async def test_unterminated_tail_and_multiline_data(self) -> None:
        events = await events_of(b'data: {"a":\ndata: 2}\n\ndata: {"tail": true}')
        self.assertEqual(events[0].data, {"a": 2})
        self.assertEqual(events[1].data, {"tail": True})
        self.assertTrue(events[1].raw.endswith(b"\n\n"))

    async def test_extra_blank_lines_travel_with_the_next_event(self) -> None:
        wire = b'\n\ndata: {"a": 1}\n\n\ndata: [DONE]\n\n'
        events = await events_of(wire)
        self.assertEqual([event.data for event in events], [{"a": 1}, None])
        self.assertTrue(events[1].done)
        self.assertEqual(b"".join(event.raw for event in events), wire)

    async def test_data_that_is_not_a_json_object_has_no_payload(self) -> None:
        for wire in (b"data: not json\n\n", b"data: [1, 2]\n\n", b"data: \xff\n\n", b"event: ping\n\n"):
            with self.subTest(wire=wire):
                (event,) = await events_of(wire)
                self.assertEqual(event, SseEvent(raw=wire, data=None))

    async def test_empty_stream_has_no_events(self) -> None:
        self.assertEqual(await events_of(b""), [])


class SplitEventsTest(unittest.TestCase):
    def test_raw_parts_give_the_bytes_back(self) -> None:
        for wire in (
            b'data: {"a": 1}\n\n: keep-alive\r\n\r\ndata:{"b": "\xed\x95\x9c"}\r\n\r\nevent: x\ndata: [DONE]\n\n',
            b'data: {"a": 1}\r\rdata: [DONE]\r\r',
            b'\n\ndata: {"a": 1}\n\n\n\n\ndata: [DONE]\n\n\n',
            b"\n\n",
            b"",
        ):
            with self.subTest(wire=wire):
                events = split_events(wire)
                self.assertEqual(b"".join(event.raw for event in events), wire)
                self.assertEqual([event.done for event in events if event.done], [True] * wire.count(b"[DONE]"))
                self.assertEqual([event.data for event in events if event.data][:1], [{"a": 1}] * (b"a" in wire))

    def test_end_of_a_stream_gets_its_blank_line(self) -> None:
        for tail in (b"", b"\n", b"\r\n", b"\r"):
            with self.subTest(tail=tail):
                first, last = split_events(b'data: {"a":\ndata: 2}\n\ndata: {"tail": true}' + tail)
                self.assertEqual((first.data, last.data), ({"a": 2}, {"tail": True}))
                followed = split_events(last.raw + first.raw)
                self.assertEqual([event.data for event in followed if event.data], [{"tail": True}, {"a": 2}])


if __name__ == "__main__":
    unittest.main()
