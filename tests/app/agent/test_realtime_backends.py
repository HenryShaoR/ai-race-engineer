"""Phase 3 V2 tests: GeminiLiveBackend & OpenAIRealtimeBackend (PTT and no-PTT always-on modes, tools, latency, resync)."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import unittest
from collections import deque
from pathlib import Path

from racing.app.agent import RaceEngineerAgent
from racing.app.agent.audio import (
    AudioFormat,
    AudioInputStream,
    AudioIO,
    MemoryAudioOutputStream,
    PushToTalk,
)
from racing.app.agent.voice import (
    FakeVoiceBackend,
    GeminiLiveBackend,
    OpenAIRealtimeBackend,
    ScriptedTurn,
    WebSocketTransport,
    build_realtime_backend,
    synthesize_tone_pcm,
)
from racing.app.agent.voice.base import TurnSource
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.common.canonical import Provenance
from racing.common.config import (
    PushToTalkConfig,
    RealtimeConfig,
    load_config,
)
from racing.common.db import apply_migrations, connect_db
from tests.support.fakes import FakeClock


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


class _FakeWebSocketTransport(WebSocketTransport):
    def __init__(self, on_send=None) -> None:
        self._connected = False
        self.closed = False
        self.url: str = ""
        self.headers: dict[str, str] = {}
        self.sent: list[dict[str, object]] = []
        self._incoming: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        self._on_send = on_send

    @property
    def connected(self) -> bool:
        return self._connected and not self.closed

    async def connect(self, url: str, headers=None) -> None:
        self.url = url
        self.headers = dict(headers or {})
        self._connected = True
        self.closed = False

    def push_incoming(self, msg: dict[str, object] | None) -> None:
        self._incoming.put_nowait(msg)

    async def send_json(self, payload) -> None:
        item = dict(payload)
        self.sent.append(item)
        if self._on_send is not None:
            res = self._on_send(item, self)
            if asyncio.iscoroutine(res):
                await res

    async def receive_json(self) -> dict[str, object] | None:
        return await self._incoming.get()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._connected = False
            self._incoming.put_nowait(None)


def _seed_v2_race_db(db_path: Path, *, now_s: float = 100.0) -> None:
    conn = connect_db(db_path)
    try:
        apply_migrations(conn)
        caps = {
            "session.track_name": Provenance.NATIVE.value,
            "session.session_type": Provenance.NATIVE.value,
            "own_car.position": Provenance.NATIVE.value,
            "own_car.current_lap": Provenance.NATIVE.value,
            "standings.entries": Provenance.NATIVE.value,
            "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
            "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
            "flags.flag": Provenance.NATIVE.value,
        }
        with conn:
            cur = conn.execute(
                "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("v2-test-1", "f1", "Silverstone", "race", now_s - 45.0, json.dumps(caps)),
            )
            sid = cur.lastrowid
            for domain, payload in (
                (
                    "session",
                    json.dumps(
                        {
                            "game_id": "f1",
                            "session_uid": "v2-test-1",
                            "session_type": "race",
                            "track_name": "Silverstone",
                            "total_laps": 52,
                            "track_length_m": 5891.0,
                        }
                    ),
                ),
                (
                    "own_car",
                    json.dumps(
                        {
                            "position": 2,
                            "current_lap": 18,
                            "speed_kph": 302.0,
                            "gear": 8,
                            "in_pits": False,
                        }
                    ),
                ),
                (
                    "standings",
                    json.dumps(
                        {
                            "player_car_index": 0,
                            "entries": [
                                {
                                    "car_index": 1,
                                    "driver_name": "Norris",
                                    "position": 1,
                                    "current_lap": 18,
                                    "gap_to_leader_s": 0.0,
                                    "gap_to_car_ahead_s": 0.0,
                                },
                                {
                                    "car_index": 0,
                                    "driver_name": "Player",
                                    "position": 2,
                                    "current_lap": 18,
                                    "gap_to_leader_s": 2.3,
                                    "gap_to_car_ahead_s": 2.3,
                                },
                            ],
                        }
                    ),
                ),
                (
                    "fuel",
                    json.dumps(
                        {
                            "fuel_in_tank_kg": 44.5,
                            "fuel_capacity_kg": 110.0,
                            "fuel_remaining_laps": 28.0,
                        }
                    ),
                ),
                ("flags", json.dumps({"flag": "none", "safety_car": "none"})),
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
    finally:
        conn.close()


class RealtimeConfigTests(unittest.TestCase):
    def test_realtime_config_validation_and_factory_ptt_vs_always_on(self) -> None:
        default_cfg = load_config()
        self.assertEqual(default_cfg.voice.realtime.provider, "gemini")
        self.assertEqual(default_cfg.voice.realtime.model, "gemini-3.8-live")
        self.assertEqual(default_cfg.voice.realtime.voice, "Orus")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for gem_model in (
                "gemini-3.8-live",
                "gemini-3.1-flash-live-preview",
            ):
                gem_path = tmp_path / f"{gem_model}.yaml"
                gem_path.write_text(
                    f"voice:\n  realtime:\n    model: {gem_model}\n",
                    encoding="utf-8",
                )
                loaded_g = load_config(gem_path)
                self.assertEqual(loaded_g.voice.realtime.model, gem_model)
                self.assertEqual(loaded_g.voice.realtime.provider, "gemini")

            for oai_model in (
                "gpt-realtime-2.1",
                "gpt-realtime-2.1-mini",
                "gpt-realtime-2",
                "gpt-realtime-1.5",
            ):
                oai_path = tmp_path / f"{oai_model}.yaml"
                oai_path.write_text(
                    f"voice:\n  realtime:\n    model: {oai_model}\n",
                    encoding="utf-8",
                )
                loaded_o = load_config(oai_path)
                self.assertEqual(loaded_o.voice.realtime.model, oai_model)
                self.assertEqual(loaded_o.voice.realtime.provider, "openai")

            # Both providers' keys stored side-by-side under voice.providers; switching model switches active credentials
            cfg_path = tmp_path / "rt.yaml"
            cfg_path.write_text(
                "voice:\n"
                "  strategy: realtime\n"
                "  providers:\n"
                "    gemini:\n"
                "      api_key: gm-key\n"
                "    openai:\n"
                "      api_key: sk-test\n"
                "  push_to_talk:\n"
                "    source: none\n"
                "  realtime:\n"
                "    model: gpt-realtime-2.1\n"
                "    voice: ash\n"
                "    session_max_age_s: 300\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.voice.realtime.provider, "openai")
            self.assertEqual(cfg.voice.realtime.model, "gpt-realtime-2.1")
            self.assertEqual(cfg.voice.providers.openai.api_key, "sk-test")
            self.assertEqual(cfg.voice.realtime.voice, "ash")
            self.assertEqual(cfg.voice.providers.gemini.api_key, "gm-key")
            self.assertEqual(cfg.voice.realtime.session_max_age_s, 300.0)

            audio_io = AudioIO(
                cfg.voice.audio,
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(tmp_path / "empty.db") as harness:
                backend = build_realtime_backend(cfg, harness=harness, audio_io=audio_io)
                self.assertIsInstance(backend, OpenAIRealtimeBackend)
                self.assertFalse(backend.ptt_enabled)
                self.assertEqual(backend._api_key, "sk-test")

                cfg.voice.realtime.model = "gemini-3.8-live"
                cfg.voice.realtime.voice = "Kore"
                cfg.voice.push_to_talk.source = "both"
                self.assertEqual(cfg.voice.realtime.provider, "gemini")
                backend_ptt = build_realtime_backend(cfg, harness=harness, audio_io=audio_io)
                self.assertIsInstance(backend_ptt, GeminiLiveBackend)
                self.assertTrue(backend_ptt.ptt_enabled)
                self.assertEqual(backend_ptt._api_key, "gm-key")

            for bad_yaml in (
                "voice:\n  realtime:\n    provider: gemini\n    model: gemini-3.8-live\n",
                "voice:\n  realtime:\n    gemini:\n      api_key: gm-key\n",
                "voice:\n  realtime:\n    openai:\n      api_key: sk-test\n",
                "voice:\n  realtime:\n    model: ''\n",
                "voice:\n  realtime:\n    model: gpt-live-1.1\n",
                "voice:\n  realtime:\n    model: gemini-unknown\n",
                "voice:\n  realtime:\n    session_max_age_s: 0\n",
            ):
                bad_path = tmp_path / "bad.yaml"
                bad_path.write_text(bad_yaml, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(bad_path)


class GeminiLiveBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_ptt_mode_tools_resampling_latency_events_and_resync(self) -> None:
        now_s = 100.0
        clock = FakeClock(10.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_ptt.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []
            pcm_out_24k = synthesize_tone_pcm(80, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "realtimeInput" in msg:
                    ri = msg["realtimeInput"]
                    assert isinstance(ri, dict)
                    if "activityEnd" in ri:
                        clock.advance(0.025)
                        ws.push_incoming(
                            {
                                "toolCall": {
                                    "functionCalls": [
                                        {
                                            "id": "call-1",
                                            "name": "get_gap_to",
                                            "args": {"target": "ahead"},
                                        }
                                    ]
                                }
                            }
                        )
                elif "toolResponse" in msg:
                    clock.advance(0.030)
                    ws.push_incoming(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "gap ahead"},
                                "outputTranscription": {"text": "Norris is 2.3s ahead."},
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_out_24k).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "turnComplete": True,
                            }
                        }
                    )
                elif "clientContent" in msg:
                    cc = msg["clientContent"]
                    assert isinstance(cc, dict)
                    if cc.get("turnComplete"):
                        ws.push_incoming(
                            {
                                "serverContent": {
                                    "modelTurn": {
                                        "parts": [
                                            {"text": "Yellow flag sector 1."},
                                            {
                                                "inlineData": {
                                                    "mimeType": "audio/pcm;rate=24000",
                                                    "data": base64.b64encode(pcm_out_24k).decode("ascii"),
                                                }
                                            },
                                        ]
                                    },
                                    "turnComplete": True,
                                }
                            }
                        )

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=16000, channels=1))
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Kore",
                        session_max_age_s=60.0,
                    ),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io)

                async with agent:
                    setup = transports[0].sent[0]["setup"]
                    assert isinstance(setup, dict)
                    self.assertTrue(
                        setup["realtimeInputConfig"]["automaticActivityDetection"]["disabled"]
                    )
                    self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
                    self.assertIn("tools", setup)
                    decls = setup["tools"][0]["functionDeclarations"]
                    decl_json = json.dumps(decls)
                    for bad_key in ("additionalProperties", '"default"', '"minimum"', '"maximum"'):
                        self.assertNotIn(bad_key, decl_json)
                    for decl in decls:
                        if "parameters" in decl:
                            self.assertTrue(decl["parameters"].get("properties"), msg=decl)

                    # Driver PTT turn triggers activityStart -> audio -> activityEnd -> toolCall -> audio
                    clip_16k = synthesize_tone_pcm(100, sample_rate_hz=16000)
                    turn1 = await agent.on_driver_clip(clip_16k)
                    self.assertEqual(turn1.text_in, "gap ahead")
                    self.assertEqual(turn1.text_out, "Norris is 2.3s ahead.")
                    self.assertEqual(turn1.tool_calls[0]["name"], "get_gap_to")
                    self.assertEqual(turn1.tool_calls[0]["result"]["data"]["target"]["driver_name"], "Norris")
                    self.assertIn("first_audio_ms", turn1.latency_ms)
                    self.assertGreater(turn1.latency_ms["first_audio_ms"], 0.0)
                    self.assertGreaterEqual(
                        turn1.latency_ms["total_ms"], turn1.latency_ms["first_audio_ms"]
                    )

                    # Check activityStart / audio / activityEnd sequence
                    ri_keys = [
                        list(m["realtimeInput"].keys())[0]
                        for m in transports[0].sent
                        if "realtimeInput" in m
                    ]
                    self.assertEqual(ri_keys[0], "activityStart")
                    self.assertIn("audio", ri_keys)
                    self.assertEqual(ri_keys[-1], "activityEnd")

                    # Output audio (24 kHz) was resampled to 16 kHz player format
                    self.assertEqual(len(out_stream.all_bytes()), AudioFormat(16000, 1).ms_to_bytes(80))

                    # Silent and responsive events
                    ev = EventRecord(
                        id=1,
                        session_id=1,
                        type="yellow_flag",
                        priority=2,
                        lap=18,
                        created_at=now_s,
                        valid_until=now_s + 20.0,
                        payload={"sector": 1},
                    )
                    self.assertIsNone(await agent.on_event(ev, respond=False))
                    ev_turn = await agent.on_event(ev, respond=True)
                    self.assertIsNotNone(ev_turn)
                    assert ev_turn is not None
                    self.assertIn("Yellow flag", ev_turn.text_out or "")

                    # goAway or session_max_age_s triggers automatic resync_session() on next turn
                    transports[0].push_incoming({"goAway": {"timeLeft": "5s"}})
                    await asyncio.sleep(0.01)
                    turn2 = await agent.on_driver_clip(clip_16k)
                    self.assertEqual(backend.resync_count, 1)
                    self.assertEqual(len(transports), 2)
                    self.assertTrue(transports[0].closed)
                    self.assertFalse(turn2.cancelled)
                    resync_msgs = [m for m in transports[1].sent if "clientContent" in m]
                    self.assertTrue(resync_msgs)
                    self.assertFalse(resync_msgs[0]["clientContent"]["turnComplete"])
                    self.assertIn("Silverstone", json.dumps(resync_msgs[0]))

    async def test_gemini_no_ptt_always_on_mode_streams_and_handles_barge_in(self) -> None:
        now_s = 120.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_noptt.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []
            pcm_out_24k = synthesize_tone_pcm(60, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)
            ptt = PushToTalk(PushToTalkConfig(source="none"), audio_stream=in_stream, poll_interval_s=0.005)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(model="gemini-3.8-live"),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=False,
                    transport_factory=_make_transport,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, ptt=ptt)

                async def _drive_always_on() -> None:
                    await asyncio.sleep(0.02)
                    setup = transports[0].sent[0]["setup"]
                    assert isinstance(setup, dict)
                    self.assertFalse(
                        setup["realtimeInputConfig"]["automaticActivityDetection"]["disabled"]
                    )
                    in_stream.push_chunk(synthesize_tone_pcm(40, sample_rate_hz=16000))
                    await asyncio.sleep(0.03)
                    # Simulate server VAD output + interruption flush + completed turn
                    transports[0].push_incoming(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "how are the tyres"},
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_out_24k).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                            }
                        }
                    )
                    await asyncio.sleep(0.02)
                    transports[0].push_incoming({"serverContent": {"interrupted": True}})
                    await asyncio.sleep(0.02)
                    transports[0].push_incoming(
                        {
                            "serverContent": {
                                "outputTranscription": {"text": "Looking good on mediums."},
                                "turnComplete": True,
                            }
                        }
                    )
                    await asyncio.sleep(0.03)
                    await agent.stop()

                driver = asyncio.create_task(_drive_always_on())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await driver

                ri_msgs = [m["realtimeInput"] for m in transports[0].sent if "realtimeInput" in m]
                self.assertTrue(any("audio" in r for r in ri_msgs))
                self.assertFalse(any("activityStart" in r or "activityEnd" in r for r in ri_msgs))
                self.assertGreaterEqual(out_stream.flush_count, 1)
                self.assertEqual(len(agent.completed_turns), 1)
                self.assertEqual(agent.completed_turns[0].text_in, "how are the tyres")
                self.assertEqual(agent.completed_turns[0].text_out, "Looking good on mediums.")

    async def test_gemini_setup_fails_fast_when_socket_closes_before_setup_complete(self) -> None:
        now_s = 120.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_close_fail.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    # Simulate peer closing socket immediately without sending setupComplete
                    ws.push_incoming(None)

            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(model="gemini-3.8-live"),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=True,
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                )
                with self.assertRaises(RuntimeError) as ctx:
                    await backend.start(harness.list_tools("gemini"), "sys")
                self.assertIn("before session setup completed", str(ctx.exception))

    async def test_gemini_inactivity_close_stays_idle_then_auto_reconnects_on_next_turn(self) -> None:
        now_s = 120.0
        clock = FakeClock(50.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_inactivity.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            class _InactivityTransport(_FakeWebSocketTransport):
                def __init__(self, on_send=None) -> None:
                    super().__init__(on_send=on_send)
                    self._pending_exc: Exception | None = None

                def push_error(self, exc: Exception) -> None:
                    self._pending_exc = exc
                    self._incoming.put_nowait(None)

                async def receive_json(self) -> dict[str, object] | None:
                    res = await super().receive_json()
                    if res is None and self._pending_exc is not None:
                        exc = self._pending_exc
                        self._pending_exc = None
                        self._connected = False
                        raise exc
                    return res

            transports: list[_InactivityTransport] = []
            pcm_out_24k = synthesize_tone_pcm(40, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "realtimeInput" in msg and "activityEnd" in msg["realtimeInput"]:
                    clock.advance(0.02)
                    ws.push_incoming(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "radio check"},
                                "outputTranscription": {"text": "Loud and clear."},
                                "modelTurn": {
                                    "parts": [
                                        {
                                            "inlineData": {
                                                "mimeType": "audio/pcm;rate=24000",
                                                "data": base64.b64encode(pcm_out_24k).decode("ascii"),
                                            }
                                        }
                                    ]
                                },
                                "turnComplete": True,
                            }
                        }
                    )

            def _make_transport() -> _InactivityTransport:
                ws = _InactivityTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(model="gemini-3.8-live", voice="Orus"),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    # Peer closes socket due to client inactivity after setup succeeded
                    transports[0].push_error(
                        RuntimeError(
                            "WebSocket closed by peer (code=1008, reason=Session closed due to client inactivity.)"
                        )
                    )
                    await asyncio.sleep(0.02)

                    # Idle polling in PTT mode stays disconnected without burn-reconnecting in a loop
                    self.assertFalse(await backend.maybe_resync())
                    self.assertEqual(len(transports), 1)
                    self.assertEqual(backend.resync_count, 0)

                    # Next driver clip auto-reconnects, injects resync summary, and completes cleanly
                    turn = await agent.on_driver_clip(synthesize_tone_pcm(60, sample_rate_hz=16000))
                    self.assertFalse(turn.cancelled)
                    self.assertEqual(turn.text_out, "Loud and clear.")
                    self.assertEqual(backend.resync_count, 1)
                    self.assertEqual(len(transports), 2)
                    resync_msgs = [m for m in transports[1].sent if "clientContent" in m]
                    self.assertTrue(resync_msgs)
                    self.assertIn("Silverstone", json.dumps(resync_msgs[0]))

    async def test_gemini_always_on_quiet_streaming_allows_proactive_resync(self) -> None:
        now_s = 120.0
        clock = FakeClock(50.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_quiet_resync.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                        session_max_age_s=60.0,
                    ),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=False,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                await backend.start(harness.list_tools("gemini"), "sys")
                try:
                    await backend.stream_audio(synthesize_tone_pcm(40, sample_rate_hz=16000))
                    self.assertIsNone(backend.turns.active)

                    clock.advance(65.0)
                    self.assertTrue(await backend.maybe_resync())
                    self.assertEqual(backend.resync_count, 1)
                    self.assertEqual(len(transports), 2)
                    self.assertEqual(backend.history, [])
                finally:
                    await backend.stop()

    async def test_gemini_proactive_race_finished_uses_speak_prompt_with_inline_summary(self) -> None:
        now_s = 120.0
        clock = FakeClock(50.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_finish_prompt.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []
            pcm_out_24k = synthesize_tone_pcm(40, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})
                elif "clientContent" in msg:
                    cc = msg["clientContent"]
                    assert isinstance(cc, dict)
                    if cc.get("turnComplete"):
                        clock.advance(0.02)
                        ws.push_incoming(
                            {
                                "serverContent": {
                                    "modelTurn": {
                                        "parts": [
                                            {"text": "Chequered flag, P2! Great podium drive."},
                                            {
                                                "inlineData": {
                                                    "mimeType": "audio/pcm;rate=24000",
                                                    "data": base64.b64encode(pcm_out_24k).decode("ascii"),
                                                }
                                            },
                                        ]
                                    },
                                    "turnComplete": True,
                                }
                            }
                        )

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            audio_io = AudioIO(
                input_stream=_FakeAudioInputStream(),
                output_stream=MemoryAudioOutputStream(),
            )
            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = GeminiLiveBackend(
                    RealtimeConfig(model="gemini-3.8-live", voice="Orus"),
                    harness,
                    audio_io,
                    api_key="gm-key",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                async with RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock) as agent:
                    finish_ev = EventRecord(
                        id=1,
                        session_id=1,
                        type="race_finished",
                        priority=1,
                        lap=52,
                        created_at=now_s,
                        valid_until=now_s + 60.0,
                        payload={"native_code": "chequered_flag"},
                        critical=True,
                    )
                    turn = await agent.on_event(finish_ev, respond=True)
                    self.assertIsNotNone(turn)
                    assert turn is not None
                    self.assertIn("P2", turn.text_out or "")

                    cc_msgs = [m["clientContent"] for m in transports[0].sent if "clientContent" in m]
                    self.assertTrue(cc_msgs)
                    self.assertTrue(cc_msgs[-1]["turnComplete"])
                    sent_prompt = cc_msgs[-1]["turns"][0]["parts"][0]["text"]
                    self.assertIn("[PROACTIVE RADIO CALL", sent_prompt)
                    self.assertIn("Chequered flag!", sent_prompt)
                    self.assertIn('"finishing_position":2', sent_prompt)
                    self.assertIn("Silverstone", sent_prompt)

                    # A typed message goes up as the user's own words and is answered like speech.
                    typed = await backend.text_turn("Where did we finish?")
                    self.assertEqual(typed.source, TurnSource.TEXT)
                    self.assertEqual(typed.text_in, "Where did we finish?")
                    self.assertIn("P2", typed.text_out or "")
                    last = [m["clientContent"] for m in transports[0].sent if "clientContent" in m][-1]
                    self.assertEqual(last["turns"][0]["parts"][0]["text"], "Where did we finish?")

                    # "Say this": no separate text-to-speech, so the model is asked to read it out.
                    said = await backend.say("Radio check.")
                    self.assertEqual(said.source, TurnSource.SAY)
                    prompt = [m["clientContent"] for m in transports[0].sent if "clientContent" in m][-1]
                    text = prompt["turns"][0]["parts"][0]["text"]
                    self.assertIn("word for word", text)
                    self.assertTrue(text.endswith("Radio check."))


class OpenAIRealtimeBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_ptt_mode_tools_resampling_cancel_and_resync(self) -> None:
        now_s = 150.0
        clock = FakeClock(50.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openai_ptt.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []
            pcm_out_24k = synthesize_tone_pcm(100, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                mtype = msg.get("type")
                if mtype == "session.update":
                    ws.push_incoming({"type": "session.created"})
                    ws.push_incoming({"type": "session.updated"})
                elif mtype == "response.create":
                    saw_tool_output = any(
                        m.get("type") == "conversation.item.create"
                        and isinstance(m.get("item"), dict)
                        and m["item"].get("type") == "function_call_output"
                        for m in ws.sent
                    )
                    if not saw_tool_output:
                        clock.advance(0.015)
                        ws.push_incoming(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "transcript": "how much fuel left",
                            }
                        )
                        ws.push_incoming(
                            {
                                "type": "response.function_call_arguments.done",
                                "call_id": "call_fuel_1",
                                "name": "get_fuel_status",
                                "arguments": "{}",
                            }
                        )
                        ws.push_incoming({"type": "response.done", "response": {"status": "completed"}})
                    else:
                        clock.advance(0.020)
                        ws.push_incoming(
                            {
                                "type": "response.output_audio.delta",
                                "delta": base64.b64encode(pcm_out_24k).decode("ascii"),
                            }
                        )
                        ws.push_incoming(
                            {
                                "type": "response.output_audio_transcript.delta",
                                "delta": "28 laps of fuel remaining.",
                            }
                        )
                        ws.push_incoming({"type": "response.done", "response": {"status": "completed"}})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=16000, channels=1))
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = OpenAIRealtimeBackend(
                    RealtimeConfig(
                        model="gpt-realtime-2.1",
                        voice="alloy",
                        session_max_age_s=100.0,
                    ),
                    harness,
                    audio_io,
                    api_key="sk-test",
                    ptt_enabled=True,
                    transport_factory=_make_transport,
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io)

                async with agent:
                    self.assertNotIn("OpenAI-Beta", transports[0].headers)
                    sess_update = transports[0].sent[0]["session"]
                    assert isinstance(sess_update, dict)
                    self.assertEqual(sess_update["type"], "realtime")
                    self.assertEqual(sess_update["model"], "gpt-realtime-2.1")
                    self.assertEqual(sess_update["output_modalities"], ["audio"])
                    self.assertEqual(sess_update["audio"]["input"]["format"]["rate"], 24000)
                    self.assertIsNone(sess_update["audio"]["input"]["turn_detection"])
                    self.assertEqual(sess_update["audio"]["output"]["voice"], "alloy")

                    # Send 16 kHz clip -> must resample to 24 kHz for OpenAI
                    clip_16k = synthesize_tone_pcm(100, sample_rate_hz=16000)
                    turn = await agent.on_driver_clip(clip_16k)
                    self.assertEqual(turn.text_in, "how much fuel left")
                    self.assertEqual(turn.text_out, "28 laps of fuel remaining.")
                    self.assertEqual(turn.tool_calls[0]["name"], "get_fuel_status")
                    self.assertAlmostEqual(
                        turn.tool_calls[0]["result"]["data"]["fuel_remaining_laps"], 28.0
                    )
                    self.assertIn("first_audio_ms", turn.latency_ms)

                    appended_bytes = sum(
                        len(base64.b64decode(str(m["audio"])))
                        for m in transports[0].sent
                        if m.get("type") == "input_audio_buffer.append"
                    )
                    self.assertEqual(appended_bytes, AudioFormat(24000, 1).ms_to_bytes(100))

                    msg_types = [m["type"] for m in transports[0].sent]
                    self.assertIn("input_audio_buffer.clear", msg_types)
                    self.assertIn("input_audio_buffer.commit", msg_types)
                    self.assertIn("conversation.item.create", msg_types)

                    # Manual resync closes old transport, re-updates session, injects silent summary
                    await backend.resync_session()
                    self.assertEqual(backend.resync_count, 1)
                    self.assertTrue(transports[0].closed)
                    self.assertEqual(len(transports), 2)
                    resync_items = [
                        m for m in transports[1].sent if m.get("type") == "conversation.item.create"
                    ]
                    self.assertTrue(resync_items)
                    self.assertEqual(
                        [m for m in transports[1].sent if m.get("type") == "response.create"],
                        [],
                    )

                    # Cancel sends response.cancel and flushes output
                    await agent.cancel_current()
                    self.assertIn("response.cancel", [m["type"] for m in transports[1].sent])
                    self.assertGreaterEqual(out_stream.flush_count, 1)

    async def test_openai_no_ptt_always_on_server_vad_and_fake_always_on(self) -> None:
        now_s = 180.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openai_noptt.db"
            _seed_v2_race_db(db_path, now_s=now_s)

            transports: list[_FakeWebSocketTransport] = []
            pcm_out_24k = synthesize_tone_pcm(50, sample_rate_hz=24000)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if msg.get("type") == "session.update":
                    ws.push_incoming({"type": "session.updated"})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            in_stream = _FakeAudioInputStream()
            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=in_stream, output_stream=out_stream)
            ptt = PushToTalk(PushToTalkConfig(source="none"), audio_stream=in_stream, poll_interval_s=0.005)

            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness:
                backend = OpenAIRealtimeBackend(
                    RealtimeConfig(model="gpt-realtime-2.1"),
                    harness,
                    audio_io,
                    api_key="sk-test",
                    ptt_enabled=False,
                    transport_factory=_make_transport,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, ptt=ptt)

                async def _simulate_vad_conversation() -> None:
                    await asyncio.sleep(0.02)
                    sess_cfg = transports[0].sent[0]["session"]
                    assert isinstance(sess_cfg, dict)
                    self.assertEqual(sess_cfg["audio"]["input"]["turn_detection"]["type"], "server_vad")

                    in_stream.push_chunk(synthesize_tone_pcm(40, sample_rate_hz=16000))
                    await asyncio.sleep(0.03)
                    transports[0].push_incoming({"type": "input_audio_buffer.speech_started"})
                    transports[0].push_incoming(
                        {
                            "type": "response.audio.delta",
                            "delta": base64.b64encode(pcm_out_24k).decode("ascii"),
                        }
                    )
                    transports[0].push_incoming(
                        {
                            "type": "response.audio_transcript.delta",
                            "delta": "Copy, P2.",
                        }
                    )
                    transports[0].push_incoming({"type": "response.done", "response": {"status": "completed"}})
                    await asyncio.sleep(0.03)
                    await agent.stop()

                driver = asyncio.create_task(_simulate_vad_conversation())
                try:
                    await agent.run(duration_s=1.5, poll_interval_s=0.01)
                finally:
                    await driver

                sent_types = [m["type"] for m in transports[0].sent]
                self.assertIn("input_audio_buffer.append", sent_types)
                self.assertNotIn("input_audio_buffer.commit", sent_types)
                self.assertNotIn("response.create", sent_types)
                self.assertGreaterEqual(out_stream.flush_count, 1)
                self.assertEqual(len(agent.completed_turns), 1)
                self.assertEqual(agent.completed_turns[0].text_out, "Copy, P2.")

            # Verify FakeVoiceBackend also supports always-on streaming through RaceEngineerAgent
            in_stream2 = _FakeAudioInputStream()
            out_stream2 = MemoryAudioOutputStream()
            audio_io2 = AudioIO(input_stream=in_stream2, output_stream=out_stream2)
            ptt2 = PushToTalk(PushToTalkConfig(source="none"), audio_stream=in_stream2, poll_interval_s=0.005)
            with LocalHarness.from_db(db_path, clock=lambda: now_s, initial_cursor=0) as harness2:
                fake_backend = FakeVoiceBackend(
                    harness2,
                    audio_io2,
                    scripted_turns=[ScriptedTurn(reply="Always-on copy.")],
                    always_on_turn_bytes=1200,
                )
                agent2 = RaceEngineerAgent(harness=harness2, backend=fake_backend, audio_io=audio_io2, ptt=ptt2)

                async def _feed_fake() -> None:
                    await asyncio.sleep(0.02)
                    in_stream2.push_chunk(synthesize_tone_pcm(50, sample_rate_hz=16000))
                    await asyncio.sleep(0.06)
                    await agent2.stop()

                t2 = asyncio.create_task(_feed_fake())
                try:
                    await agent2.run(duration_s=1.0, poll_interval_s=0.01)
                finally:
                    await t2

                self.assertEqual(len(agent2.completed_turns), 1)
                self.assertEqual(agent2.completed_turns[0].text_out, "Always-on copy.")


if __name__ == "__main__":
    unittest.main()
