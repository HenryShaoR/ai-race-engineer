"""A new session (e.g. a restarted race) gives the agent a fresh conversation."""

from __future__ import annotations

import json
import unittest
from collections.abc import Mapping
from typing import Any
from unittest import mock

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.voice.fake import FakeVoiceBackend
from racing.app.agent.voice.turn_based.backend import TurnBasedBackend
from racing.app.harness.harness import Harness
from racing.app.harness.records import EventRecord, ToolResult
from racing.common.config import TurnBasedConfig
from racing.common.events.catalog import EventType
from tests.support.voice import FakeWebSocketTransport, RecordingPipeline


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
        pipeline = RecordingPipeline(reply="Lap 5 of 5.")
        # One remembered exchange, so the second turn compacts the first into a summary.
        config = TurnBasedConfig(max_history_turns=1, keep_recent_turns=1)
        backend = TurnBasedBackend(pipeline, harness, mock.MagicMock(), config=config, clock=lambda: 100.0)  # type: ignore[arg-type]
        await backend.start([], "old prompt")
        await backend.text_turn("what lap is it")
        await backend.text_turn("and the gap")
        lap = EventRecord(id=1, session_id=1, type=EventType.LAP_COMPLETED, priority=3, lap=5, created_at=99.0)
        await backend.event_turn(lap, respond=False)
        self.assertIsNotNone(backend.compaction_summary)
        self.assertEqual(backend.pending_context_count, 1)

        await backend.reset_session([{"name": "get_gap"}], "new prompt")

        self.assertEqual(backend.conversation_messages, [])
        self.assertIsNone(backend.compaction_summary)
        self.assertEqual(backend.pending_context_count, 0)
        await backend.text_turn("fresh start")
        self.assertEqual(pipeline.sent[-1], [{"role": "system", "content": "new prompt"}])
        self.assertIsNone(pipeline.prefixes[-1])

    async def test_realtime_reset_reconnects_with_new_session_context(self) -> None:
        from racing.app.agent.voice.realtime.gemini import GeminiLiveBackend
        from racing.common.config import RealtimeConfig

        transports: list[FakeWebSocketTransport] = []

        def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
            if "setup" in msg:
                ws.push_incoming({"setupComplete": {}})

        def _make_transport() -> FakeWebSocketTransport:
            transports.append(FakeWebSocketTransport(on_send=_on_send))
            return transports[-1]

        harness = _SessionHarness()
        backend = GeminiLiveBackend(
            RealtimeConfig(model="gemini-3.8-live", voice="Orus"), harness, mock.MagicMock(), api_key="AIza-test",
            transport_factory=_make_transport,
        )
        await backend.start([{"name": "get_fuel_status"}], "old prompt")
        try:
            await backend.reset_session([{"name": "get_gap"}], "new prompt")
            with mock.patch(
                "racing.app.agent.voice.realtime.base.build_race_context_snapshot", return_value={"lap": 1}
            ):
                self.assertTrue(await backend.maybe_resync())

            self.assertEqual(len(transports), 2)
            setup = json.dumps(transports[1].sent[0]["setup"])
            self.assertIn("new prompt", setup)
            self.assertIn("get_gap", setup)
            self.assertNotIn("get_fuel_status", setup)
            injected = json.dumps([m for m in transports[1].sent if "clientContent" in m])
            self.assertIn("A new session has started", injected)
        finally:
            await backend.stop()


if __name__ == "__main__":
    unittest.main()
