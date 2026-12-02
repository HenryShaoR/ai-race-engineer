"""Fakes for the voice stack: microphone, keyboard, realtime transport and turn-based pipeline."""

from __future__ import annotations

import asyncio
import types
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any

from racing.app.agent.audio import AudioFormat, AudioInputStream, KeyboardBackend, key_name_to_vk
from racing.app.agent.voice.base import Turn
from racing.app.agent.voice.realtime.transport import WebSocketTransport


class FakeAudioInputStream(AudioInputStream):
    """Microphone stand-in: ``push_chunk`` audio, and the next read returns it."""

    def __init__(self, fmt: AudioFormat = AudioFormat()) -> None:
        self.fmt = fmt
        self.started = False
        self.stopped = False
        self._chunks: deque[bytes] = deque()

    def push_chunk(self, pcm: bytes) -> None:
        self._chunks.append(pcm)

    def start(self) -> None:
        self.started = True

    def read_available(self) -> bytes:
        if not self._chunks:
            return b""
        data = b"".join(self._chunks)
        self._chunks.clear()
        return data

    def stop(self) -> None:
        self.stopped = True


class FakeKeyboardBackend(KeyboardBackend):
    """Keyboard stand-in: ``press`` / ``release`` keys by name."""

    def __init__(self) -> None:
        self.held_vks: set[int] = set()

    def press(self, key_name: str) -> None:
        self.held_vks.add(key_name_to_vk(key_name))

    def release(self, key_name: str) -> None:
        self.held_vks.discard(key_name_to_vk(key_name))

    def is_key_down(self, vk: int) -> bool:
        return int(vk) in self.held_vks

    def pressed_vks(self) -> set[int]:
        return set(self.held_vks)


class FakeWebSocketTransport(WebSocketTransport):
    """Realtime transport stand-in: records ``sent`` messages; ``push_incoming`` feeds replies (None closes)."""

    def __init__(self, on_send=None) -> None:
        self._connected = False
        self.closed = False
        self.url: str = ""
        self.headers: dict[str, str] = {}
        self.sent: list[dict[str, object]] = []
        self._incoming: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._on_send = on_send

    @property
    def connected(self) -> bool:
        return self._connected and not self.closed

    async def connect(self, url: str, headers=None) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self._connected = True
        self.closed = False

    def push_incoming(self, msg: dict[str, object] | None) -> None:
        self._incoming.put_nowait(msg)

    async def send_json(self, payload) -> None:
        item = dict(payload)
        self.sent.append(item)
        if self._on_send is not None:
            res = self._on_send(item, self)
            if asyncio.iscoroutine(res):
                await res

    async def receive_json(self) -> dict[str, object] | None:
        return await self._incoming.get()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._connected = False
            self._incoming.put_nowait(None)

class RecordingPipeline:
    """A turn-based VoicePipeline stand-in: answers every turn with ``reply`` and records what the model was sent."""

    def __init__(self, reply: str = "Copy.") -> None:
        self.reply = reply
        self.llm = types.SimpleNamespace(provider_schema="canonical", accepts_audio=False)
        self.stt = None
        self.tts = None
        self.sent: list[list[dict[str, Any]]] = []  # the messages of each turn
        self.prefixes: list[str | None] = []

    async def run_turn(
        self,
        turn: Turn,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        user_prompt: str | None = None,
        user_prefix: str | None = None,
        cancel_event: Any = None,
    ) -> Turn:
        self.sent.append([dict(m) for m in messages])
        self.prefixes.append(user_prefix)
        turn.text_out = self.reply
        return turn
