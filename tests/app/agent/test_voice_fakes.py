"""Phase 3 V1 tests: AudioPlayer, AudioIO, VoiceBackend/STT/LLM/TTS interfaces, FakeVoiceBackend, and RaceEngineerAgent."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

from racing.app.agent import DEFAULT_SYSTEM_PROMPT, RaceEngineerAgent, build_system_prompt
from racing.app.agent.audio import (
    AudioDeviceInfo,
    AudioFormat,
    AudioFrame,
    AudioInputStream,
    AudioIO,
    AudioPlayer,
    KeyboardBackend,
    MemoryAudioOutputStream,
    PushToTalk,
    key_name_to_vk,
    list_output_devices,
)
from racing.app.agent.audio.cli import main as ptt_cli
from racing.app.agent.voice import (
    STT,
    TTS,
    FakeLLMClient,
    FakeSTT,
    FakeTTS,
    FakeVoiceBackend,
    LLMClient,
    ScriptedTurn,
    TextDelta,
    ToolCall,
    VoiceBackend,
    synthesize_tone_pcm,
)
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.common.canonical import Provenance
from racing.common.config import AudioConfig, PushToTalkConfig
from racing.common.db import apply_migrations, connect_db


class _FakeAudioInputStream(AudioInputStream):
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


class _FakeKeyboardBackend(KeyboardBackend):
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


def _seed_synthetic_race_db(db_path: Path, *, now_s: float = 100.0) -> None:
    """Create a minimal synthetic telemetry DB inside TemporaryDirectory for offline V1 tests."""
    conn = connect_db(db_path)
    try:
        apply_migrations(conn)
        caps = {
            "session.track_name": Provenance.NATIVE.value,
            "session.session_type": Provenance.NATIVE.value,
            "own_car.position": Provenance.NATIVE.value,
            "own_car.current_lap": Provenance.NATIVE.value,
            "standings.entries": Provenance.NATIVE.value,
            "flags.flag": Provenance.NATIVE.value,
            "fuel.fuel_in_tank_kg": Provenance.UNAVAILABLE.value,
        }
        session_json = json.dumps(
            {
                "game_id": "f1",
                "session_uid": "v1-offline-1",
                "session_type": "race",
                "track_name": "Spa-Francorchamps",
                "total_laps": 44,
                "track_length_m": 7004.0,
            }
        )
        own_car_json = json.dumps(
            {
                "position": 4,
                "current_lap": 12,
                "speed_kph": 286.0,
                "gear": 7,
                "lap_distance_m": 2100.0,
                "in_pits": False,
            }
        )
        standings_json = json.dumps(
            {
                "player_car_index": 0,
                "entries": [
                    {
                        "car_index": 1,
                        "driver_name": "Leclerc",
                        "position": 3,
                        "current_lap": 12,
                        "lap_distance_m": 2300.0,
                        "gap_to_leader_s": 4.0,
                        "gap_to_car_ahead_s": 1.8,
                        "tyre_compound": "medium",
                    },
                    {
                        "car_index": 0,
                        "driver_name": "Player",
                        "position": 4,
                        "current_lap": 12,
                        "lap_distance_m": 2100.0,
                        "gap_to_leader_s": 5.4,
                        "gap_to_car_ahead_s": 1.4,
                        "tyre_compound": "medium",
                    },
                ],
            }
        )
        flags_json = json.dumps({"flag": "none", "safety_car": "none"})
        with conn:
            cur = conn.execute(
                "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("v1-offline-1", "f1", "Spa-Francorchamps", "race", now_s - 60.0, json.dumps(caps)),
            )
            sid = cur.lastrowid
            for domain, payload in (
                ("session", session_json),
                ("own_car", own_car_json),
                ("standings", standings_json),
                ("flags", flags_json),
            ):
                conn.execute(
                    "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (sid, domain, payload, now_s, 1),
                )
            conn.execute(
                "INSERT INTO heartbeat (id, updated_at, game_id, status) VALUES (1, ?, 'f1', 'running')",
                (now_s,),
            )
            conn.execute(
                "INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, "yellow_flag", 2, 12, now_s, now_s + 30.0, "yflg-s1", '{"sector": 1}'),
            )
    finally:
        conn.close()


class AudioPlayerAndAudioIOTests(unittest.TestCase):
    def test_audio_player_resample_clip_and_flush(self) -> None:
        out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=16000, channels=1))
        player = AudioPlayer(out_stream)

        frame_24k = AudioFrame(
            pcm_bytes=synthesize_tone_pcm(100, sample_rate_hz=24000),
            sample_rate_hz=24000,
            channels=1,
        )
        self.assertAlmostEqual(frame_24k.duration_ms, 100.0, places=1)
        self.assertEqual(frame_24k.fmt.sample_rate_hz, 24000)

        with player:
            self.assertTrue(out_stream.started)
            player.play(frame_24k)
            self.assertTrue(player.is_playing)
            self.assertEqual(len(out_stream.written_chunks[0]), AudioFormat(16000, 1).ms_to_bytes(100))

            player.play_clip(b"\x01\x02" * 200)
            self.assertEqual(len(out_stream.written_chunks), 2)

            player.flush()
            self.assertFalse(player.is_playing)
            self.assertEqual(out_stream.flush_count, 1)

        self.assertTrue(out_stream.stopped)
        for dev in list_output_devices():
            self.assertIsInstance(dev, AudioDeviceInfo)

    def test_audio_io_lifecycle_capture_and_playback(self) -> None:
        in_stream = _FakeAudioInputStream()
        out_stream = MemoryAudioOutputStream()
        audio_io = AudioIO(
            AudioConfig(sample_rate_hz=16000, channels=1),
            input_stream=in_stream,
            output_stream=out_stream,
        )

        with audio_io:
            self.assertTrue(in_stream.started)
            self.assertTrue(out_stream.started)
            in_stream.push_chunk(b"\x10\x20" * 160)
            self.assertEqual(audio_io.capture(), b"\x10\x20" * 160)
            audio_io.play_clip(b"\x05\x06" * 320)
            self.assertTrue(audio_io.is_playing)
            audio_io.flush_output()
            self.assertFalse(audio_io.is_playing)

            tone_16k = synthesize_tone_pcm(50, sample_rate_hz=16000)
            res_24k = audio_io.resample(tone_16k, 16000, 24000)
            self.assertEqual(len(res_24k), AudioFormat(24000, 1).ms_to_bytes(50))

        self.assertTrue(in_stream.stopped)
        self.assertTrue(out_stream.stopped)


class VoiceInterfacesAndFakeComponentsTests(unittest.IsolatedAsyncioTestCase):
    def test_abstract_voice_interfaces_cannot_be_instantiated(self) -> None:
        for cls in (VoiceBackend, STT, LLMClient, TTS):
            with self.assertRaises(TypeError):
                cls()  # type: ignore[abstract]

    @unittest.skipUnless(sys.platform == "win32", "uses the Win32 audio and wheel device APIs")
    def test_cli_devices_includes_audio_outputs(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = ptt_cli(["devices", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(stdout.getvalue())
        self.assertIn("wheels", payload)
        self.assertIn("audio_inputs", payload)
        self.assertIn("audio_outputs", payload)

    async def test_fake_stt_llm_tts_components_stream_offline(self) -> None:
        stt = FakeSTT(["what is the gap ahead?"])
        llm = FakeLLMClient(
            responses=[
                [
                    ToolCall(id="tc-1", name="get_gap_to", arguments={"target": "ahead"}),
                    TextDelta("Gap to Leclerc "),
                    TextDelta("is 1.4 seconds."),
                    AudioFrame(pcm_bytes=synthesize_tone_pcm(30), sample_rate_hz=16000),
                ]
            ],
            accepts_audio=False,
            emits_audio=False,
        )
        tts = FakeTTS()

        transcript = await stt.transcribe(b"\x00\x01" * 1600)
        self.assertEqual(transcript, "what is the gap ahead?")
        self.assertEqual(stt.calls, [(3200, 16000)])

        chunks: list[object] = []
        async for chunk in llm.stream([{"role": "user", "content": transcript}], []):
            chunks.append(chunk)
        self.assertIsInstance(chunks[0], ToolCall)
        self.assertIsInstance(chunks[1], TextDelta)
        self.assertIsInstance(chunks[3], AudioFrame)

        async def _text_gen():
            for chunk in chunks:
                if isinstance(chunk, TextDelta):
                    yield chunk.text

        frames = [frame async for frame in tts.synthesize(_text_gen())]
        self.assertEqual(len(frames), 2)
        self.assertEqual(tts.spoken_texts, ["Gap to Leclerc ", "is 1.4 seconds."])


class FakeVoiceBackendAndAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_driver_turn_tools_events_and_cancel_offline(self) -> None:
        now_s = 100.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v1_race.db"
            _seed_synthetic_race_db(db_path, now_s=now_s)

            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = FakeVoiceBackend(
                    harness,
                    audio_io,
                    scripted_turns=[
                        ScriptedTurn(
                            transcript="status and fuel please",
                            tool_calls=(
                                ("get_race_summary", {}),
                                ("get_fuel_status", {}),
                            ),
                            reply_fn=lambda results: (
                                f"P{results[0].data['position_and_gaps']['position']}, "
                                f"fuel available={results[1].available}"
                            ),
                            audio_duration_ms=100,
                        ),
                        ScriptedTurn(
                            transcript="give me a long briefing",
                            tool_calls=(("get_race_summary", {}),),
                            reply="Full race briefing.",
                            audio_duration_ms=120,
                            chunk_count=4,
                            chunk_delay_s=0.05,
                        ),
                    ],
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io)

                async with agent:
                    self.assertTrue(agent.is_started)
                    self.assertTrue(backend.started)
                    self.assertEqual(backend.system_prompt, build_system_prompt(game_id="f1"))
                    self.assertEqual(build_system_prompt(), DEFAULT_SYSTEM_PROMPT)
                    self.assertIn("available=false", build_system_prompt())
                    tool_names = {t["name"] for t in backend.tools}
                    self.assertIn("get_race_summary", tool_names)
                    # fuel.fuel_in_tank_kg is UNAVAILABLE in this synthetic DB -> filtered out of tools
                    self.assertNotIn("get_fuel_status", tool_names)

                    # Silent event injection must queue without playing audio
                    ev = EventRecord(
                        id=1,
                        session_id=1,
                        type="yellow_flag",
                        priority=2,
                        lap=12,
                        created_at=now_s,
                        valid_until=now_s + 20.0,
                        payload={"sector": 1},
                    )
                    silent_turn = await agent.on_event(ev, respond=False)
                    self.assertIsNone(silent_turn)
                    self.assertEqual(len(backend.pending_context), 1)
                    self.assertEqual(len(out_stream.written_chunks), 0)

                    # Driver turn runs real harness calls (including unavailable fuel tool) and plays PCM
                    clip = synthesize_tone_pcm(150)
                    turn1 = await agent.on_driver_clip(clip)
                    self.assertFalse(turn1.cancelled)
                    self.assertEqual(turn1.text_out, "P4, fuel available=False")
                    self.assertEqual(len(turn1.tool_calls), 2)
                    self.assertTrue(turn1.tool_calls[0]["result"]["available"])
                    self.assertFalse(turn1.tool_calls[1]["result"]["available"])
                    self.assertEqual(len(backend.pending_context), 0)
                    self.assertGreater(len(out_stream.all_bytes()), 0)

                    # Event turn with respond=True speaks back
                    spoken_ev = await agent.on_event(ev, respond=True)
                    self.assertIsNotNone(spoken_ev)
                    assert spoken_ev is not None
                    self.assertIn("yellow_flag", spoken_ev.text_out or "")

                    # Mid-turn cancellation flushes audio output and marks turn cancelled
                    turn2_task = asyncio.create_task(agent.on_driver_clip(clip))
                    await asyncio.sleep(0.02)
                    await agent.cancel_current()
                    turn2 = await turn2_task
                    self.assertTrue(turn2.cancelled)
                    self.assertGreaterEqual(backend.cancel_count, 1)
                    self.assertGreaterEqual(out_stream.flush_count, 1)

                self.assertTrue(backend.stopped)
                self.assertFalse(agent.is_started)

    async def test_agent_run_loop_with_ptt_and_harness_events_offline(self) -> None:
        now_s = 200.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v1_ptt_loop.db"
            _seed_synthetic_race_db(db_path, now_s=now_s)

            kb = _FakeKeyboardBackend()
            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)

            ptt_cfg = PushToTalkConfig(
                source="keyboard",
                key_binding="F9",
                min_clip_ms=50,
                max_clip_ms=2000,
                pre_roll_ms=40,
                tail_pad_ms=20,
            )
            ptt = PushToTalk(
                ptt_cfg,
                audio_stream=in_stream,
                keyboard_backend=kb,
                poll_interval_s=0.005,
            )

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = FakeVoiceBackend(
                    harness,
                    audio_io,
                    scripted_turns=[
                        ScriptedTurn(
                            transcript="gap ahead",
                            tool_calls=(("get_gap_to", {"target": "ahead"}),),
                            reply_fn=lambda results: f"Gap ahead {results[0].data['gap_s']}s",
                            audio_duration_ms=80,
                        )
                    ],
                )
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    ptt=ptt,
                )

                async def _simulate_driver_ptt() -> None:
                    await asyncio.sleep(0.03)
                    in_stream.push_chunk(synthesize_tone_pcm(40))
                    kb.press("F9")
                    in_stream.push_chunk(synthesize_tone_pcm(80))
                    await asyncio.sleep(0.08)
                    kb.release("F9")
                    in_stream.push_chunk(synthesize_tone_pcm(30))
                    for _ in range(30):
                        if len(agent.completed_turns) >= 2:
                            break
                        await asyncio.sleep(0.02)
                    await agent.stop()

                driver_task = asyncio.create_task(_simulate_driver_ptt())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await driver_task

                # Yellow flag in DB was routed through EventPolicy -> CalloutLibrary + silent context before driver clip
                self.assertEqual(len(agent.completed_turns), 2)
                texts = [t.text_out for t in agent.completed_turns]
                self.assertIn("Yellow flag sector 1.", texts)
                self.assertIn("Gap ahead 1.4s", texts)
                self.assertEqual(len(backend.pending_context), 0)
                self.assertGreater(len(out_stream.all_bytes()), 0)
                self.assertTrue(in_stream.stopped)
                self.assertTrue(out_stream.stopped)


if __name__ == "__main__":
    unittest.main()
