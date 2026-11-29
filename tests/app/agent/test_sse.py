"""iter_sse_data: SSE framing edge cases."""

from __future__ import annotations

import asyncio

from racing.app.agent.voice.turn_based.providers.http import iter_sse_data


class _Body:
    def __init__(self, chunks: list[bytes | str]) -> None:
        self.chunks = chunks

    async def iter_any(self):
        for chunk in self.chunks:
            yield chunk


def _events(chunks: list[bytes | str]) -> list[str]:
    async def collect() -> list[str]:
        return [data async for data in iter_sse_data(_Body(chunks))]

    return asyncio.run(collect())


def test_events_split_across_chunks_with_comments_and_crlf() -> None:
    assert _events([b": keep-alive\r\n", b"data: {\"a\"", b": 1}\r\n\r\ndata: x\n", b"data: y\n\n"]) == [
        '{"a": 1}',
        "x\ny",
    ]


def test_trailing_event_without_blank_line_and_other_fields() -> None:
    assert _events(["event: message\ndata: one\n\nid: 7\ndata: two"]) == ["one", "two"]
    assert _events([b"\n\n: only comments\n\n"]) == []
