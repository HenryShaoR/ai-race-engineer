"""The engineer's logs: complete, and never a secret."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.audio import (
    AudioIO,
    MemoryAudioOutputStream,
)
from racing.app.agent.voice import GeminiLiveBackend
from racing.app.agent.voice.realtime.transport import redact_ws_url
from racing.app.harness import LocalHarness
from racing.common.config import RealtimeConfig
from tests.support.fakes import FakeClock
from tests.support.race_db import insert_event, seed_race_db
from tests.support.voice import FakeAudioInputStream, FakeWebSocketTransport


class AgentLoggingTests(unittest.IsolatedAsyncioTestCase):
    def test_redact_ws_url_masks_secrets_only(self) -> None:
        gem = "wss://generativelanguage.googleapis.com/ws/model?key=AIza-super-secret-999&alt=json"
        red_gem = redact_ws_url(gem)
        self.assertNotIn("AIza-super-secret-999", red_gem)
        self.assertIn("key=%2A%2A%2A", red_gem)
        self.assertIn("alt=json", red_gem)

        oai = "wss://api.openai.com/v1/realtime?model=gpt-realtime"
        self.assertEqual(redact_ws_url(oai), oai)

    async def test_verbose_logs_cover_pipeline_without_leaking_secrets(self) -> None:
        clock = FakeClock(500.0)
        secret_key = "AIza-super-secret-999"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v4_logs.db"
            sid = seed_race_db(db_path, now_s=clock.now)
            insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=clock.now,
                valid_until=clock.now + 30.0,
                payload={"rewound_to_lap": 14},
            )

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=clock, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        session_max_age_s=60.0,
                    ),
                    harness,
                    audio_io,
                    api_key=secret_key,
                    ptt_enabled=True,
                    transport_factory=lambda: FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                )

                with self.assertLogs("racing", level="DEBUG") as logs:
                    async with agent:
                        for ev in harness.poll_events():
                            await agent.handle_event(ev)
                        clock.advance(65.0)
                        await backend.maybe_resync()

                joined = "\n".join(logs.output)
                self.assertNotIn(secret_key, joined)
                self.assertIn("Opening realtime session", joined)
                self.assertIn("Realtime session ready", joined)
                self.assertIn("EventPolicy.decide(flashback", joined)
                self.assertIn("Resyncing realtime session", joined)
                self.assertIn("Harness.call(get_race_summary", joined)
