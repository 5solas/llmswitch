"""Hands a streamed answer on in whole events, and everything that arrived together in one piece."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

MAX_WAITING = 2**20  # bytes held for a slow reader before the source is left alone for a while
_EVENT_ENDS = (b"\n\n", b"\r\n\r\n", b"\r\r")


def _end_of_events(data: bytes) -> int:
    """Where the last complete event ends, 0 when there is none."""
    return max(data.rfind(end) + len(end) if end in data else 0 for end in _EVENT_ENDS)


class Feed:
    """One task runs ``fill()``, another one calls ``take()``.

    Splitting these two is what keeps many fast streams cheap: while the reader is busy, small chunks pile up and
    leave as one. Only whole events leave, so the caller may put its own events in between.
    """

    def __init__(self, chunks: AsyncIterator[bytes], head: bytes = b"") -> None:
        self.failure: Exception | None = None  # why the source broke off
        self._chunks = chunks
        self._parts = [head]
        self._waiting = len(head)
        self._ended = False
        self._ready = asyncio.Event()
        self._room = asyncio.Event()
        if head:
            self._ready.set()

    async def fill(self) -> None:
        """Read the source to its end. Never raises for a source that breaks; see ``failure``."""
        try:
            async for chunk in self._chunks:
                self._parts.append(chunk)
                self._waiting += len(chunk)
                self._ready.set()
                if self._waiting > MAX_WAITING:
                    self._room.clear()
                    await self._room.wait()
        except Exception as exc:
            self.failure = exc
        finally:
            self._ended = True
            self._ready.set()

    async def take(self, idle_s: float | None) -> bytes | None:
        """The events that are complete by now; b"" after ``idle_s`` seconds without any; None at the end."""
        if events := self._complete():
            return events
        if self._ended:
            return None
        try:
            async with asyncio.timeout(idle_s):
                while True:
                    await self._ready.wait()
                    if events := self._complete():
                        return events
                    if self._ended:
                        return None
        except TimeoutError:
            return b""

    def _complete(self) -> bytes:
        self._ready.clear()
        data = b"".join(self._parts)
        if self._ended and self.failure is None:
            end = len(data)  # the last event may lack its blank line
        else:
            end = _end_of_events(data)
        self._parts = [data[end:]]
        self._waiting = len(data) - end
        self._room.set()
        return data[:end]
