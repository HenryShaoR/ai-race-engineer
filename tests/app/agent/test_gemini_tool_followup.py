"""Gemini Live: waiting for the spoken follow-up after a tool call; flashbacks."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from racing.app.agent import EventAction, RaceEngineerAgent
from racing.app.agent.audio import (
    AudioFormat,
    AudioIO,
    MemoryAudioOutputStream,
)
from racing.app.agent.voice import (
    FakeVoiceBackend,
    GeminiLiveBackend,
    synthesize_tone_pcm,
)
from racing.app.harness import LocalHarness
from racing.common.config import RealtimeConfig
from tests.support.events import fresh_event
from tests.support.fakes import FakeClock
from tests.support.race_db import seed_race_db
from tests.support.voice import FakeAudioInputStream, FakeWebSocketTransport


class GeminiToolFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_intermediate_turn_complete_waits_for_spoken_tool_followup(self) -> None:
        import base64

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_followup.db"
            seed_race_db(db_path, now_s=clock.now)
            pcm_out = synthesize_tone_pcm(60, sample_rate_hz=24000, freq_hz=520.0)

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "realtimeInput" in msg:
                    ri = msg["realtimeInput"]
                    if isinstance(ri, dict) and "activityEnd" in ri:
                        ws.push_incoming(
                            {
                                "toolCall": {
                                    "functionCalls": [
                                        {
                                            "id": "call-gap-1",
                                            "name": "get_gap_to",
                                            "args": {"target": "ahead"},
                                        }
                                    ]
                                }
                            }
                        )
                elif "toolResponse" in msg:
                    # Gemini Live emits an intermediate turnComplete before streaming the spoken answer
                    ws.push_incoming(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "gap ahead"},
                                "turnComplete": True,
                            }
                        }
                    )
                    ws.push_incoming(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "Norris is 2.3s ahead."},
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_out).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "turnComplete": True,
                            }
                        }
                    )

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=16000, channels=1))
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=clock) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                    ),
                    harness,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=lambda: FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    clip = synthesize_tone_pcm(100, sample_rate_hz=16000)
                    turn = await asyncio.wait_for(agent.on_driver_clip(clip), timeout=2.0)
                    self.assertEqual(turn.text_out, "Norris is 2.3s ahead.")
                    self.assertEqual(turn.tool_calls[0]["name"], "get_gap_to")
                    self.assertGreater(len(out_stream.all_bytes()), 0)

    async def test_gemini_tool_followup_timeout_completes_cleanly(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_followup_timeout.db"
            seed_race_db(db_path, now_s=clock.now)

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "realtimeInput" in msg:
                    ri = msg["realtimeInput"]
                    if isinstance(ri, dict) and "activityEnd" in ri:
                        ws.push_incoming(
                            {
                                "toolCall": {
                                    "functionCalls": [
                                        {
                                            "id": "call-gap-2",
                                            "name": "get_gap_to",
                                            "args": {"target": "ahead"},
                                        }
                                    ]
                                }
                            }
                        )
                elif "toolResponse" in msg:
                    ws.push_incoming({"serverContent": {"turnComplete": True}})

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=16000, channels=1))
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=clock) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                    ),
                    harness,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=lambda: FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                backend.turns.tool_followup_timeout_s = 0.05
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    clip = synthesize_tone_pcm(100, sample_rate_hz=16000)
                    turn = await asyncio.wait_for(agent.on_driver_clip(clip), timeout=2.0)
                    self.assertIsNone(turn.text_out)
                    self.assertEqual(turn.tool_calls[0]["name"], "get_gap_to")

    async def test_flashback_drops_queued_proactive_turns(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "flashback_drop.db"
            seed_race_db(db_path, now_s=clock.now)
            harness = LocalHarness.from_db(db_path, clock=clock)
            try:
                audio_io = AudioIO(
                    input_stream=FakeAudioInputStream(),
                    output_stream=MemoryAudioOutputStream(),
                )
                backend = FakeVoiceBackend(
                    harness, audio_io, event_audio_ms=120, event_chunk_count=6, event_chunk_delay_s=0.03
                )
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                )
                async with agent:
                    ev1 = fresh_event(
                        "penalty_issued",
                        lap=4,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        dedupe_key="pen:1",
                        payload={"seconds": 5, "is_player": True},
                    )
                    ev2 = fresh_event(
                        "position_changed",
                        lap=4,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        dedupe_key="pos:4->3:4",
                        payload={"previous_position": 4, "new_position": 3, "delta": 1},
                    )
                    # Enqueue two proactive items via handle_event; ev1 starts, ev2 sits in queue
                    await agent.handle_event(ev1)
                    await agent.handle_event(ev2)
                    await asyncio.sleep(0.01)
                    self.assertEqual(agent.scheduler.queued_count, 1)

                    fb = fresh_event(
                        "flashback",
                        lap=4,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        dedupe_key="flashback:150.000",
                        payload={"from_game_time_s": 160.0, "to_game_time_s": 150.0},
                    )
                    dec_fb = await agent.handle_event(fb)
                    self.assertEqual(dec_fb.action, EventAction.INJECT_SILENT)
                    self.assertEqual(agent.scheduler.queued_count, 0)
                    await asyncio.sleep(0.25)
                    # Only ev1 (which had already started) should finish, not queued ev2
                    self.assertEqual(len(backend.history), 1)
                    self.assertEqual(backend.history[0].text_in, "[event:penalty_issued]")
            finally:
                harness.close()
