import asyncio
import unittest
from collections.abc import AsyncIterator

from llmswitch import feed
from llmswitch.feed import Feed


async def collect(*steps: bytes | float | Exception, head: bytes = b"", idle_s: float = 5) -> tuple[list[bytes], Feed]:
    """What leaves when chunks, pauses in seconds and a failure arrive."""

    async def chunks() -> AsyncIterator[bytes]:
        for step in steps:
            if isinstance(step, Exception):
                raise step
            if isinstance(step, bytes):
                yield step
            else:
                await asyncio.sleep(step)

    source = Feed(chunks(), head)
    filling = asyncio.create_task(source.fill())
    out = []
    while (data := await source.take(idle_s)) is not None:
        out.append(data)
    await filling
    return out, source


class TestFeed(unittest.IsolatedAsyncioTestCase):
    async def test_what_arrives_together_leaves_together(self):
        out, _ = await collect(b"b\n\n", b"c\n\n", 0.05, b"d\n\n", head=b"a\n\n")
        self.assertEqual(out, [b"a\n\n", b"b\n\nc\n\n", b"d\n\n"])  # the head does not wait

    async def test_only_whole_events_leave(self):
        for end in (b"\n\n", b"\r\n\r\n", b"\r\r"):
            with self.subTest(end=end):
                out, _ = await collect(b"a" + end + b"b", 0.05, end[:1], 0.05, end[1:] + b"c", 0.05)
                self.assertEqual(out, [b"a" + end, b"b" + end, b"c"])

    async def test_silence_is_reported_even_while_an_event_is_incomplete(self):
        out, _ = await collect(b"a\n\nb", 0.06, b"b", 0.06, b"\n\n", idle_s=0.1)
        self.assertEqual(out, [b"a\n\n", b"", b"bb\n\n"])

    async def test_failure_drops_the_incomplete_event(self):
        error = ConnectionError()
        out, source = await collect(b"a\n\nhalf", error)
        self.assertEqual((out, source.failure), ([b"a\n\n"], error))
        out, source = await collect(b"a\n\nrest")
        self.assertEqual((b"".join(out), source.failure), (b"a\n\nrest", None))

    async def test_slow_reader_holds_back_the_source(self):
        taken = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal taken
            for _ in range(50):
                taken += 1
                yield b"x" * (feed.MAX_WAITING // 10) + b"\n\n"

        source = Feed(chunks())
        filling = asyncio.create_task(source.fill())
        await asyncio.sleep(0.05)
        self.assertLess(taken, 15)
        total = 0
        while (data := await source.take(5)) is not None:
            total += data.count(b"\n\n")
        self.assertEqual(total, 50)
        await filling

    async def test_one_event_larger_than_the_buffer(self):
        part = b"x" * feed.MAX_WAITING
        out, _ = await collect(part, 0.01, part, 0.01, part, b"\n\n")
        self.assertEqual(out, [part * 3 + b"\n\n"])


if __name__ == "__main__":
    unittest.main()
