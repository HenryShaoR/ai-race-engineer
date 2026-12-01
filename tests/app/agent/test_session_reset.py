"""A new session (e.g. a restarted race) gives the agent a fresh conversation."""

from __future__ import annotations

import types
import unittest
from typing import Any, Mapping
from unittest import mock

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.voice.fake import FakeVoiceBackend
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.harness.harness import Harness
from racing.app.harness.records import EventRecord, ToolResult
from racing.common.events.catalog import EventType


class _SessionHarness(Harness):
    def __init__(self) -> None:
        self.session_id: int | None = 1
        self.game_id: str | None = "lmu"
        self.tools: list[dict[str, Any]] = [{"name": "get_fuel_status"}]

    def call(self, name: str, args: Mapping[str, Any] | None = None) -> ToolResult:
        return ToolResult.unavailable("not used")

    def list_tools(self, provider: str = "canonical") -> list[dict[str, Any]]:
        return list(self.tools)

    def poll_events(self) -> list[EventRecord]:
        return []

    def active_game_id(self) -> str | None:
        return self.game_id

    def active_session_id(self) -> int | None:
        return self.session_id


def _agent(harness: _SessionHarness, backend: Any) -> RaceEngineerAgent:
    return RaceEngineerAgent(harness=harness, backend=backend, audio_io=mock.MagicMock(), clock=lambda: 100.0)


class AgentSessionResetTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_session_keeps_conversation(self) -> None:
        harness = _SessionHarness()
        backend = FakeVoiceBackend(harness, mock.MagicMock())
        agent = _agent(harness, backend)
        await agent.start()
        await agent.sync_session()
        self.assertEqual(getattr(backend, "reset_count", 0), 0)

    async def test_new_session_resets_backend_policy_and_tools(self) -> None:
        harness = _SessionHarness()
        backend = FakeVoiceBackend(harness, mock.MagicMock())
        agent = _agent(harness, backend)
        await agent.start()
        finished = EventRecord(id=1, session_id=1, type=EventType.RACE_FINISHED, priority=1, lap=5,
                               created_at=100.0, critical=True)
        agent.policy.decide(finished, now_s=100.0)  # the previous race finished
        self.assertTrue(agent.policy.race_finished_seen)

        harness.session_id = 2
        harness.tools = [{"name": "get_fuel_status"}, {"name": "get_gap"}]
        await agent.sync_session()

        self.assertEqual(backend.reset_count, 1)
        self.assertEqual([t["name"] for t in backend.tools], ["get_fuel_status", "get_gap"])
        self.assertIn("Le Mans Ultimate", backend.system_prompt)
        self.assertFalse(agent.policy.race_finished_seen)

        await agent.sync_session()  # no further change
        self.assertEqual(backend.reset_count, 1)

    async def test_first_session_after_startup_does_not_reset(self) -> None:
        harness = _SessionHarness()
        harness.session_id = None
        harness.game_id = None
        backend = FakeVoiceBackend(harness, mock.MagicMock())
        agent = _agent(harness, backend)
        await agent.start()

        harness.session_id = 1
        harness.game_id = "rf2"
        await agent.sync_session()
        self.assertEqual(getattr(backend, "reset_count", 0), 0)
        self.assertIn("rFactor 2", agent.system_prompt)

    async def test_turn_based_reset_clears_history(self) -> None:
        harness = _SessionHarness()
        pipeline = types.SimpleNamespace(llm=types.SimpleNamespace(provider_schema="canonical"))
        backend = TurnBasedBackend(pipeline, harness, mock.MagicMock(), clock=lambda: 100.0)  # type: ignore[arg-type]
        await backend.start([], "old prompt")
        backend._record_in_history("what lap is it", "Lap 5 of 5.")
        backend._compaction_summary = "old race summary"
        backend._pending_context.append((mock.MagicMock(), 99.0))

        await backend.reset_session([{"name": "get_gap"}], "new prompt")

        self.assertEqual(backend.conversation_messages, [])
        self.assertIsNone(backend.compaction_summary)
        self.assertEqual(backend.pending_context_count, 0)
        self.assertEqual(backend._build_messages(), [{"role": "system", "content": "new prompt"}])

    async def test_realtime_reset_reconnects_with_new_session_context(self) -> None:
        from racing.app.agent.voice.realtime.gemini import GeminiLiveBackend
        from racing.common.config import RealtimeConfig

        harness = _SessionHarness()
        backend = GeminiLiveBackend(
            RealtimeConfig(model="gemini-test", voice="Orus"), harness, mock.MagicMock(), api_key="AIza-test"
        )
        backend._started = True
        await backend.reset_session([{"name": "get_gap"}], "new prompt")

        self.assertTrue(backend._needs_reconnect())
        self.assertEqual(backend._system_prompt, "new prompt")
        self.assertEqual(backend._tools, [{"name": "get_gap"}])
        with mock.patch(
            "racing.app.agent.voice.realtime.base.build_race_context_snapshot", return_value={"lap": 1}
        ):
            self.assertIn("A new session has started", backend._build_resync_summary())


if __name__ == "__main__":
    unittest.main()
