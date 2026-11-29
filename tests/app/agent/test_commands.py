"""Commands the GUI queues for the agent: typed messages, test callouts and stopping speech."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Mapping, Sequence
from unittest import mock

import pytest

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.voice.base import LLMClient, StreamChunk, TextDelta, Turn, TurnSource
from racing.app.agent.voice.fake import FakeVoiceBackend
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.agent.voice.turn_based.pipeline import VoicePipeline
from racing.app.harness.harness import Harness
from racing.app.harness.records import ConversationTurnRecord, EventRecord, ToolResult


class _QueueHarness(Harness):
    def __init__(self, commands: list[dict[str, Any]]) -> None:
        self.commands = commands
        self.outcomes: dict[int, tuple[bool, Any]] = {}
        self.turns: list[ConversationTurnRecord] = []

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        return ToolResult.unavailable("not used")

    def list_tools(self, provider: str = "canonical") -> list[dict[str, Any]]:
        return []

    def poll_events(self) -> list[EventRecord]:
        return []

    def take_commands(self) -> list[dict[str, Any]]:
        commands, self.commands = self.commands, []
        return commands

    def complete_command(self, command_id: int, *, ok: bool, result: Any) -> None:
        self.outcomes[command_id] = (ok, result)

    def record_conversation_turn(self, turn: ConversationTurnRecord) -> int | None:
        self.turns.append(turn)
        return len(self.turns)


def _run(commands: list[dict[str, Any]]) -> _QueueHarness:
    harness = _QueueHarness([{"id": i, "payload": {}, **c} for i, c in enumerate(commands, 1)])
    agent = RaceEngineerAgent(harness=harness, backend=FakeVoiceBackend(harness, mock.MagicMock()),
                              audio_io=mock.MagicMock(), clock=lambda: 100.0)

    async def main() -> None:
        await agent.run(duration_s=0.4, poll_interval_s=0.01)
        await agent.stop()

    asyncio.run(main())
    return harness


def test_a_typed_message_is_answered_and_recorded_as_a_text_turn() -> None:
    harness = _run([{"kind": "text_message", "payload": {"text": "How is the fuel?"}}])
    assert harness.outcomes[1] == (True, {"text_out": "Copy 'How is the fuel?'.", "cancelled": False})
    assert [(t.turn_kind, t.text_in) for t in harness.turns] == [("driver_text", "How is the fuel?")]


def test_a_test_callout_plays_through_the_scheduler() -> None:
    harness = _run([{"kind": "test_callout", "payload": {"event_type": "yellow_flag"}}])
    ok, result = harness.outcomes[1]
    assert ok and "Yellow" in result["text_out"]


@pytest.mark.parametrize("command", [
    {"kind": "text_message", "payload": {"text": "  "}},
    {"kind": "test_callout", "payload": {"event_type": "lap_completed"}},  # not a fixed callout
    {"kind": "reboot"},
])
def test_a_bad_command_fails_without_stopping_the_engineer(command: dict[str, Any]) -> None:
    harness = _run([command, {"kind": "cancel_speech"}])
    assert harness.outcomes[1][0] is False and harness.outcomes[1][1]["error"]
    assert harness.outcomes[2] == (True, {})  # the next command still ran


class _EchoLLM(LLMClient):
    accepts_audio = False
    emits_audio = True  # no TTS needed

    def __init__(self) -> None:
        self.seen: list[list[Mapping[str, Any]]] = []

    async def stream(self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]
                     ) -> AsyncIterator[StreamChunk]:
        self.seen.append(list(messages))
        yield TextDelta("Box this lap.")


def test_turn_based_typed_messages_skip_speech_to_text() -> None:
    llm = _EchoLLM()
    stt = mock.AsyncMock()
    harness = _QueueHarness([])
    audio_io = mock.MagicMock()
    backend = TurnBasedBackend(VoicePipeline(stt=stt, llm=llm, tts=None, audio_io=audio_io, harness=harness),
                               harness, audio_io, clock=lambda: 0.0)

    async def main() -> Turn:
        await backend.start([], "prompt")
        return await backend.text_turn("Should I pit?")

    turn = asyncio.run(main())
    assert (turn.source, turn.text_in, turn.text_out) == (TurnSource.TEXT, "Should I pit?", "Box this lap.")
    assert llm.seen[0][-1]["content"] == "Should I pit?"
    stt.transcribe.assert_not_called()
