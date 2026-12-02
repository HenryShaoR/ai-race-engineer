"""The agent records each event decision and publishes its status for the GUI's engineer view."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any
from unittest import mock

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.voice.fake import FakeVoiceBackend
from racing.app.harness.harness import Harness
from racing.app.harness.records import EventRecord, ToolResult


class _RecordingHarness(Harness):
    def __init__(self, events: list[EventRecord] | None = None) -> None:
        self.events = list(events or [])
        self.decisions: list[tuple[str, str, str]] = []
        self.statuses: list[dict[str, Any]] = []

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        return ToolResult.unavailable("not used")

    def list_tools(self, provider: str = "canonical") -> list[dict[str, Any]]:
        return []

    def poll_events(self) -> list[EventRecord]:
        events, self.events = self.events, []
        return events

    def record_decision(self, event: EventRecord, action: str, reason: str) -> None:
        self.decisions.append((event.type, action, reason))

    def publish_status(self, status: dict[str, Any]) -> None:
        self.statuses.append(status)


def _event(kind: str, created_at: float = 100.0) -> EventRecord:
    return EventRecord(id=1, session_id=1, type=kind, priority=2, lap=3, created_at=created_at, valid_until=None)


def _agent(harness: _RecordingHarness) -> RaceEngineerAgent:
    backend = FakeVoiceBackend(harness, mock.MagicMock())
    return RaceEngineerAgent(harness=harness, backend=backend, audio_io=mock.MagicMock(), clock=lambda: 100.0)


def test_every_event_decision_is_recorded_including_drops() -> None:
    harness = _RecordingHarness()
    agent = _agent(harness)

    async def main() -> None:
        await agent.start()
        await agent.handle_event(_event("session_started"))
        await agent.handle_event(_event("session_started"))  # the same event again: a duplicate
        await agent.stop()

    asyncio.run(main())
    assert [d[0] for d in harness.decisions] == ["session_started", "session_started"]
    assert harness.decisions[1][1:] == ("drop", "duplicate")


def test_status_is_published_a_few_times_a_second_and_on_stop() -> None:
    harness = _RecordingHarness()
    agent = _agent(harness)

    async def main() -> None:
        await agent.run(duration_s=0.6, poll_interval_s=0.01)
        await agent.stop()

    asyncio.run(main())
    assert 2 <= len(harness.statuses) <= 5  # every 0.25 s, plus once when it stops
    last = harness.statuses[-1]
    assert last["running"] is False and last["backend"] == "FakeVoiceBackend"
    assert "yellow_flag" in last["callout_clips"]
    json.dumps(last)  # stored as JSON


def test_turns_about_an_event_carry_its_id() -> None:
    from racing.app.harness.records import ConversationTurnRecord

    class _Turns(_RecordingHarness):
        def __init__(self) -> None:
            super().__init__()
            self.turns: list[ConversationTurnRecord] = []

        def record_conversation_turn(self, turn: ConversationTurnRecord) -> int | None:
            self.turns.append(turn)
            return len(self.turns)

    harness = _Turns()
    agent = _agent(harness)
    callout = EventRecord(id=41, session_id=1, type="yellow_flag", priority=1, lap=2, created_at=100.0)
    proactive = EventRecord(id=42, session_id=1, type="pit_entry", priority=2, lap=2, created_at=100.0)

    async def main() -> None:
        await agent.start()
        await (await agent.scheduler.submit_fixed_callout(callout))
        await (await agent.scheduler.submit_proactive_turn(proactive))
        await agent.stop()

    asyncio.run(main())
    assert [(t.turn_kind, t.event_id) for t in harness.turns] == [("fixed_callout", 41), ("proactive_event", 42)]
