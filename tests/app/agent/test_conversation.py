"""Conversation turns: persisted, resynced, and the proactive prompts built from events."""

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
    ScriptedTurn,
    Turn,
    synthesize_tone_pcm,
)
from racing.app.harness import LocalHarness
from racing.common.config import RealtimeConfig
from racing.devtools.inspect_db import inspect_database
from tests.support.events import fresh_event
from tests.support.fakes import FakeClock
from tests.support.race_db import seed_race_db
from tests.support.voice import FakeAudioInputStream, FakeWebSocketTransport


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_turns_persisted_with_session_lap_tools_and_pre_session_support(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "conv_persist.db"

            # 1. Pre-session radio check persists cleanly with nullable session_id
            with LocalHarness.from_db(db_path, clock=clock) as harness_empty:
                audio_io_empty = AudioIO(input_stream=FakeAudioInputStream(), output_stream=MemoryAudioOutputStream())
                backend_empty = FakeVoiceBackend(
                    harness_empty,
                    audio_io_empty,
                    scripted_turns=[ScriptedTurn(transcript="radio check", reply="Loud and clear.")],
                )
                async with RaceEngineerAgent(
                    harness=harness_empty,
                    backend=backend_empty,
                    audio_io=audio_io_empty,
                    clock=clock,
                ) as pre_agent:
                    await pre_agent.on_driver_clip(synthesize_tone_pcm(60))

                pre_rows = harness_empty.recent_conversation()
                self.assertEqual(len(pre_rows), 1)
                self.assertIsNone(pre_rows[0].session_id)
                self.assertIsNone(pre_rows[0].lap)
                self.assertEqual(pre_rows[0].turn_kind, "driver")
                self.assertEqual(pre_rows[0].text_in, "radio check")
                self.assertEqual(pre_rows[0].text_out, "Loud and clear.")

            # 2. Active session turns (driver with tool calls, proactive event, fixed callout) persist & inspect cleanly
            sid = seed_race_db(db_path, now_s=clock.now)
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                out_stream = MemoryAudioOutputStream()
                audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)
                backend = FakeVoiceBackend(
                    harness,
                    audio_io,
                    scripted_turns=[
                        ScriptedTurn(
                            transcript="what lap and position am I",
                            tool_calls=(("get_race_summary", {}),),
                            reply="Lap 14, P3.",
                            audio_duration_ms=40,
                        )
                    ],
                )
                async with RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                ) as agent:
                    await agent.on_driver_clip(synthesize_tone_pcm(80))
                    clock.advance(2.0)
                    await agent.on_fixed_callout(
                        fresh_event(
                            "yellow_flag",
                            critical=True,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={"sector": 2},
                        )
                    )
                    clock.advance(2.0)
                    await agent.on_event(
                        fresh_event(
                            "penalty_issued",
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={"seconds": 5},
                        ),
                        respond=True,
                    )

                rows = harness.recent_conversation()
                self.assertEqual(len(rows), 3)
                self.assertEqual([r.turn_kind for r in rows], ["driver", "fixed_callout", "proactive_event"])
                for r in rows:
                    self.assertEqual(r.session_id, sid)
                    self.assertEqual(r.lap, 14)

                self.assertEqual(rows[0].text_in, "what lap and position am I")
                self.assertEqual(rows[0].text_out, "Lap 14, P3.")
                self.assertEqual(rows[0].tool_calls[0]["name"], "get_race_summary")
                self.assertIn("total_ms", rows[0].latency_ms)

                self.assertEqual(rows[1].provider, "callout")
                self.assertEqual(rows[1].text_in, "[callout:yellow_flag]")
                self.assertEqual(rows[1].text_out, "Yellow flag sector 2.")

                self.assertEqual(rows[2].text_in, "[event:penalty_issued]")
                self.assertIn("penalty_issued", rows[2].text_out or "")

            summary = inspect_database(db_path, session_id=sid)
            self.assertEqual(len(summary["conversation_turns"]), 3)
            self.assertEqual(summary["conversation_turns"][0]["text_out"], "Lap 14, P3.")

    async def test_resync_summary_includes_recent_conversation_from_db(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "conv_resync.db"
            seed_race_db(db_path, now_s=clock.now)

            transports: list[FakeWebSocketTransport] = []

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            def _make_transport() -> FakeWebSocketTransport:
                ws = FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=clock) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                        session_max_age_s=60.0,
                    ),
                    harness,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    agent.record_turn(
                        Turn(text_in="how are tyres", text_out="Tyres look good.", cancelled=False)
                    )
                    clock.advance(65.0)
                    await backend.resync_session()

                resync_msgs = [m for m in transports[1].sent if "clientContent" in m]
                self.assertTrue(resync_msgs)
                text = resync_msgs[-1]["clientContent"]["turns"][0]["parts"][0]["text"]
                self.assertIn("recent_conversation", text)
                self.assertIn("how are tyres", text)
                self.assertIn("Tyres look good.", text)

    async def test_lap_completed_python_filtering_and_proactive_prompt(self) -> None:
        import base64

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "proactive_lap.db"
            seed_race_db(db_path, now_s=clock.now)

            client_msgs: list[tuple[bool, str]] = []

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "clientContent" in msg:
                    cc = msg["clientContent"]
                    text = cc["turns"][0]["parts"][0]["text"]
                    turn_complete = bool(cc.get("turnComplete"))
                    client_msgs.append((turn_complete, text))
                    if turn_complete:
                        ws.push_incoming(
                            {
                                "serverContent": {
                                    "outputTranscription": {"text": "New personal best, 1:21.5."},
                                    "modelTurn": {
                                        "parts": [
                                            {
                                                "inlineData": {
                                                    "mimeType": "audio/pcm;rate=24000",
                                                    "data": base64.b64encode(b"\x01\x00" * 40).decode("ascii"),
                                                }
                                            }
                                        ]
                                    },
                                    "turnComplete": True,
                                }
                            }
                        )

            out_stream = MemoryAudioOutputStream()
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
                    # 1. Routine lap -> INJECT_SILENT (no turnComplete=true clientContent)
                    d_routine = await agent.handle_event(
                        fresh_event(
                            "lap_completed",
                            lap=5,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            dedupe_key="lap_completed:5",
                            payload={
                                "lap_number": 5,
                                "lap_time_ms": 84100,
                                "lap_time": "1:24.100",
                                "is_personal_best": False,
                                "delta_to_prev_ms": 300,
                            },
                        )
                    )
                    self.assertEqual(d_routine.action, EventAction.INJECT_SILENT)
                    self.assertFalse(any(tc for tc, _ in client_msgs))

                    # 2. Personal best lap -> turnComplete=true with [PROACTIVE RADIO CALL and "personal best"
                    clock.advance(80.0)
                    d_pb = await agent.handle_event(
                        fresh_event(
                            "lap_completed",
                            lap=6,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            dedupe_key="lap_completed:6",
                            payload={
                                "lap_number": 6,
                                "lap_time_ms": 81500,
                                "lap_time": "1:21.500",
                                "is_personal_best": True,
                                "delta_to_prev_ms": -2600,
                            },
                        )
                    )
                    self.assertEqual(d_pb.action, EventAction.INJECT_AND_RESPOND)
                    await asyncio.sleep(0.05)
                    spoken_prompts = [t for tc, t in client_msgs if tc]
                    self.assertEqual(len(spoken_prompts), 1)
                    self.assertIn("[PROACTIVE RADIO CALL", spoken_prompts[0])
                    self.assertIn("personal best", spoken_prompts[0])

                    # 3. Session fastest lap -> highlights and prompt announce "new fastest lap of the session"
                    from racing.common.laps import lap_completed_highlights

                    fl_payload = {
                        "lap_number": 7,
                        "lap_time_ms": 79800,
                        "lap_time": "1:19.800",
                        "is_personal_best": True,
                        "is_session_fastest": True,
                        "delta_to_prev_ms": -1700,
                    }
                    self.assertEqual(lap_completed_highlights(fl_payload), ["new fastest lap of the session"])

                    clock.advance(80.0)
                    d_fl = await agent.handle_event(
                        fresh_event(
                            "lap_completed",
                            lap=7,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            dedupe_key="lap_completed:7",
                            payload=fl_payload,
                        )
                    )
                    self.assertEqual(d_fl.action, EventAction.INJECT_AND_RESPOND)
                    await asyncio.sleep(0.05)
                    spoken_prompts = [t for tc, t in client_msgs if tc]
                    self.assertEqual(len(spoken_prompts), 2)
                    self.assertIn("new fastest lap of the session", spoken_prompts[1])
                    self.assertNotIn("new personal best", spoken_prompts[1])

    async def test_position_changed_proactive_prompt_states_places_gained_without_optional_framing(self) -> None:
        import base64

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "proactive_pos.db"
            seed_race_db(db_path, now_s=clock.now)

            prompts_sent: list[str] = []

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "clientContent" in msg:
                    text = msg["clientContent"]["turns"][0]["parts"][0]["text"]
                    prompts_sent.append(text)
                    if msg["clientContent"].get("turnComplete"):
                        ws.push_incoming(
                            {
                                "serverContent": {
                                    "outputTranscription": {"text": "P13 now, gained two places."},
                                    "modelTurn": {
                                        "parts": [
                                            {
                                                "inlineData": {
                                                    "mimeType": "audio/pcm;rate=24000",
                                                    "data": base64.b64encode(b"\x01\x00" * 40).decode("ascii"),
                                                }
                                            }
                                        ]
                                    },
                                    "turnComplete": True,
                                }
                            }
                        )

            out_stream = MemoryAudioOutputStream()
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
                    turn = await agent.on_event(
                        fresh_event(
                            "position_changed",
                            lap=1,
                            created_at=clock.now,
                            valid_until=clock.now + 20.0,
                            dedupe_key="pos:15->13:1",
                            payload={
                                "previous_position": 15,
                                "new_position": 13,
                                "delta": 2,
                                "car_ahead": {"driver_name": "LAWSON", "position": 12, "gap_s": 0.234},
                                "car_behind": {"driver_name": "HADJAR", "position": 14, "gap_s": 65.436},
                            },
                        ),
                        respond=True,
                    )
                    self.assertIsNotNone(turn)
                    assert turn is not None
                    self.assertIn("P13", turn.text_out or "")

                self.assertEqual(len(prompts_sent), 1)
                self.assertIn("[PROACTIVE RADIO CALL", prompts_sent[0])
                self.assertIn("GAINED 2 places", prompts_sent[0])
                self.assertIn("P15 \u2192 P13", prompts_sent[0])
                self.assertIn("LAWSON (+0.2s)", prompts_sent[0])
                self.assertIn("Car behind: P14 HADJAR.", prompts_sent[0])
                self.assertNotIn("HADJAR (-", prompts_sent[0])
                self.assertNotIn("[OPTIONAL RADIO CALL", prompts_sent[0])

    async def test_ptt_release_and_repress_before_ai_speaks_drops_stale_audio_and_tool_call(self) -> None:
        import base64

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repress_ptt.db"
            seed_race_db(db_path, now_s=clock.now)

            transports: list[FakeWebSocketTransport] = []
            turn1_activity_ended = asyncio.Event()
            pcm_turn1 = synthesize_tone_pcm(40, sample_rate_hz=24000, freq_hz=440.0)
            pcm_turn2 = synthesize_tone_pcm(60, sample_rate_hz=24000, freq_hz=880.0)

            def _on_send(msg: dict[str, object], ws: FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "realtimeInput" in msg:
                    ri = msg["realtimeInput"]
                    if isinstance(ri, dict) and "activityEnd" in ri:
                        idx = transports.index(ws)
                        if idx == 0:
                            turn1_activity_ended.set()
                        else:
                            ws.push_incoming(
                                {
                                    "serverContent": {
                                        "outputTranscription": {"text": "Copy, Turn 2 clear."},
                                        "modelTurn": {
                                            "parts": [
                                                {
                                                    "inlineData": {
                                                        "mimeType": "audio/pcm;rate=24000",
                                                        "data": base64.b64encode(pcm_turn2).decode("ascii"),
                                                    }
                                                }
                                            ]
                                        },
                                        "turnComplete": True,
                                    }
                                }
                            )

            def _make_transport() -> FakeWebSocketTransport:
                ws = FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=24000, channels=1))
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)
            clip_pcm = synthesize_tone_pcm(80, sample_rate_hz=16000)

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
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    # 1. Submit Clip #1 and wait until activityEnd is sent (AI hasn't spoken yet)
                    fut1 = await agent.scheduler.submit_driver_turn(clip_pcm)
                    await asyncio.wait_for(turn1_activity_ended.wait(), timeout=1.0)

                    # 2. Driver re-presses PTT before AI responds -> cancels Turn #1 and marks reconnect
                    await agent.scheduler.on_ptt_press()
                    res1 = await asyncio.wait_for(fut1, timeout=1.0)
                    self.assertIsNotNone(res1)
                    assert res1 is not None
                    self.assertTrue(res1.cancelled)

                    # 3. Late toolCall + audio + transcript from Turn #1 arrive while PTT is held
                    transports[0].push_incoming(
                        {"toolCall": {"functionCalls": [{"id": "c1", "name": "get_race_summary", "args": {}}]}}
                    )
                    transports[0].push_incoming(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "Late Turn 1 audio"},
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_turn1).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "turnComplete": True,
                            }
                        }
                    )
                    await asyncio.sleep(0.03)

                    # Zero audio played while PTT held, stale toolCall ignored, no orphan turn
                    self.assertEqual(out_stream.all_bytes(), b"")
                    self.assertFalse(any("toolResponse" in m for m in transports[0].sent))
                    self.assertEqual(len(backend.history), 1)

                    # 4. Release PTT with Clip #2 -> reconnects clean session #2 and plays only Turn #2
                    await agent.scheduler.on_ptt_release()
                    fut2 = await agent.scheduler.submit_driver_turn(clip_pcm)
                    res2 = await asyncio.wait_for(fut2, timeout=1.0)
                    self.assertIsNotNone(res2)
                    assert res2 is not None
                    self.assertFalse(res2.cancelled)
                    self.assertEqual(res2.text_out, "Copy, Turn 2 clear.")
                    self.assertEqual(len(transports), 2)
                    self.assertTrue(transports[0].closed)
                    self.assertEqual(out_stream.all_bytes(), pcm_turn2)
