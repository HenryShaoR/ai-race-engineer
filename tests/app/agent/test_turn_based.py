"""Phase 3 V5 tests: TurnBasedBackend, VoicePipeline, SentenceChunker, concrete Level 1 providers, and config."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import types
import unittest
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from racing.app.agent import EventAction, RaceEngineerAgent
from racing.app.agent.audio import (
    AudioFormat,
    AudioIO,
    MemoryAudioOutputStream,
)
from racing.app.agent.voice import (
    STT,
    TTS,
    FakeLLMClient,
    FakeSTT,
    FakeTTS,
    FasterWhisperSTT,
    GeminiLLMClient,
    GeminiSTT,
    GeminiTTS,
    LLMClient,
    OllamaLLMClient,
    OpenAILLMClient,
    OpenAISTT,
    OpenRouterLLMClient,
    PiperTTS,
    SentenceChunker,
    StreamChunk,
    TextDelta,
    ToolCall,
    Turn,
    TurnBasedBackend,
    VoicePipeline,
    build_voice_backend,
    synthesize_tone_pcm,
)
from racing.app.agent.voice.base import AudioFrame
from racing.app.agent.voice.turn_based.providers.http import Pcm16Aligner
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.cli.harness import describe_voice_backend
from racing.common.canonical import (
    DriverStanding,
    FuelState,
    OwnCarState,
    Provenance,
    SessionState,
    SessionType,
    StandingsState,
    TyreCorner,
    TyresState,
)
from racing.common.config import TurnBasedConfig, load_config
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock
from tests.support.paths import REPO_ROOT
from tests.support.voice import FakeAudioInputStream


def _seed_v5_race_db(db_path: Path, *, now_s: float = 100.0) -> int:
    conn = connect_db(db_path)
    apply_migrations(conn)
    caps = {
        "session.track_name": Provenance.NATIVE.value,
        "session.session_type": Provenance.NATIVE.value,
        "session.total_laps": Provenance.NATIVE.value,
        "own_car.position": Provenance.NATIVE.value,
        "own_car.current_lap": Provenance.NATIVE.value,
        "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
        "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
        "tyres.compound": Provenance.NATIVE.value,
        "tyres.fl.wear_pct": Provenance.NATIVE.value,
        "standings.entries": Provenance.NATIVE.value,
    }
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                "VALUES ('v5-sess', 'f1_25', 'Spa', 'race', ?, ?)",
                (now_s - 60.0, json.dumps(caps)),
            )
            sid = int(cur.lastrowid)
            conn.execute(
                "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                "VALUES (1, ?, 'f1_25', 'running')",
                (now_s,),
            )
            sess = SessionState(
                game_id="f1_25",
                session_uid="v5-sess",
                session_type=SessionType.RACE,
                track_name="Spa",
                total_laps=44,
            )
            own = OwnCarState(position=3, current_lap=12)
            fuel = FuelState(fuel_in_tank_kg=31.0, fuel_remaining_laps=18.5)
            tyres = TyresState(
                compound="medium",
                visual_compound="medium",
                age_laps=7,
                fl=TyreCorner(wear_pct=22.0),
                fr=TyreCorner(wear_pct=25.0),
                rl=TyreCorner(wear_pct=18.0),
                rr=TyreCorner(wear_pct=19.0),
            )
            standings = StandingsState(
                player_car_index=0,
                entries=[
                    DriverStanding(
                        car_index=1,
                        driver_name="Leclerc",
                        position=2,
                        current_lap=12,
                        gap_to_car_ahead_s=2.1,
                        gap_to_leader_s=4.5,
                    ),
                    DriverStanding(
                        car_index=0,
                        driver_name="Player",
                        position=3,
                        current_lap=12,
                        gap_to_car_ahead_s=1.4,
                        gap_to_leader_s=5.9,
                    ),
                ],
            )
            for domain, obj in (
                ("session", sess),
                ("own_car", own),
                ("fuel", fuel),
                ("tyres", tyres),
                ("standings", standings),
            ):
                conn.execute(
                    "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                    "VALUES (?, ?, ?, ?, 1)",
                    (sid, domain, json.dumps(obj.to_dict()), now_s),
                )
            conn.execute(
                "INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload) "
                "VALUES (?, 'yellow_flag', 2, 11, ?, ?, 'yf:11', ?)",
                (sid, now_s - 5.0, now_s + 25.0, json.dumps({"sector": 2})),
            )
        return sid
    finally:
        conn.close()


class SentenceChunkerTests(unittest.TestCase):
    def test_splits_sentences_while_protecting_decimals_lap_times_and_positions(self) -> None:
        chunker = SentenceChunker(min_chars=12)
        deltas = [
            "Gap ahead is 1.",
            "4s to Leclerc. ",
            "Lap time 1:21.500; ",
            "you are P1.5s behind? ",
            "Line one\nLine two",
        ]
        emitted: list[str] = []
        for d in deltas:
            emitted.extend(chunker.push(d))
        tail = chunker.flush()
        if tail:
            emitted.append(tail)

        self.assertEqual(
            emitted,
            [
                "Gap ahead is 1.4s to Leclerc.",
                "Lap time 1:21.500;",
                "you are P1.5s behind?",
                "Line one",
                "Line two",
            ],
        )
        self.assertIsNone(chunker.flush())

    def test_colon_and_semicolon_respect_min_chars(self) -> None:
        chunker = SentenceChunker(min_chars=15)
        out = chunker.push("Note: check tyre wear now. Stay out.")
        tail = chunker.flush()
        self.assertEqual(out, ["Note: check tyre wear now."])
        self.assertEqual(tail, "Stay out.")


class VoicePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_validation_rejects_missing_stt_or_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "val.db"
            _seed_v5_race_db(db_path)
            audio_io = AudioIO(
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path) as harness:
                with self.assertRaises(ValueError):
                    VoicePipeline(
                        stt=None,
                        llm=FakeLLMClient(accepts_audio=False, emits_audio=False),
                        tts=FakeTTS(),
                        audio_io=audio_io,
                        harness=harness,
                    )
                with self.assertRaises(ValueError):
                    VoicePipeline(
                        stt=FakeSTT(),
                        llm=FakeLLMClient(accepts_audio=False, emits_audio=False),
                        tts=None,
                        audio_io=audio_io,
                        harness=harness,
                    )

    async def test_level1_tool_loop_and_overlapping_sentence_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lvl1.db"
            _seed_v5_race_db(db_path)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            tts_saw_first_before_second = asyncio.Event()
            second_delta_can_send = asyncio.Event()

            class _SlowSecondDeltaLLM(LLMClient):
                accepts_audio = False
                emits_audio = False

                def __init__(self) -> None:
                    self.calls = 0
                    self.messages_seen: list[list[Mapping[str, Any]]] = []

                async def stream(
                    self,
                    messages: Sequence[Mapping[str, Any]],
                    tools: Sequence[Mapping[str, Any]],
                ) -> AsyncIterator[StreamChunk]:
                    self.calls += 1
                    self.messages_seen.append(list(messages))
                    if self.calls == 1:
                        yield ToolCall(id="tc-1", name="get_gap_to", arguments={"target": "ahead"})
                        return
                    yield TextDelta("Leclerc is 1.4s ahead. ")
                    await asyncio.wait_for(tts_saw_first_before_second.wait(), timeout=1.0)
                    second_delta_can_send.set()
                    yield TextDelta("Fuel is good for 18 laps.")

            class _ObservingTTS(TTS):
                def __init__(self) -> None:
                    self.chunks: list[str] = []

                async def synthesize(self, text_stream: AsyncIterator[str]) -> AsyncIterator[AudioFrame]:
                    async for chunk in text_stream:
                        self.chunks.append(chunk)
                        if len(self.chunks) == 1:
                            tts_saw_first_before_second.set()
                        yield AudioFrame(
                            pcm_bytes=synthesize_tone_pcm(40, sample_rate_hz=16000),
                            sample_rate_hz=16000,
                        )

            with LocalHarness.from_db(db_path, clock=lambda: 100.0) as harness:
                stt = FakeSTT(["how is the gap ahead"])
                llm = _SlowSecondDeltaLLM()
                tts = _ObservingTTS()
                pipeline = VoicePipeline(stt=stt, llm=llm, tts=tts, audio_io=audio_io, harness=harness)

                turn = await asyncio.wait_for(
                    pipeline.run_turn(
                        Turn(audio_in=synthesize_tone_pcm(80)),
                        messages=[{"role": "system", "content": "sys"}],
                        tools=harness.list_tools("canonical"),
                    ),
                    timeout=2.0,
                )

                self.assertTrue(second_delta_can_send.is_set())
                self.assertEqual(turn.text_in, "how is the gap ahead")
                self.assertEqual(turn.text_out, "Leclerc is 1.4s ahead. Fuel is good for 18 laps.")
                self.assertEqual(tts.chunks, ["Leclerc is 1.4s ahead.", "Fuel is good for 18 laps."])
                self.assertEqual(len(turn.tool_calls), 1)
                self.assertEqual(turn.tool_calls[0]["name"], "get_gap_to")
                self.assertEqual(turn.tool_calls[0]["result"]["data"]["target"]["driver_name"], "Leclerc")
                self.assertIsNotNone(turn.audio_out)
                self.assertGreater(len(out_stream.all_bytes()), 0)
                self.assertIn("stt_ms", turn.latency_ms)
                self.assertIn("first_audio_ms", turn.latency_ms)
                self.assertIn("total_ms", turn.latency_ms)

    async def test_level1_empty_transcript_skips_llm_and_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "empty_stt.db"
            _seed_v5_race_db(db_path)
            audio_io = AudioIO(
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path) as harness:
                llm = FakeLLMClient()
                tts = FakeTTS()
                pipeline = VoicePipeline(
                    stt=FakeSTT(["   "]),
                    llm=llm,
                    tts=tts,
                    audio_io=audio_io,
                    harness=harness,
                )
                turn = await pipeline.run_turn(
                    Turn(audio_in=synthesize_tone_pcm(60)),
                    messages=[{"role": "system", "content": "sys"}],
                    tools=[],
                )
                self.assertIsNone(turn.text_in)
                self.assertIsNone(turn.text_out)
                self.assertEqual(llm.requests, [])
                self.assertEqual(tts.spoken_texts, [])

    async def test_level2_audio_in_with_parallel_history_stt_and_level3_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lvl2_3.db"
            _seed_v5_race_db(db_path)
            out2 = MemoryAudioOutputStream()
            audio2 = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out2)

            with LocalHarness.from_db(db_path) as harness:
                # Level 2: accepts_audio=True, emits_audio=False, stt=None, history_stt populates transcript
                llm2 = FakeLLMClient(
                    responses=[[TextDelta("Mediums are at 25 percent wear.")]],
                    accepts_audio=True,
                    emits_audio=False,
                )
                hist_stt = FakeSTT(["how are my tyres"])
                tts2 = FakeTTS()
                p2 = VoicePipeline(
                    stt=None,
                    llm=llm2,
                    tts=tts2,
                    history_stt=hist_stt,
                    audio_io=audio2,
                    harness=harness,
                )
                clip = synthesize_tone_pcm(60)
                t2 = await p2.run_turn(
                    Turn(audio_in=clip),
                    messages=[{"role": "system", "content": "sys"}],
                    tools=[],
                )
                self.assertEqual(t2.text_in, "how are my tyres")
                self.assertEqual(t2.text_out, "Mediums are at 25 percent wear.")
                self.assertEqual(llm2.requests[0][0][-1]["audio_in"], clip)
                self.assertEqual(tts2.spoken_texts, ["Mediums are at 25 percent wear."])
                self.assertGreater(len(out2.all_bytes()), 0)

                # Level 3: accepts_audio=True, emits_audio=True, stt=None, tts=None
                out3 = MemoryAudioOutputStream()
                audio3 = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out3)
                direct_pcm = synthesize_tone_pcm(80, sample_rate_hz=16000)
                llm3 = FakeLLMClient(
                    responses=[
                        [
                            AudioFrame(pcm_bytes=direct_pcm, sample_rate_hz=16000),
                            TextDelta("Box this lap for hards."),
                        ]
                    ],
                    accepts_audio=True,
                    emits_audio=True,
                )
                p3 = VoicePipeline(
                    stt=None,
                    llm=llm3,
                    tts=None,
                    history_stt=FakeSTT(["should I box"]),
                    audio_io=audio3,
                    harness=harness,
                )
                t3 = await p3.run_turn(
                    Turn(audio_in=clip),
                    messages=[{"role": "system", "content": "sys"}],
                    tools=[],
                )
                self.assertEqual(t3.text_in, "should I box")
                self.assertEqual(t3.text_out, "Box this lap for hards.")
                self.assertEqual(t3.audio_out, direct_pcm)
                self.assertEqual(out3.all_bytes(), direct_pcm)

    async def test_cancellation_stops_stream_and_flushes_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cancel.db"
            _seed_v5_race_db(db_path)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            class _SlowLLM(LLMClient):
                accepts_audio = False
                emits_audio = False

                async def stream(
                    self,
                    messages: Sequence[Mapping[str, Any]],
                    tools: Sequence[Mapping[str, Any]],
                ) -> AsyncIterator[StreamChunk]:
                    yield TextDelta("Starting answer. ")
                    await asyncio.sleep(5.0)
                    yield TextDelta("Never reached.")

            with LocalHarness.from_db(db_path) as harness:
                pipeline = VoicePipeline(
                    stt=FakeSTT(["question"]),
                    llm=_SlowLLM(),
                    tts=FakeTTS(),
                    audio_io=audio_io,
                    harness=harness,
                )
                cancel_evt = asyncio.Event()

                async def _trigger_cancel() -> None:
                    await asyncio.sleep(0.03)
                    cancel_evt.set()

                canceller = asyncio.create_task(_trigger_cancel())
                turn = await asyncio.wait_for(
                    pipeline.run_turn(
                        Turn(audio_in=synthesize_tone_pcm(40)),
                        messages=[{"role": "system", "content": "sys"}],
                        tools=[],
                        cancel_event=cancel_evt,
                    ),
                    timeout=1.0,
                )
                await canceller
                self.assertTrue(turn.cancelled)
                self.assertGreaterEqual(out_stream.flush_count, 1)


class TurnBasedBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_context_expiry_cap_compaction_and_transcript_only_history(self) -> None:
        clock = FakeClock(100.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tb_compaction.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            audio_io = AudioIO(
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                llm = FakeLLMClient(
                    responses=[
                        [TextDelta("Copy, noted yellow flag.")],
                        [TextDelta("Turn 2 reply.")],
                        [TextDelta("Turn 3 reply.")],
                        [TextDelta("Turn 4 reply.")],
                    ],
                    accepts_audio=True,
                    emits_audio=False,
                )
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=FakeTTS(),
                    history_stt=FakeSTT(["q1", "q2", "q3", "q4"]),
                    audio_io=audio_io,
                    harness=harness,
                )
                tb_cfg = TurnBasedConfig(
                    stt=None,
                    max_history_turns=2,
                    keep_recent_turns=1,
                    pending_context_max_items=2,
                    pending_context_ttl_s=30.0,
                )
                backend = TurnBasedBackend(
                    pipeline,
                    harness,
                    audio_io,
                    config=tb_cfg,
                    clock=clock,
                )
                await backend.start(harness.list_tools("canonical"), "Fixed system prompt.")

                # Inject expired event + 3 live events (cap=2 drops oldest live event)
                await backend.event_turn(
                    EventRecord(
                        id=1,
                        session_id=1,
                        type="yellow_flag",
                        priority=2,
                        lap=10,
                        created_at=clock.now - 40.0,
                        valid_until=clock.now - 1.0,
                        payload={"sector": 1},
                    ),
                    respond=False,
                )
                for idx in (1, 2, 3):
                    await backend.event_turn(
                        EventRecord(
                            id=idx + 1,
                            session_id=1,
                            type="weather_change",
                            priority=3,
                            lap=11,
                            created_at=clock.now,
                            valid_until=clock.now + 60.0,
                            payload={"seq": idx},
                        ),
                        respond=False,
                    )
                self.assertEqual(backend.pending_context_count, 2)

                clip = synthesize_tone_pcm(40)
                await backend.driver_turn(clip)
                self.assertEqual(backend.pending_context_count, 0)
                first_user_msg = llm.requests[0][0][-1]
                self.assertIn('"seq":2', first_user_msg["content"])
                self.assertIn('"seq":3', first_user_msg["content"])
                self.assertNotIn('"seq":1', first_user_msg["content"])
                self.assertEqual(first_user_msg["audio_in"], clip)

                # Turn 2 -> still <= 2 turns (4 msgs), no compaction yet
                await backend.driver_turn(clip)
                self.assertEqual(backend.compaction_count, 0)

                # Turn 3 -> > 2 turns (6 msgs), triggers deterministic compaction keeping 1 turn
                await backend.driver_turn(clip)
                self.assertEqual(backend.compaction_count, 1)
                self.assertEqual(len(backend.conversation_messages), 2)
                self.assertIsNotNone(backend.compaction_summary)
                assert backend.compaction_summary is not None
                self.assertIn("Spa", backend.compaction_summary)
                self.assertIn("q1", backend.compaction_summary)

                # Turn 4 request has fixed system prompt at index 0, compacted summary at index 1, no raw audio in history
                await backend.driver_turn(clip)
                req4_msgs = llm.requests[3][0]
                self.assertEqual(req4_msgs[0]["role"], "system")
                self.assertEqual(req4_msgs[0]["content"], "Fixed system prompt.")
                self.assertEqual(req4_msgs[1]["role"], "system")
                self.assertIn("Live race snapshot:", req4_msgs[1]["content"])
                for hist_msg in req4_msgs[:-1]:
                    self.assertNotIn("audio_in", hist_msg)

    async def test_agent_integration_proactive_callout_and_barge_in(self) -> None:
        clock = FakeClock(200.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tb_agent.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=clock, initial_cursor=0) as harness:
                llm = FakeLLMClient(
                    responses=[
                        [ToolCall(id="c1", name="get_fuel_status", arguments={})],
                        [TextDelta("18.5 laps of fuel remaining.")],
                        [TextDelta("Penalty noted, 5 seconds.")],
                        [TextDelta("")],  # optional lap_completed staying silent
                    ]
                )
                pipeline = VoicePipeline(
                    stt=FakeSTT(["how is my fuel"]),
                    llm=llm,
                    tts=FakeTTS(),
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)

                async with agent:
                    # 1. Driver turn with tool call persists cleanly
                    t_drv = await agent.on_driver_clip(synthesize_tone_pcm(60))
                    self.assertEqual(t_drv.text_in, "how is my fuel")
                    self.assertEqual(t_drv.text_out, "18.5 laps of fuel remaining.")
                    self.assertEqual(t_drv.tool_calls[0]["name"], "get_fuel_status")

                    # 2. Proactive event turn (penalty_issued -> INJECT_AND_RESPOND)
                    dec_pen = await agent.handle_event(
                        EventRecord(
                            id=10,
                            session_id=1,
                            type="penalty_issued",
                            priority=1,
                            lap=12,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={"seconds": 5, "is_player": True},
                        )
                    )
                    self.assertEqual(dec_pen.action, EventAction.INJECT_AND_RESPOND)
                    await asyncio.sleep(0.05)

                    # 3. Optional lap_completed silence suppression
                    silent_turn = await backend.event_turn(
                        EventRecord(
                            id=11,
                            session_id=1,
                            type="lap_completed",
                            priority=3,
                            lap=12,
                            created_at=clock.now,
                            valid_until=clock.now + 20.0,
                            payload={"lap_number": 12, "is_personal_best": True},
                        ),
                        respond=True,
                    )
                    self.assertIsNotNone(silent_turn)
                    assert silent_turn is not None
                    self.assertIsNone(silent_turn.text_out)

                rows = harness.recent_conversation()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0].turn_kind, "driver")
                self.assertEqual(rows[0].provider, "gemini")
                self.assertEqual(rows[0].model, "gemini-3.8-flash")
                self.assertEqual(rows[1].turn_kind, "proactive_event")
                self.assertEqual(rows[1].text_out, "Penalty noted, 5 seconds.")


class _FakeStreamContent:
    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._chunks = list(chunks)

    async def iter_any(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c


class _FakeHttpResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data: Any = None,
        text_data: str = "",
        chunks: Sequence[bytes] = (),
    ) -> None:
        self.status = status
        self._json_data = json_data
        self._text_data = text_data
        self.content = _FakeStreamContent(chunks)

    async def json(self) -> Any:
        return self._json_data

    async def text(self) -> str:
        return self._text_data

    async def __aenter__(self) -> _FakeHttpResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeHttpSession:
    def __init__(self, responses: Sequence[_FakeHttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def post(self, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.calls.append({"url": url, **kwargs})
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True


class ConcreteHttpProvidersTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_stt_llm_and_tts(self) -> None:
        pcm_in = synthesize_tone_pcm(40, sample_rate_hz=16000)
        stt_sess = _FakeHttpSession([_FakeHttpResponse(json_data={"text": "box box"})])
        stt = OpenAISTT(api_key="sk-test", session_factory=lambda: stt_sess)
        tx = await stt.transcribe(pcm_in, sample_rate_hz=16000)
        self.assertEqual(tx, "box box")
        self.assertEqual(stt_sess.calls[0]["url"], "https://api.openai.com/v1/audio/transcriptions")
        await stt.aclose()
        self.assertTrue(stt_sess.closed)

        sse_bytes = [
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"get_fuel_status","arguments":"{"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"}"}}]},"finish_reason":"tool_calls"}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        sse_text = [
            b'data: {"choices":[{"delta":{"content":"Fuel good."}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        llm_sess = _FakeHttpSession(
            [
                _FakeHttpResponse(chunks=sse_bytes),
                _FakeHttpResponse(chunks=sse_text),
            ]
        )
        llm = OpenAILLMClient(api_key="sk-test", model="gpt-4o-mini", session_factory=lambda: llm_sess)
        chunks1 = [
            c
            async for c in llm.stream(
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "fuel?"}],
                [],
            )
        ]
        self.assertEqual(chunks1, [ToolCall(id="call_1", name="get_fuel_status", arguments={})])

        chunks2 = [
            c
            async for c in llm.stream(
                [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "fuel?"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "name": "get_fuel_status", "arguments": {}}]},
                    {"role": "tool", "tool_call_id": "call_1", "name": "get_fuel_status", "content": '{"available":true}'},
                ],
                [],
            )
        ]
        self.assertEqual(chunks2, [TextDelta("Fuel good.")])
        await llm.aclose()

        # Odd-length PCM chunks must be re-aligned cleanly across chunk boundaries
        raw_pcm = synthesize_tone_pcm(40, sample_rate_hz=24000)
        aligner = Pcm16Aligner()
        parts = [aligner.feed(raw_pcm[:15]), aligner.feed(raw_pcm[15:])]
        self.assertTrue(all(len(p) % 2 == 0 for p in parts))
        self.assertEqual(b"".join(parts), raw_pcm)

    async def test_openai_llm_reasoning_effort_none_for_newer_models_with_tools(self) -> None:
        tools = [{"type": "function", "function": {"name": "get_fuel_status", "parameters": {"type": "object"}}}]
        msgs = [{"role": "user", "content": "fuel?"}]
        ok_sse = [b'data: {"choices":[{"delta":{"content":"All good."}}]}\n\n', b"data: [DONE]\n\n"]

        # gpt-5.6+ sends reasoning_effort="none" upfront when tools are provided
        sess_56 = _FakeHttpSession([_FakeHttpResponse(chunks=ok_sse)])
        llm_56 = OpenAILLMClient(api_key="sk-test", model="gpt-5.6-luna", session_factory=lambda: sess_56)
        chunks_56 = [c async for c in llm_56.stream(msgs, tools)]
        self.assertEqual(chunks_56, [TextDelta("All good.")])
        self.assertEqual(sess_56.calls[0]["json"].get("reasoning_effort"), "none")
        await llm_56.aclose()

        # gpt-5.2 omits reasoning_effort by default, but retries with "none" if API demands it
        err_body = (
            '{"error":{"message":"Function tools with reasoning_effort are not supported '
            'in /v1/chat/completions. To use function tools, use /v1/responses or set '
            'reasoning_effort to \'none\'.","param":"reasoning_effort"}}'
        )
        sess_retry = _FakeHttpSession([
            _FakeHttpResponse(status=400, text_data=err_body),
            _FakeHttpResponse(chunks=ok_sse),
        ])
        llm_52 = OpenAILLMClient(api_key="sk-test", model="gpt-5.2", session_factory=lambda: sess_retry)
        chunks_52 = [c async for c in llm_52.stream(msgs, tools)]
        self.assertEqual(chunks_52, [TextDelta("All good.")])
        self.assertNotIn("reasoning_effort", sess_retry.calls[0]["json"])
        self.assertEqual(sess_retry.calls[1]["json"].get("reasoning_effort"), "none")
        await llm_52.aclose()

    async def test_gemini_stt_llm_and_tts(self) -> None:
        pcm_in = synthesize_tone_pcm(40, sample_rate_hz=16000)
        stt_sess = _FakeHttpSession(
            [_FakeHttpResponse(json_data={"candidates": [{"content": {"parts": [{"text": "tyre temps?"}]}}]})]
        )
        stt = GeminiSTT(api_key="gm-key", session_factory=lambda: stt_sess)
        tx = await stt.transcribe(pcm_in, sample_rate_hz=16000)
        self.assertEqual(tx, "tyre temps?")
        self.assertEqual(stt_sess.calls[0]["headers"]["x-goog-api-key"], "gm-key")
        await stt.aclose()

        sse_gemini_round1 = [
            b'data: {"candidates":[{"content":{"parts":[{"thought":true,"text":"thinking"},{"functionCall":{"name":"get_tyre_status","args":{}},"thoughtSignature":"sig-abc-123"}]}}]}\n\n',
        ]
        sse_gemini_round2 = [
            b'data: {"candidates":[{"content":{"parts":[{"text":"Tyres are optimal."}]}}]}\n\n',
        ]
        llm_sess = _FakeHttpSession(
            [
                _FakeHttpResponse(chunks=sse_gemini_round1),
                _FakeHttpResponse(chunks=sse_gemini_round2),
            ]
        )
        llm = GeminiLLMClient(api_key="gm-key", model="gemini-3.8-flash", session_factory=lambda: llm_sess)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_sig.db"
            _seed_v5_race_db(db_path)
            with LocalHarness.from_db(db_path) as harness:
                audio_io = AudioIO(
                    input_stream=FakeAudioInputStream(),
                    output_stream=MemoryAudioOutputStream(),
                )
                pipeline = VoicePipeline(
                    stt=FakeSTT(["tyre temps?"]),
                    llm=llm,
                    tts=FakeTTS(),
                    audio_io=audio_io,
                    harness=harness,
                )
                turn = await pipeline.run_turn(
                    Turn(audio_in=synthesize_tone_pcm(40)),
                    messages=[{"role": "system", "content": "sys"}],
                    tools=harness.list_tools("gemini"),
                )

        self.assertEqual(turn.text_out, "Tyres are optimal.")
        self.assertEqual(turn.tool_calls[0]["name"], "get_tyre_status")
        self.assertEqual(len(llm_sess.calls), 2)
        sent_payload_1 = llm_sess.calls[0]["json"]
        self.assertIn("systemInstruction", sent_payload_1)
        self.assertNotIn('"default"', json.dumps(sent_payload_1["tools"]))

        sent_payload_2 = llm_sess.calls[1]["json"]
        model_parts = [
            c["parts"] for c in sent_payload_2["contents"] if c.get("role") == "model"
        ]
        self.assertEqual(len(model_parts), 1)
        self.assertEqual(model_parts[0][0]["thoughtSignature"], "sig-abc-123")
        self.assertEqual(model_parts[0][0]["functionCall"]["name"], "get_tyre_status")
        await llm.aclose()

        raw_pcm = synthesize_tone_pcm(40, sample_rate_hz=24000)
        tts_sess = _FakeHttpSession(
            [
                _FakeHttpResponse(
                    json_data={
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/L16;codec=pcm;rate=24000",
                                                "data": base64.b64encode(raw_pcm).decode("ascii"),
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                )
            ]
        )
        tts = GeminiTTS(api_key="gm-key", voice="Sadaltager", session_factory=lambda: tts_sess)

        async def _text_gen() -> AsyncIterator[str]:
            yield "Tyres are optimal."

        frames = [f async for f in tts.synthesize(_text_gen())]
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].sample_rate_hz, 24000)
        self.assertEqual(frames[0].pcm_bytes, raw_pcm)
        await tts.aclose()

    async def test_optional_local_adapters_raise_clear_errors_when_missing(self) -> None:
        with mock.patch.dict("sys.modules", {"faster_whisper": None}):
            stt = FasterWhisperSTT()
            with self.assertRaises(RuntimeError) as ctx:
                await stt.transcribe(synthesize_tone_pcm(40))
            self.assertIn("faster-whisper", str(ctx.exception))

        with mock.patch.dict("sys.modules", {"piper": None, "piper.voice": None}):
            with mock.patch("shutil.which", return_value=None):
                tts = PiperTTS(model="voice.onnx")

                async def _text_gen() -> AsyncIterator[str]:
                    yield "Box this lap."

                with self.assertRaises(RuntimeError) as ctx2:
                    async for _ in tts.synthesize(_text_gen()):
                        pass
                self.assertIn("piper", str(ctx2.exception).lower())

    async def test_local_whisper_falls_back_to_cpu_on_missing_cuda_dll(self) -> None:
        constructed: list[tuple[str, str, str]] = []

        class _Seg:
            def __init__(self, text: str) -> None:
                self.text = text

        class _FakeWhisperModel:
            def __init__(self, model_name: str, *, device: str, compute_type: str) -> None:
                constructed.append((model_name, device, compute_type))
                self._device = device

            def transcribe(self, samples: Any, **kwargs: Any) -> tuple[Any, dict[str, Any]]:
                if self._device != "cpu":
                    if kwargs.get("language"):
                        def _lazy_fail() -> Any:
                            if False:
                                yield _Seg("")
                            raise RuntimeError("Library cudnn_ops64_9.dll is not found")

                        return _lazy_fail(), {}
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                return [_Seg("box this lap")], {}

        fake_mod = types.SimpleNamespace(WhisperModel=_FakeWhisperModel)
        pcm = synthesize_tone_pcm(40)
        def one_gpu() -> int:
            return 1

        with mock.patch.dict("sys.modules", {"faster_whisper": fake_mod}):
            stt = FasterWhisperSTT(model="medium", cuda_device_count=one_gpu)
            self.assertEqual(await stt.transcribe(pcm), "box this lap")
            self.assertEqual(
                constructed,
                [("medium", "cuda", "float16"), ("medium", "cpu", "int8")],
            )
            self.assertEqual(await stt.transcribe(pcm), "box this lap")
            self.assertEqual(len(constructed), 2)

            constructed.clear()
            stt_lang = FasterWhisperSTT(model="large-v3", language="en", cuda_device_count=one_gpu)
            self.assertEqual(await stt_lang.transcribe(pcm), "box this lap")
            self.assertEqual(
                constructed,
                [("large-v3", "cuda", "float16"), ("large-v3", "cpu", "int8")],
            )

            stt_cuda = FasterWhisperSTT(model="base", device="cuda", cuda_device_count=one_gpu)
            with self.assertRaises(RuntimeError) as ctx:
                await stt_cuda.transcribe(pcm)
            self.assertIn("cublas64_12.dll", str(ctx.exception))

    async def test_local_whisper_auto_device_by_model_size(self) -> None:
        constructed: list[tuple[str, str, str]] = []

        class _FakeWhisperModel:
            def __init__(self, model_name: str, *, device: str, compute_type: str) -> None:
                constructed.append((model_name, device, compute_type))

            def transcribe(self, samples: Any, **kwargs: Any) -> tuple[Any, dict[str, Any]]:
                return [], {}

        fake_mod = types.SimpleNamespace(WhisperModel=_FakeWhisperModel)
        cases = [
            # (model, GPUs, expected device, compute type)
            ("base", 1, "cpu", "int8"),  # small models keep the GPU free for the game
            ("small.en", 1, "cpu", "int8"),
            ("distil-small.en", 1, "cpu", "int8"),
            ("medium", 1, "cuda", "float16"),
            ("large-v3-turbo", 1, "cuda", "float16"),
            ("distil-large-v3", 1, "cuda", "float16"),
            ("medium", 0, "cpu", "int8"),  # no GPU: CPU without trying CUDA
        ]
        with mock.patch.dict("sys.modules", {"faster_whisper": fake_mod}):
            for model, gpus, device, compute in cases:
                constructed.clear()
                stt = FasterWhisperSTT(model=model, cuda_device_count=lambda gpus=gpus: gpus)
                await stt.transcribe(synthesize_tone_pcm(40))
                self.assertEqual(constructed, [(model, device, compute)], model)

            constructed.clear()
            await FasterWhisperSTT(model="base", device="cuda").transcribe(synthesize_tone_pcm(40))
            self.assertEqual(constructed, [("base", "cuda", "default")])  # explicit device is kept

    async def test_piper_tts_resolves_stem_onnx_and_json_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stem = tmp_dir / "en_GB-northern_english_male-medium"
            onnx_file = Path(f"{stem}.onnx")
            json_file = Path(f"{stem}.onnx.json")
            onnx_file.write_bytes(b"fake-onnx")
            json_file.write_text("{}", encoding="utf-8")

            alt_onnx = tmp_dir / "alt.onnx"
            alt_json = tmp_dir / "alt.json"
            alt_onnx.write_bytes(b"fake-alt-onnx")
            alt_json.write_text("{}", encoding="utf-8")

            self.assertEqual(
                PiperTTS(model=str(stem)).resolve_model_paths(),
                (str(onnx_file), str(json_file)),
            )
            self.assertEqual(
                PiperTTS(model=str(onnx_file)).resolve_model_paths(),
                (str(onnx_file), str(json_file)),
            )
            self.assertEqual(
                PiperTTS(model=str(json_file)).resolve_model_paths(),
                (str(onnx_file), str(json_file)),
            )
            self.assertEqual(
                PiperTTS(model=str(alt_onnx)).resolve_model_paths(),
                (str(alt_onnx), str(alt_json)),
            )

            load_calls: list[tuple[str, str | None]] = []

            class _FakeChunk:
                audio_int16_bytes = b"\x01\x00\x02\x00"

            class _FakeVoice:
                config = types.SimpleNamespace(sample_rate=22050)

                def synthesize(self, text: str) -> list[_FakeChunk]:
                    return [_FakeChunk()]

            class _FakePiperVoice:
                @staticmethod
                def load(model_path: str, config_path: str | None = None) -> _FakeVoice:
                    load_calls.append((model_path, config_path))
                    return _FakeVoice()

            fake_piper_voice_mod = types.SimpleNamespace(PiperVoice=_FakePiperVoice)
            fake_piper_mod = types.SimpleNamespace(voice=fake_piper_voice_mod)
            with mock.patch.dict(
                "sys.modules",
                {"piper": fake_piper_mod, "piper.voice": fake_piper_voice_mod},
            ):
                tts = PiperTTS(model=str(stem))

                async def _text_gen() -> AsyncIterator[str]:
                    yield "Box this lap."

                frames = [f async for f in tts.synthesize(_text_gen())]
                self.assertEqual(len(frames), 1)
                self.assertEqual(frames[0].pcm_bytes, b"\x01\x00\x02\x00")
                self.assertEqual(frames[0].sample_rate_hz, 22050)
                self.assertEqual(load_calls, [(str(onnx_file), str(json_file))])


class TurnBasedConfigAndFactoryTests(unittest.TestCase):
    def test_config_validation_and_build_voice_backend_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "tb.yaml"
            cfg_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  providers:\n"
                "    gemini:\n"
                "      api_key: gm-key\n"
                "    openai:\n"
                "      api_key: sk-key\n"
                "  turn_based:\n"
                "    stt: { provider: openai, model: gpt-4o-mini-transcribe }\n"
                "    history_stt: null\n"
                "    llm: { provider: gemini, model: gemini-2.5-flash, accepts_audio: false, emits_audio: false }\n"
                "    tts: { provider: gemini, model: gemini-2.5-flash-preview-tts, voice: Sadaltager }\n"
                "    max_history_turns: 8\n"
                "    keep_recent_turns: 4\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.voice.strategy, "turn_based")
            self.assertEqual(cfg.voice.providers.gemini.api_key, "gm-key")
            self.assertEqual(cfg.voice.providers.openai.api_key, "sk-key")
            self.assertEqual(cfg.voice.turn_based.max_history_turns, 8)
            self.assertEqual(cfg.voice.turn_based.keep_recent_turns, 4)

            audio_io = AudioIO(
                cfg.voice.audio,
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(tmp_path / "empty.db") as harness:
                backend = build_voice_backend(cfg, harness=harness, audio_io=audio_io)
                self.assertIsInstance(backend, TurnBasedBackend)
                assert isinstance(backend, TurnBasedBackend)
                self.assertIsInstance(backend.pipeline.stt, OpenAISTT)
                self.assertIsInstance(backend.pipeline.llm, GeminiLLMClient)
                self.assertIsInstance(backend.pipeline.tts, GeminiTTS)
                self.assertEqual(backend.provider_schema, "gemini")

            bad_configs = [
                "voice:\n  turn_based:\n    stt: null\n    llm: { accepts_audio: false, emits_audio: false }\n",
                "voice:\n  turn_based:\n    tts: null\n    llm: { accepts_audio: false, emits_audio: false }\n",
                "voice:\n  turn_based:\n    stt: { provider: unknown_stt }\n",
                "voice:\n  turn_based:\n    llm: { provider: unknown_llm }\n",
                "voice:\n  turn_based:\n    tts: { provider: unknown_tts }\n",
                "voice:\n  turn_based:\n    max_history_turns: 4\n    keep_recent_turns: 5\n",
                "voice:\n  push_to_talk:\n    source: none\n  strategy: turn_based\n",
            ]
            for bad_yaml in bad_configs:
                bad_path = tmp_path / "bad.yaml"
                bad_path.write_text(bad_yaml, encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad_yaml):
                    load_config(bad_path)

    def test_repo_config_yaml_loads_cleanly(self) -> None:
        example_path = REPO_ROOT / "config.example.yaml"
        cfg = load_config(example_path)
        self.assertEqual(cfg.voice.strategy, "realtime")
        self.assertIsNone(cfg.voice.providers.gemini.api_key)
        self.assertEqual(cfg.voice.realtime.voice, "Orus")
        self.assertEqual(cfg.voice.turn_based.llm.provider, "gemini")


class Level2AudioInTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_level2_audio_in_tools_and_transcript_only_history(self) -> None:
        clock = FakeClock(300.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_l2.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            llm_sess = _FakeHttpSession(
                [
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"get_fuel_status","args":{}},"thoughtSignature":"sig-l2-1"}]}}]}\n\n',
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"candidates":[{"content":{"parts":[{"text":"18.5 laps of fuel left."}]}}]}\n\n',
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"candidates":[{"content":{"parts":[{"text":"Copy, mediums look fine."}]}}]}\n\n',
                        ]
                    ),
                ]
            )
            llm = GeminiLLMClient(
                api_key="gm-key",
                model="gemini-3.8-flash-lite",
                accepts_audio=True,
                session_factory=lambda: llm_sess,
            )
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=FakeTTS(),
                    history_stt=FakeSTT(["how much fuel", "how are tyres"]),
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                await backend.start(harness.list_tools("gemini"), "Radio prompt.")

                await backend.event_turn(
                    EventRecord(
                        id=1,
                        session_id=1,
                        type="yellow_flag",
                        priority=2,
                        lap=12,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        payload={"sector": 2},
                    ),
                    respond=False,
                )

                clip1 = synthesize_tone_pcm(40, sample_rate_hz=16000)
                t1 = await backend.driver_turn(clip1)
                self.assertEqual(t1.text_in, "how much fuel")
                self.assertEqual(t1.text_out, "18.5 laps of fuel left.")
                self.assertIn("history_stt_ms", t1.latency_ms)

                # Turn 1 request 1: text prefix + inlineData audio/wav
                req1_parts = llm_sess.calls[0]["json"]["contents"][0]["parts"]
                self.assertEqual(len(req1_parts), 2)
                self.assertIn("yellow_flag", req1_parts[0]["text"])
                self.assertEqual(req1_parts[1]["inlineData"]["mimeType"], "audio/wav")
                self.assertGreater(len(base64.b64decode(req1_parts[1]["inlineData"]["data"])), 44)

                # Turn 1 request 2: echoes thoughtSignature from round 1
                req2_contents = llm_sess.calls[1]["json"]["contents"]
                self.assertEqual(req2_contents[1]["parts"][0]["thoughtSignature"], "sig-l2-1")

                # Turn 2: history contains transcript-only text (no inlineData from Turn 1)
                clip2 = synthesize_tone_pcm(40, sample_rate_hz=16000)
                t2 = await backend.driver_turn(clip2)
                self.assertEqual(t2.text_out, "Copy, mediums look fine.")
                req3_contents = llm_sess.calls[2]["json"]["contents"]
                self.assertEqual(req3_contents[0]["role"], "user")
                self.assertNotIn("inlineData", json.dumps(req3_contents[:-1]))
                self.assertEqual(req3_contents[-1]["parts"][0]["inlineData"]["mimeType"], "audio/wav")
                await backend.stop()

    async def test_openai_level2_audio_in_modalities_and_tool_loop(self) -> None:
        clock = FakeClock(350.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openai_l2.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            llm_sess = _FakeHttpSession(
                [
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c_oai_1","function":{"name":"get_fuel_status","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n',
                            b"data: [DONE]\n\n",
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"choices":[{"delta":{"content":"18.5 laps remaining."}}]}\n\n',
                            b"data: [DONE]\n\n",
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"choices":[{"delta":{"content":"Tyres are good."}}]}\n\n',
                            b"data: [DONE]\n\n",
                        ]
                    ),
                ]
            )
            llm = OpenAILLMClient(
                api_key="sk-key",
                model="gpt-audio-1.5",
                accepts_audio=True,
                session_factory=lambda: llm_sess,
            )
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=FakeTTS(),
                    history_stt=FakeSTT(["fuel check", "tyre check"]),
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                await backend.start(harness.list_tools("openai"), "Radio prompt.")

                t1 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertEqual(t1.text_out, "18.5 laps remaining.")
                payload1 = llm_sess.calls[0]["json"]
                self.assertEqual(payload1["modalities"], ["text"])
                user_content1 = payload1["messages"][1]["content"]
                self.assertEqual(len(user_content1), 1)
                self.assertEqual(user_content1[0]["type"], "input_audio")
                self.assertEqual(user_content1[0]["input_audio"]["format"], "wav")

                t2 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertEqual(t2.text_out, "Tyres are good.")
                payload3 = llm_sess.calls[2]["json"]
                self.assertIsInstance(payload3["messages"][1]["content"], str)
                self.assertEqual(payload3["messages"][1]["content"], "fuel check")
                self.assertEqual(payload3["messages"][3]["content"][0]["type"], "input_audio")
                await backend.stop()

    async def test_level2_factory_wiring_logging_and_emits_audio_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "l2.yaml"
            cfg_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  providers:\n"
                "    gemini: { api_key: gm-key }\n"
                "    openai: { api_key: sk-key }\n"
                "  turn_based:\n"
                "    stt: { provider: faster_whisper, model: base }\n"
                "    history_stt: { provider: gemini, model: gemini-3.5-transcribe }\n"
                "    llm: { provider: gemini, model: gemini-3.8-flash-lite, accepts_audio: true, emits_audio: false }\n"
                "    tts: { provider: gemini, model: gemini-3.8-flash-lite-tts, voice: Sadaltager }\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            mode, desc = describe_voice_backend(cfg, fake=False)
            self.assertEqual(mode, "turn_based")
            self.assertIn("level=2", desc)
            self.assertIn("stt=skipped(audio-in)", desc)
            self.assertIn("history_stt=gemini", desc)

            audio_io = AudioIO(
                cfg.voice.audio,
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(tmp_path / "empty.db") as harness:
                backend = build_voice_backend(cfg, harness=harness, audio_io=audio_io)
                assert isinstance(backend, TurnBasedBackend)
                self.assertIsNone(backend.pipeline.stt)
                self.assertIsInstance(backend.pipeline.history_stt, GeminiSTT)
                self.assertIsInstance(backend.pipeline.llm, GeminiLLMClient)
                self.assertTrue(backend.pipeline.llm.accepts_audio)
                self.assertIsInstance(backend.pipeline.tts, GeminiTTS)

                # Non-audio OpenAI model emits a warning
                cfg.voice.turn_based.llm.provider = "openai"
                cfg.voice.turn_based.llm.model = "gpt-6-luna"
                with self.assertLogs("racing.app.agent.voice.turn_based.factory", level="WARNING") as wlogs:
                    backend_oai = build_voice_backend(cfg, harness=harness, audio_io=audio_io)
                self.assertTrue(any("gpt-audio-1.5" in m for m in wlogs.output))
                assert isinstance(backend_oai, TurnBasedBackend)
                self.assertTrue(backend_oai.pipeline.llm.accepts_audio)

                # Gemini with emits_audio=true fails fast cleanly
                cfg.voice.turn_based.llm.provider = "gemini"
                cfg.voice.turn_based.llm.model = "gemini-3.8-flash-lite"
                cfg.voice.turn_based.llm.emits_audio = True
                with self.assertRaises(ValueError):
                    build_voice_backend(cfg, harness=harness, audio_io=audio_io)

    async def test_level2_history_placeholder_timeout_and_silence_suppression(self) -> None:
        clock = FakeClock(400.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "l2_robust.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            class _SlowHangSTT(STT):
                async def transcribe(self, audio: bytes, *, sample_rate_hz: int = 16000) -> str:
                    await asyncio.sleep(5.0)
                    return "never"

            with LocalHarness.from_db(db_path, clock=clock) as harness:
                llm = FakeLLMClient(
                    responses=[
                        [TextDelta("Copy that, box this lap.")],
                        [TextDelta("SILENT")],
                        [TextDelta("Two laps of fuel margin.")],
                    ],
                    accepts_audio=True,
                    emits_audio=False,
                )
                tts = FakeTTS()
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=tts,
                    history_stt=_SlowHangSTT(),
                    history_stt_timeout_s=0.05,
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                await backend.start([], "sys")

                # 1. Timeout on history_stt records placeholder "[driver audio message]"
                t1 = await asyncio.wait_for(
                    backend.driver_turn(synthesize_tone_pcm(40)),
                    timeout=1.0,
                )
                self.assertIsNone(t1.text_in)
                self.assertEqual(t1.text_out, "Copy that, box this lap.")
                self.assertEqual(
                    backend.conversation_messages,
                    [
                        {"role": "user", "content": "[driver audio message]"},
                        {"role": "assistant", "content": "Copy that, box this lap."},
                    ],
                )
                self.assertEqual(len(tts.spoken_texts), 1)

                # 2. Silence-only output ("SILENT") is suppressed from TTS and not stored in history
                t2 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertIsNone(t2.text_out)
                self.assertEqual(len(tts.spoken_texts), 1)
                self.assertEqual(len(backend.conversation_messages), 2)

                # 3. Subsequent turn preserves clean user->assistant alternation
                t3 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertEqual(t3.text_out, "Two laps of fuel margin.")
                req3_roles = [m["role"] for m in llm.requests[2][0]]
                self.assertEqual(req3_roles, ["system", "user", "assistant", "user"])


class Level3AudioOutTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_level3_audio_in_audio_out_tool_loop_and_transcript_history(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openai_l3.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=24000, channels=1))
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            pcm_r1_24k = synthesize_tone_pcm(60, sample_rate_hz=24000, freq_hz=440.0)
            # Split across odd byte boundary to verify PCM16 carryover alignment
            b64_part1 = base64.b64encode(pcm_r1_24k[:15]).decode("ascii")
            b64_part2 = base64.b64encode(pcm_r1_24k[15:]).decode("ascii")
            pcm_r2_24k = synthesize_tone_pcm(40, sample_rate_hz=24000, freq_hz=660.0)
            b64_t2 = base64.b64encode(pcm_r2_24k).decode("ascii")

            llm_sess = _FakeHttpSession(
                [
                    _FakeHttpResponse(
                        chunks=[
                            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c_l3_1","function":{"name":"get_fuel_status","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n',
                            b"data: [DONE]\n\n",
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            f'data: {{"choices":[{{"delta":{{"audio":{{"id":"aud_1","data":"{b64_part1}","transcript":"18.5 laps "}}}}}}]}}\n\n'.encode(),
                            f'data: {{"choices":[{{"delta":{{"audio":{{"data":"{b64_part2}","transcript":"of fuel left."}}}}}}]}}\n\n'.encode(),
                            b"data: [DONE]\n\n",
                        ]
                    ),
                    _FakeHttpResponse(
                        chunks=[
                            f'data: {{"choices":[{{"delta":{{"audio":{{"id":"aud_2","data":"{b64_t2}","transcript":"Tyres look good."}}}}}}]}}\n\n'.encode(),
                            b"data: [DONE]\n\n",
                        ]
                    ),
                ]
            )
            llm = OpenAILLMClient(
                api_key="sk-key",
                model="gpt-audio-1.5",
                accepts_audio=True,
                emits_audio=True,
                voice="cedar",
                session_factory=lambda: llm_sess,
            )
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=None,
                    history_stt=FakeSTT(["fuel check", "tyre check"]),
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                await backend.start(harness.list_tools("openai"), "Radio prompt.")

                t1 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertEqual(t1.text_in, "fuel check")
                self.assertEqual(t1.text_out, "18.5 laps of fuel left.")
                self.assertEqual(t1.audio_out, pcm_r1_24k)
                self.assertEqual(out_stream.all_bytes(), pcm_r1_24k)
                self.assertIn("first_audio_ms", t1.latency_ms)

                payload1 = llm_sess.calls[0]["json"]
                self.assertEqual(payload1["modalities"], ["text", "audio"])
                self.assertEqual(payload1["audio"], {"voice": "cedar", "format": "pcm16"})
                self.assertEqual(payload1["messages"][1]["content"][0]["type"], "input_audio")

                # Turn 2 uses transcript-only assistant history (no audio bytes/ids)
                t2 = await backend.driver_turn(synthesize_tone_pcm(40))
                self.assertEqual(t2.text_out, "Tyres look good.")
                self.assertEqual(t2.audio_out, pcm_r2_24k)
                payload3 = llm_sess.calls[2]["json"]
                self.assertEqual(
                    payload3["messages"][1],
                    {"role": "user", "content": "fuel check"},
                )
                self.assertEqual(
                    payload3["messages"][2],
                    {"role": "assistant", "content": "18.5 laps of fuel left."},
                )
                await backend.stop()

    async def test_level3_proactive_event_and_cancellation(self) -> None:
        clock = FakeClock(550.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "l3_events_cancel.db"
            _seed_v5_race_db(db_path, now_s=clock.now)
            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=24000, channels=1))
            audio_io = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_stream)

            pcm_ev = synthesize_tone_pcm(40, sample_rate_hz=24000, freq_hz=520.0)
            b64_ev = base64.b64encode(pcm_ev).decode("ascii")
            llm_sess = _FakeHttpSession(
                [
                    _FakeHttpResponse(
                        chunks=[
                            f'data: {{"choices":[{{"delta":{{"audio":{{"data":"{b64_ev}","transcript":"Five second penalty."}}}}}}]}}\n\n'.encode(),
                            b"data: [DONE]\n\n",
                        ]
                    )
                ]
            )
            llm = OpenAILLMClient(
                api_key="sk-key",
                model="gpt-audio-1.5",
                accepts_audio=True,
                emits_audio=True,
                session_factory=lambda: llm_sess,
            )
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                pipeline = VoicePipeline(
                    stt=None,
                    llm=llm,
                    tts=None,
                    audio_io=audio_io,
                    harness=harness,
                )
                backend = TurnBasedBackend(pipeline, harness, audio_io, clock=clock)
                await backend.start([], "Radio prompt.")

                ev_turn = await backend.event_turn(
                    EventRecord(
                        id=20,
                        session_id=1,
                        type="penalty_issued",
                        priority=1,
                        lap=12,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        payload={"seconds": 5},
                    ),
                    respond=True,
                )
                assert ev_turn is not None
                self.assertEqual(ev_turn.text_out, "Five second penalty.")
                self.assertEqual(ev_turn.audio_out, pcm_ev)
                self.assertEqual(out_stream.all_bytes(), pcm_ev)
                await backend.stop()

            # Cancellation mid-stream flushes audio output
            class _SlowAudioOutLLM(LLMClient):
                accepts_audio = True
                emits_audio = True

                async def stream(
                    self,
                    messages: Sequence[Mapping[str, Any]],
                    tools: Sequence[Mapping[str, Any]],
                ) -> AsyncIterator[StreamChunk]:
                    yield AudioFrame(pcm_bytes=pcm_ev, sample_rate_hz=24000)
                    yield TextDelta("Starting ")
                    await asyncio.sleep(5.0)
                    yield TextDelta("never.")

            out_cancel = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=24000, channels=1))
            audio_cancel = AudioIO(input_stream=FakeAudioInputStream(), output_stream=out_cancel)
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                p_cancel = VoicePipeline(
                    stt=None,
                    llm=_SlowAudioOutLLM(),
                    tts=None,
                    audio_io=audio_cancel,
                    harness=harness,
                )
                cancel_evt = asyncio.Event()

                async def _cancel_soon() -> None:
                    await asyncio.sleep(0.03)
                    cancel_evt.set()

                c_task = asyncio.create_task(_cancel_soon())
                cancelled_turn = await asyncio.wait_for(
                    p_cancel.run_turn(
                        Turn(audio_in=synthesize_tone_pcm(40)),
                        messages=[{"role": "system", "content": "sys"}],
                        tools=[],
                        cancel_event=cancel_evt,
                    ),
                    timeout=1.0,
                )
                await c_task
                self.assertTrue(cancelled_turn.cancelled)
                self.assertGreaterEqual(out_cancel.flush_count, 1)

    async def test_level3_config_factory_wiring_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "l3.yaml"
            cfg_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  providers:\n"
                "    gemini: { api_key: gm-key }\n"
                "    openai: { api_key: sk-key }\n"
                "  turn_based:\n"
                "    stt: { provider: gemini, model: gemini-3.5-transcribe }\n"
                "    history_stt: { provider: gemini, model: gemini-3.5-transcribe }\n"
                "    llm: { provider: openai, model: gpt-audio-1.5, accepts_audio: true, emits_audio: true, voice: cedar }\n"
                "    tts: { provider: gemini, model: gemini-3.8-flash-lite-tts }\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.voice.turn_based.llm.voice, "cedar")
            mode, desc = describe_voice_backend(cfg, fake=False)
            self.assertEqual(mode, "turn_based")
            self.assertIn("level=3", desc)
            self.assertIn("stt=skipped(audio-in)", desc)
            self.assertIn("tts=skipped(audio-out)", desc)
            self.assertIn("gpt-audio-1.5(voice=cedar)", desc)

            audio_io = AudioIO(
                cfg.voice.audio,
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(tmp_path / "empty.db") as harness:
                backend = build_voice_backend(cfg, harness=harness, audio_io=audio_io)
                assert isinstance(backend, TurnBasedBackend)
                self.assertIsNone(backend.pipeline.stt)
                self.assertIsNone(backend.pipeline.tts)
                self.assertIsInstance(backend.pipeline.history_stt, GeminiSTT)
                self.assertIsInstance(backend.pipeline.llm, OpenAILLMClient)
                assert isinstance(backend.pipeline.llm, OpenAILLMClient)
                self.assertTrue(backend.pipeline.llm.accepts_audio)
                self.assertTrue(backend.pipeline.llm.emits_audio)
                self.assertEqual(backend.pipeline.llm.voice, "cedar")

    def test_provider_and_config_default_fallbacks(self) -> None:
        self.assertEqual(GeminiLLMClient(api_key="k").model, "gemini-3.8-flash")
        oai_llm = OpenAILLMClient(api_key="k")
        self.assertEqual(oai_llm.model, "gpt-6-luna")
        self.assertEqual(oai_llm.voice, "cedar")
        self.assertEqual(GeminiSTT(api_key="k").model, "gemini-3.5-transcribe")
        self.assertEqual(OpenAISTT(api_key="k").model, "gpt-transcribe")
        gem_tts = GeminiTTS(api_key="k")
        self.assertEqual(gem_tts.model, "gemini-3.8-flash-lite-tts")
        self.assertEqual(gem_tts.voice, "Orus")

        with tempfile.TemporaryDirectory() as tmp:
            p_oai_rt = Path(tmp) / "oai_rt.yaml"
            p_oai_rt.write_text(
                "voice:\n  realtime:\n    model: gpt-realtime-2.1\n",
                encoding="utf-8",
            )
            cfg_rt = load_config(p_oai_rt)
            self.assertEqual(cfg_rt.voice.realtime.voice, "cedar")

            p_oai_tb = Path(tmp) / "oai_tb.yaml"
            p_oai_tb.write_text(
                "voice:\n  strategy: turn_based\n  turn_based:\n    llm:\n      provider: openai\n",
                encoding="utf-8",
            )
            cfg_tb = load_config(p_oai_tb)
            self.assertEqual(cfg_tb.voice.turn_based.llm.model, "gpt-6-luna")

    async def test_openrouter_and_ollama_llm_clients(self) -> None:
        sse_stream = [
            b'data: {"choices":[{"delta":{"content":"Box this lap. "}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_or_1","function":{"name":"get_fuel_status","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        or_sess = _FakeHttpSession([_FakeHttpResponse(chunks=sse_stream)])
        or_llm = OpenRouterLLMClient(
            api_key="or-secret",
            model="anthropic/claude-sonnet-4",
            session_factory=lambda: or_sess,
        )
        or_chunks = [c async for c in or_llm.stream([{"role": "user", "content": "status?"}], [])]
        self.assertEqual(
            or_chunks,
            [
                TextDelta("Box this lap. "),
                ToolCall(id="call_or_1", name="get_fuel_status", arguments={}),
            ],
        )
        self.assertEqual(or_sess.calls[0]["url"], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(or_sess.calls[0]["headers"]["Authorization"], "Bearer or-secret")
        self.assertEqual(or_sess.calls[0]["json"]["model"], "anthropic/claude-sonnet-4")
        await or_llm.aclose()

        or_missing_key = OpenRouterLLMClient(api_key=None, model="anthropic/claude-sonnet-4")
        with self.assertRaisesRegex(RuntimeError, r"voice\.providers\.openrouter\.api_key"):
            async for _ in or_missing_key.stream([{"role": "user", "content": "hi"}], []):
                pass

        ollama_sess = _FakeHttpSession(
            [_FakeHttpResponse(chunks=[b'data: {"choices":[{"delta":{"content":"Two laps left."}}]}\n\n', b"data: [DONE]\n\n"])]
        )
        ollama_llm = OllamaLLMClient(model="qwen3:8b", session_factory=lambda: ollama_sess)
        ollama_chunks = [c async for c in ollama_llm.stream([{"role": "user", "content": "fuel?"}], [])]
        self.assertEqual(ollama_chunks, [TextDelta("Two laps left.")])
        self.assertEqual(ollama_sess.calls[0]["url"], "http://localhost:11434/v1/chat/completions")
        self.assertNotIn("Authorization", ollama_sess.calls[0]["headers"])
        self.assertEqual(ollama_sess.calls[0]["json"]["model"], "qwen3:8b")
        self.assertEqual(ollama_sess.calls[0]["json"]["reasoning_effort"], "none")
        await ollama_llm.aclose()

    def test_ollama_and_openrouter_config_factory_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "empty.db"

            ollama_cfg_path = tmp_path / "ollama.yaml"
            ollama_cfg_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  providers:\n"
                "    gemini: { api_key: gm-key }\n"
                "  turn_based:\n"
                "    stt: { provider: gemini }\n"
                "    llm: { provider: ollama, model: qwen3:8b }\n"
                "    tts: { provider: gemini }\n",
                encoding="utf-8",
            )
            ollama_cfg = load_config(ollama_cfg_path)

            or_cfg_path = tmp_path / "openrouter.yaml"
            or_cfg_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  providers:\n"
                "    gemini: { api_key: gm-key }\n"
                "    openrouter: { api_key: or-key }\n"
                "  turn_based:\n"
                "    stt: { provider: gemini }\n"
                "    llm: { provider: openrouter, model: openai/gpt-4o-mini }\n"
                "    tts: { provider: gemini }\n",
                encoding="utf-8",
            )
            or_cfg = load_config(or_cfg_path)

            audio_io = AudioIO(
                ollama_cfg.voice.audio,
                input_stream=FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path) as harness:
                ollama_backend = build_voice_backend(ollama_cfg, harness=harness, audio_io=audio_io)
                assert isinstance(ollama_backend, TurnBasedBackend)
                self.assertIsInstance(ollama_backend.pipeline.llm, OllamaLLMClient)
                self.assertEqual(ollama_backend.pipeline.llm.model, "qwen3:8b")

                or_backend = build_voice_backend(or_cfg, harness=harness, audio_io=audio_io)
                assert isinstance(or_backend, TurnBasedBackend)
                self.assertIsInstance(or_backend.pipeline.llm, OpenRouterLLMClient)
                self.assertEqual(or_backend.pipeline.llm.model, "openai/gpt-4o-mini")

            missing_model_path = tmp_path / "missing_model.yaml"
            missing_model_path.write_text(
                "voice:\n"
                "  strategy: turn_based\n"
                "  turn_based:\n"
                "    llm: { provider: ollama }\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, r"voice\.turn_based\.llm\.model is required"):
                load_config(missing_model_path)

            for audio_flag in ("accepts_audio", "emits_audio"):
                bad_audio_path = tmp_path / f"bad_{audio_flag}.yaml"
                bad_audio_path.write_text(
                    "voice:\n"
                    "  strategy: turn_based\n"
                    "  turn_based:\n"
                    f"    llm: {{ provider: openrouter, model: openai/gpt-4o-mini, {audio_flag}: true }}\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, r"text only"):
                    load_config(bad_audio_path)


if __name__ == "__main__":
    unittest.main()
