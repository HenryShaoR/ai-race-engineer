"""The engineer end to end: event feed, policy, scheduler and voice backend."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from racing.app.agent import EventAction, RaceEngineerAgent
from racing.app.agent.audio import (
    AudioIO,
    CalloutLibrary,
    MemoryAudioOutputStream,
    PushToTalk,
)
from racing.app.agent.voice import (
    FakeVoiceBackend,
    GeminiLiveBackend,
    ScriptedTurn,
    synthesize_tone_pcm,
)
from racing.app.harness import LocalHarness
from racing.cli.harness import main as app_cli
from racing.common.config import PushToTalkConfig, RealtimeConfig
from racing.sampler.buffers.replay import RecordingWriter
from tests.support.events import fresh_event
from tests.support.f1_packets import F1_25_PACKETS
from tests.support.fakes import FakeClock
from tests.support.race_db import insert_event, seed_race_db
from tests.support.voice import FakeAudioInputStream, FakeKeyboardBackend, FakeWebSocketTransport


def _write_wav(path: Path, *, sample_rate_hz: int = 24000, duration_ms: int = 40) -> None:
    n_samples = max(1, int(round((duration_ms / 1000.0) * sample_rate_hz)))
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate_hz)
    pcm = (np.sin(2.0 * np.pi * 520.0 * t) * 7000.0).astype("<i2").tobytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm)


class AgentEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_feed_policy_scheduler_backend_end_to_end(self) -> None:
        now_s = 200.0
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "v4_flow.db"
            sid = seed_race_db(db_path, now_s=now_s)
            callout_dir = tmp_path / "callouts"
            _write_wav(callout_dir / "yellow_flag.wav", sample_rate_hz=24000, duration_ms=40)

            insert_event(
                db_path,
                sid,
                event_type="yellow_flag",
                priority=2,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 20.0,
                payload={"sector": 2},
                critical=True,
            )
            insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 20.0,
                payload={"rewound_to_lap": 14},
            )
            insert_event(
                db_path,
                sid,
                event_type="penalty_issued",
                priority=2,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 20.0,
                payload={"penalty": "5s_time_penalty", "reason": "track_limits"},
            )
            insert_event(
                db_path,
                sid,
                event_type="weather_change",
                priority=3,
                lap=14,
                created_at=now_s - 40.0,
                valid_until=now_s - 5.0,
                payload={"from": "dry", "to": "light_rain"},
            )

            in_stream = FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = FakeVoiceBackend(harness, audio_io)
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    callouts=CalloutLibrary(callout_dir),
                )

                async def _wait_and_stop() -> None:
                    for _ in range(40):
                        if len(agent.completed_turns) >= 2:
                            break
                        await asyncio.sleep(0.02)
                    await agent.stop()

                stopper = asyncio.create_task(_wait_and_stop())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await stopper

                spoken_texts = [t.text_out or "" for t in agent.completed_turns]
                self.assertEqual(len(spoken_texts), 2)
                self.assertIn("Yellow flag sector 2.", spoken_texts)
                self.assertTrue(any("penalty_issued" in txt for txt in spoken_texts))
                # flashback silent context injected; yellow_flag fixed callout NOT seeded into LLM context; expired weather_change filtered
                injected_types = [ev.type for ev in backend.pending_context]
                self.assertEqual(injected_types, ["flashback"])
                self.assertGreater(len(out_stream.all_bytes()), 0)

                # Direct EventPolicy check inside handle_event() also drops stale events cleanly
                stale_dec = await agent.handle_event(
                    fresh_event("weather_change", created_at=now_s - 50.0, valid_until=now_s - 10.0)
                )
                self.assertEqual(stale_dec.action, EventAction.DROP)
                self.assertEqual(stale_dec.reason, "expired")
                self.assertEqual(agent.policy.dropped_expired, 1)

    async def test_driver_interruption_during_proactive_event_response(self) -> None:
        now_s = 300.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v4_barge_in.db"
            sid = seed_race_db(db_path, now_s=now_s)
            insert_event(
                db_path,
                sid,
                event_type="penalty_issued",
                priority=2,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 30.0,
                payload={"penalty": "track_limits_warning"},
            )

            kb = FakeKeyboardBackend()
            in_stream = FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)
            ptt = PushToTalk(
                PushToTalkConfig(
                    source="keyboard",
                    key_binding="F9",
                    min_clip_ms=40,
                    max_clip_ms=1000,
                    pre_roll_ms=20,
                    tail_pad_ms=15,
                ),
                audio_stream=in_stream,
                keyboard_backend=kb,
                poll_interval_s=0.005,
            )

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = FakeVoiceBackend(
                    harness,
                    audio_io,
                    scripted_turns=[ScriptedTurn(reply="Copy driver.", audio_duration_ms=40)],
                    event_audio_ms=120,
                    event_chunk_count=6,
                    event_chunk_delay_s=0.03,
                )
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    ptt=ptt,
                )

                async def _barge_in() -> None:
                    # Wait until proactive penalty_issued begins streaming audio
                    for _ in range(30):
                        if out_stream.written_chunks:
                            break
                        await asyncio.sleep(0.01)
                    in_stream.push_chunk(synthesize_tone_pcm(30))
                    kb.press("F9")
                    in_stream.push_chunk(synthesize_tone_pcm(70))
                    await asyncio.sleep(0.05)
                    # Queue another proactive event while PTT is held -> scheduler must drop it
                    f_extra = await agent.scheduler.submit_proactive_turn(
                        fresh_event("weather_change", created_at=now_s, valid_until=now_s + 30.0)
                    )
                    self.assertIsNone(await f_extra)
                    kb.release("F9")
                    for _ in range(40):
                        if any((t.text_out or "") == "Copy driver." for t in agent.completed_turns):
                            break
                        await asyncio.sleep(0.02)
                    await agent.stop()

                driver_task = asyncio.create_task(_barge_in())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await driver_task

                proactive_turns = [
                    t for t in agent.completed_turns if t.text_in == "[event:penalty_issued]"
                ]
                driver_turns = [t for t in agent.completed_turns if t.text_out == "Copy driver."]
                self.assertEqual(len(proactive_turns), 1)
                self.assertTrue(proactive_turns[0].cancelled)
                self.assertEqual(len(driver_turns), 1)
                self.assertFalse(driver_turns[0].cancelled)
                self.assertGreaterEqual(backend.cancel_count, 1)
                self.assertGreaterEqual(out_stream.flush_count, 1)

    async def test_idle_session_resync_continuity_via_harness(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v4_resync.db"
            sid = seed_race_db(db_path, now_s=clock.now)
            insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=clock.now - 10.0,
                valid_until=clock.now + 30.0,
                payload={"rewound_to_lap": 14},
            )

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
                        session_max_age_s=60.0,
                    ),
                    harness,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                )

                async def _advance_and_wait() -> None:
                    await asyncio.sleep(0.03)
                    clock.advance(65.0)
                    for _ in range(40):
                        if backend.resync_count >= 1:
                            break
                        await asyncio.sleep(0.01)
                    await agent.stop()

                driver = asyncio.create_task(_advance_and_wait())
                try:
                    await agent.run(duration_s=1.0, poll_interval_s=0.01)
                finally:
                    await driver

                self.assertEqual(backend.resync_count, 1)
                self.assertEqual(len(transports), 2)
                self.assertTrue(transports[0].closed)
                resync_msgs = [m for m in transports[1].sent if "clientContent" in m]
                self.assertTrue(resync_msgs)
                texts = [
                    m["clientContent"]["turns"][0]["parts"][0]["text"]
                    for m in resync_msgs
                ]
                resync_texts = [t for t in texts if "session_resync" in t]
                self.assertTrue(resync_texts, msg=texts)
                text = resync_texts[0]
                self.assertIn("race_summary", text)
                self.assertIn("recent_events", text)
                self.assertIn("subscriptions", text)
                self.assertIn("Suzuka", text)

    @unittest.skipUnless(sys.platform == "win32", "uses the Win32 audio and wheel device APIs")
    def test_replay_agent_cli_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "v4_replay.rec"
            with RecordingWriter(rec_path, game_id="f1", transport="udp", created_at=100.0) as writer:
                pkt = F1_25_PACKETS.pack_session_packet(
                    session_uid=9001,
                    track_id=11,
                    session_type=15,
                    total_laps=10,
                    track_length_m=5793,
                    marshal_zones=[(0.2, 0)],
                    weather=0,
                    air_temp_c=23,
                    track_temp_c=33,
                    rain_pct=0,
                )
                writer.write_slot("f1.session", pkt, 100.0, 1)

            rc = app_cli(["--replay", str(rec_path), "agent", "--fake", "--duration", "0.15"])
            self.assertEqual(rc, 0)
