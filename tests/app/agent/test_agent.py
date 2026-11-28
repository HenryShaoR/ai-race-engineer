"""Phase 3 V4 tests: EventPolicy, EventFeed-to-Agent routing, burst throttling, barge-in, idle resync, and replay CLI."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
import wave
from collections import deque
from pathlib import Path

import numpy as np

from racing.app.agent import EventAction, EventPolicy, RaceEngineerAgent
from racing.app.agent.audio import (
    AudioFormat,
    AudioInputStream,
    AudioIO,
    CalloutLibrary,
    KeyboardBackend,
    MemoryAudioOutputStream,
    PushToTalk,
    key_name_to_vk,
)
from racing.app.agent.audio.callouts import FIXED_CALLOUT_EVENT_TYPES
from racing.app.agent.voice import (
    FakeVoiceBackend,
    GeminiLiveBackend,
    ScriptedTurn,
    Turn,
    WebSocketTransport,
    synthesize_tone_pcm,
)
from racing.app.agent.voice.realtime.transport import redact_ws_url
from racing.app.harness import LocalHarness
from racing.app.harness.records import EventRecord
from racing.app.main import main as app_cli
from racing.common.canonical import Provenance
from racing.common.config import PushToTalkConfig, RealtimeConfig
from racing.common.db import apply_migrations, connect_db
from racing.devtools.inspect_db import inspect_database
from racing.sampler.buffers.base import RawEvent
from racing.sampler.buffers.replay import RecordingWriter
from racing.sampler.decoders.maps.f1 import F1_25_SPEC
from tests.support.f1_packets import F1_25_PACKETS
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


class _SlowProactiveBackend(FakeVoiceBackend):
    """FakeVoiceBackend variant whose proactive LLM turns stream across slow chunks for barge-in tests."""

    async def event_turn(self, event: EventRecord, *, respond: bool) -> Turn | None:
        if not respond:
            self.pending_context.append(event)
            return None

        self._cancelled = False
        self._cancel_evt = asyncio.Event()
        total_pcm = synthesize_tone_pcm(120, sample_rate_hz=self._sample_rate_hz, freq_hz=660.0)
        played_pcm, was_cancelled = await self._stream_pcm(
            total_pcm,
            chunk_count=6,
            chunk_delay_s=0.03,
        )
        turn = Turn(
            text_in=f"[event:{event.type}]",
            text_out=f"Event {event.type}: {event.payload}",
            audio_out=played_pcm,
            cancelled=was_cancelled,
        )
        self.history.append(turn)
        self._cancel_evt = None
        return turn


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


def _event(
    event_type: str,
    *,
    priority: int = 2,
    lap: int = 5,
    created_at: float = 100.0,
    valid_until: float | None = 130.0,
    dedupe_key: str | None = None,
    payload: dict[str, object] | None = None,
    critical: bool = False,
) -> EventRecord:
    return EventRecord(
        id=None,
        session_id=1,
        type=event_type,
        priority=priority,
        lap=lap,
        created_at=created_at,
        valid_until=valid_until,
        dedupe_key=dedupe_key,
        payload=dict(payload or {}),
        critical=critical,
    )


def _seed_v4_race_db(db_path: Path, *, now_s: float = 100.0) -> int:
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
            "weather.weather_condition": Provenance.NATIVE.value,
        }
        cur = conn.execute(
            "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
            "VALUES ('v4-race-1', 'f1', 'Suzuka', 'race', ?, ?)",
            (now_s - 50.0, json.dumps(caps)),
        )
        sid = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (?, ?, ?, ?, 1)",
            (
                sid,
                "session",
                json.dumps(
                    {
                        "game_id": "f1",
                        "session_uid": "v4-race-1",
                        "session_type": "race",
                        "track_name": "Suzuka",
                        "total_laps": 53,
                        "track_length_m": 5807.0,
                    }
                ),
                now_s,
            ),
        )
        conn.execute(
            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (?, ?, ?, ?, 1)",
            (
                sid,
                "own_car",
                json.dumps({"position": 3, "current_lap": 14, "speed_kph": 288.0, "gear": 7}),
                now_s,
            ),
        )
        conn.execute(
            "INSERT INTO heartbeat (id, updated_at, game_id, status) VALUES (1, ?, 'f1', 'running')",
            (now_s,),
        )
        conn.commit()
        return sid
    finally:
        conn.close()


def _insert_event(
    db_path: Path,
    sid: int,
    *,
    event_type: str,
    priority: int,
    lap: int,
    created_at: float,
    valid_until: float | None,
    payload: dict[str, object],
    critical: bool = False,
    dedupe_key: str | None = None,
) -> None:
    conn = connect_db(db_path)
    try:
        conn.execute(
            "INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, dedupe_key, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                event_type,
                priority,
                lap,
                created_at,
                valid_until,
                dedupe_key,
                json.dumps(payload),
            ),
        )
        conn.commit()
    finally:
        conn.close()


class EventPolicyTests(unittest.TestCase):
    def test_action_routing_matches_callout_policy(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock, burst_max_spoken=20, per_type_cooldown_s=0.0)

        for ev_type in sorted(FIXED_CALLOUT_EVENT_TYPES):
            clock.advance(15.0)
            dec = policy.decide(_event(ev_type, created_at=clock.now, valid_until=clock.now + 20.0))
            self.assertEqual(dec.action, EventAction.SPEAK_FIXED, msg=ev_type)
            self.assertFalse(dec.also_inject_context, msg=ev_type)

        for ev_type in (
            "race_finished",
            "penalty_issued",
            "tyre_wear_warning",
            "weather_change",
            "drs_state_changed",
        ):
            clock.advance(15.0)
            dec = policy.decide(_event(ev_type, created_at=clock.now, valid_until=clock.now + 20.0))
            self.assertEqual(dec.action, EventAction.INJECT_AND_RESPOND, msg=ev_type)
            self.assertFalse(dec.also_inject_context, msg=ev_type)

        clock.advance(15.0)
        self.assertEqual(
            policy.decide(_event("flashback", created_at=clock.now, valid_until=clock.now + 20.0)).action,
            EventAction.INJECT_SILENT,
        )
        clock.advance(15.0)
        self.assertEqual(
            policy.decide(_event("custom_debug_event", created_at=clock.now, valid_until=clock.now + 20.0)).action,
            EventAction.INJECT_SILENT,
        )

    def test_penalty_issued_drops_non_player_and_speaks_player(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        ai_pen = _event("penalty_issued", payload={"vehicle_index": 4, "is_player": False})
        d_ai = policy.decide(ai_pen)
        self.assertEqual(d_ai.action, EventAction.DROP)
        self.assertEqual(d_ai.reason, "non_player_penalty")

        player_pen = _event("penalty_issued", payload={"vehicle_index": 0, "is_player": True, "time_s": 5})
        self.assertEqual(policy.decide(player_pen).action, EventAction.INJECT_AND_RESPOND)

        # Generic/non-F1 penalties without is_player still announce
        clock.advance(15.0)
        generic_pen = _event("penalty_issued", payload={"penalty": "drive_through"})
        self.assertEqual(policy.decide(generic_pen).action, EventAction.INJECT_AND_RESPOND)

    def test_lap_completed_policy_speaks_normally_and_silences_final_lap(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        pb_lap = _event(
            "lap_completed",
            lap=2,
            dedupe_key="lap_completed:2",
            payload={
                "lap_number": 2,
                "lap_time_ms": 83500,
                "is_personal_best": True,
                "delta_to_prev_ms": -600,
            },
        )
        d_pb = policy.decide(pb_lap)
        self.assertEqual(d_pb.action, EventAction.INJECT_AND_RESPOND)

        clock.advance(10.0)
        routine_lap = _event(
            "lap_completed",
            lap=2,
            dedupe_key="lap_completed:2_routine",
            payload={
                "lap_number": 2,
                "lap_time_ms": 84100,
                "is_personal_best": False,
                "delta_to_prev_ms": 600,
            },
        )
        d_routine = policy.decide(routine_lap)
        self.assertEqual(d_routine.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_routine.reason, "routine_lap")

        final_flag_lap = _event(
            "lap_completed",
            lap=3,
            dedupe_key="lap_completed:3",
            payload={
                "lap_number": 3,
                "lap_time_ms": 82100,
                "is_personal_best": True,
                "delta_to_prev_ms": -1400,
                "is_final_lap": True,
            },
        )
        d_final = policy.decide(final_flag_lap)
        self.assertEqual(d_final.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_final.reason, "final_lap_silent")

        # After race_finished has been seen, even a lap_completed without is_final_lap stays silent
        clock.advance(10.0)
        fin = _event("race_finished", lap=4, dedupe_key="native:CHQF")
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        lap_after_chqf = _event(
            "lap_completed",
            lap=4,
            dedupe_key="lap_completed:4",
            payload={"lap_number": 4, "lap_time_ms": 82900, "is_valid": False},
        )
        d_after = policy.decide(lap_after_chqf)
        self.assertEqual(d_after.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_after.reason, "final_lap_silent")

        policy.reset()
        clock.advance(10.0)
        lap_next_session = _event(
            "lap_completed",
            lap=1,
            dedupe_key="lap_completed:1",
            payload={"lap_number": 1, "lap_time_ms": 85000, "is_valid": False},
        )
        self.assertEqual(policy.decide(lap_next_session).action, EventAction.INJECT_AND_RESPOND)

    def test_position_changed_policy_speaks_normally_and_silences_after_finish(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        pos_ev = _event(
            "position_changed",
            lap=4,
            dedupe_key="pos:5->3:4",
            payload={"previous_position": 5, "new_position": 3, "delta": 2},
        )
        self.assertEqual(policy.decide(pos_ev).action, EventAction.INJECT_AND_RESPOND)

        clock.advance(10.0)
        fin = _event("race_finished", lap=5, dedupe_key="native:CHQF")
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        pos_after = _event(
            "position_changed",
            lap=5,
            dedupe_key="pos:3->4:5",
            payload={"previous_position": 3, "new_position": 4, "delta": -1},
        )
        d_after = policy.decide(pos_after)
        self.assertEqual(d_after.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_after.reason, "post_finish_silent")

    def test_pit_events_policy_and_post_pit_position_dedup(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        # pit_entry is silent context only (driver knows they are boxing)
        pit_in = _event(
            "pit_entry",
            lap=10,
            created_at=clock.now,
            valid_until=clock.now + 25.0,
            dedupe_key="pit_entry:1:10",
            payload={"lap": 10, "position": 4},
        )
        d_pit_in = policy.decide(pit_in)
        self.assertEqual(d_pit_in.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_pit_in.reason, "silent_event_type")

        # pit_exit speaks proactively too (20s later)
        clock.advance(20.0)
        pit_out = _event(
            "pit_exit",
            lap=11,
            created_at=clock.now,
            valid_until=clock.now + 30.0,
            dedupe_key="pit_exit:1:11",
            payload={"lap": 11, "position": 8},
        )
        self.assertEqual(policy.decide(pit_out).action, EventAction.INJECT_AND_RESPOND)

        # after_pit_stop=True position_changed within 10s of pit_exit is suppressed cleanly to INJECT_SILENT
        clock.advance(2.0)
        pos_after_pit = _event(
            "position_changed",
            lap=11,
            created_at=clock.now,
            valid_until=clock.now + 20.0,
            dedupe_key="pos:4->8:11",
            payload={"previous_position": 4, "new_position": 8, "delta": -4, "after_pit_stop": True},
        )
        d_suppressed = policy.decide(pos_after_pit)
        self.assertEqual(d_suppressed.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_suppressed.reason, "covered_by_pit_exit")

        # Normal non-pit position change still speaks
        clock.advance(1.0)
        pos_normal = _event(
            "position_changed",
            lap=11,
            created_at=clock.now,
            valid_until=clock.now + 20.0,
            dedupe_key="pos:8->7:11",
            payload={"previous_position": 8, "new_position": 7, "delta": 1, "after_pit_stop": False},
        )
        self.assertEqual(policy.decide(pos_normal).action, EventAction.INJECT_AND_RESPOND)

        # after_pit_stop=True without a prior recent pit_exit (e.g., pit_exit unsubscribed/reset) still speaks
        policy.reset()
        clock.advance(15.0)
        pos_pit_unsub = _event(
            "position_changed",
            lap=15,
            created_at=clock.now,
            valid_until=clock.now + 20.0,
            dedupe_key="pos:7->10:15",
            payload={"previous_position": 7, "new_position": 10, "delta": -3, "after_pit_stop": True},
        )
        self.assertEqual(policy.decide(pos_pit_unsub).action, EventAction.INJECT_AND_RESPOND)

        # After race_finished, pit_entry and pit_exit become INJECT_SILENT
        clock.advance(10.0)
        fin = _event(
            "race_finished",
            lap=20,
            created_at=clock.now,
            valid_until=clock.now + 60.0,
            dedupe_key="native:CHQF",
        )
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        pit_post = _event(
            "pit_exit",
            lap=20,
            created_at=clock.now,
            valid_until=clock.now + 30.0,
            dedupe_key="pit_exit:2:20",
            payload={"lap": 20},
        )
        d_post = policy.decide(pit_post)
        self.assertEqual(d_post.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_post.reason, "post_finish_silent")

    def test_position_flashback_revert_throttle_and_dedupe_clearing(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(
            clock=clock,
            per_type_cooldown_s=6.0,
            burst_window_s=8.0,
            burst_max_spoken=2,
        )

        # 1. Position P10 -> P9 speaks and records _last_announced_position = 9
        ev1 = _event(
            "position_changed",
            lap=2,
            dedupe_key="pos:10->9:2",
            payload={"previous_position": 10, "new_position": 9, "delta": 1},
        )
        self.assertEqual(policy.decide(ev1).action, EventAction.INJECT_AND_RESPOND)

        # 2. Throttled position_changed during cooldown becomes INJECT_SILENT ("cooldown_silent"), not DROP
        clock.advance(2.0)
        ev_cool = _event(
            "position_changed",
            lap=2,
            dedupe_key="pos:9->8:2",
            payload={"previous_position": 9, "new_position": 8, "delta": 1},
        )
        d_cool = policy.decide(ev_cool)
        self.assertEqual(d_cool.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_cool.reason, "cooldown_silent")
        self.assertEqual(policy.dropped_throttled, 1)

        # 3. Reverting back to P9 (last announced position) -> INJECT_SILENT ("position_reverted")
        clock.advance(10.0)
        ev_rev = _event(
            "position_changed",
            lap=2,
            dedupe_key="pos:8->9:2",
            payload={"previous_position": 8, "new_position": 9, "delta": -1},
        )
        d_rev = policy.decide(ev_rev)
        self.assertEqual(d_rev.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_rev.reason, "position_reverted")

        # 4. after_flashback=True -> INJECT_SILENT ("flashback_correction")
        clock.advance(10.0)
        ev_fb_pos = _event(
            "position_changed",
            lap=2,
            dedupe_key="pos:9->7:2",
            payload={"previous_position": 9, "new_position": 7, "delta": 2, "after_flashback": True},
        )
        d_fb_pos = policy.decide(ev_fb_pos)
        self.assertEqual(d_fb_pos.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_fb_pos.reason, "flashback_correction")

        # 5. Lap event followed by flashback clears lap dedupe key so re-driving the lap speaks again
        clock.advance(10.0)
        lap_ev = _event(
            "lap_completed",
            lap=3,
            created_at=clock.now,
            valid_until=clock.now + 30.0,
            dedupe_key="lap_completed:3",
            payload={
                "lap_number": 3,
                "lap_time_ms": 82000,
                "is_personal_best": True,
                "delta_to_prev_ms": -500,
            },
        )
        self.assertEqual(policy.decide(lap_ev).action, EventAction.INJECT_AND_RESPOND)
        clock.advance(1.0)
        self.assertEqual(policy.decide(lap_ev).reason, "duplicate")

        fb_ev = _event(
            "flashback",
            lap=3,
            created_at=clock.now,
            valid_until=clock.now + 30.0,
            dedupe_key="flashback:200.000",
            payload={"from_game_time_s": 210.0, "to_game_time_s": 200.0},
        )
        self.assertEqual(policy.decide(fb_ev).action, EventAction.INJECT_SILENT)
        clock.advance(10.0)
        self.assertEqual(policy.decide(lap_ev).action, EventAction.INJECT_AND_RESPOND)

        # 6. Burst-throttled lap_completed becomes INJECT_SILENT ("burst_silent"), not DROP
        clock.advance(8.5)
        self.assertEqual(
            policy.decide(
                _event(
                    "penalty_issued",
                    created_at=clock.now,
                    valid_until=clock.now + 30.0,
                    dedupe_key="pen:b1",
                    payload={"seconds": 5},
                )
            ).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.5)
        self.assertEqual(
            policy.decide(
                _event(
                    "drs_state_changed",
                    created_at=clock.now,
                    valid_until=clock.now + 30.0,
                    dedupe_key="drs:b1",
                    payload={"enabled": True},
                )
            ).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.5)
        d_burst_lap = policy.decide(
            _event(
                "lap_completed",
                lap=4,
                created_at=clock.now,
                valid_until=clock.now + 30.0,
                dedupe_key="lap_completed:4",
                payload={
                    "lap_number": 4,
                    "lap_time_ms": 81500,
                    "is_personal_best": True,
                    "delta_to_prev_ms": -500,
                },
            )
        )
        self.assertEqual(d_burst_lap.action, EventAction.INJECT_SILENT)
        self.assertEqual(d_burst_lap.reason, "burst_silent")

    def test_f1_pena_decoder_tags_is_player_without_dropping_ai_penalties(self) -> None:
        details = bytes([0, 41, 4, 255, 5, 9, 0])  # vehicle_index=4
        raw_ai = RawEvent(
            channel="f1.event",
            data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=0),
            timestamp_s=10.0,
            seq=1,
        )
        ev_ai = F1_25_SPEC.decode_event(raw_ai)
        self.assertIsNotNone(ev_ai)
        assert ev_ai is not None
        self.assertEqual(ev_ai.payload["vehicle_index"], 4)
        self.assertIs(ev_ai.payload["is_player"], False)

        raw_player = RawEvent(
            channel="f1.event",
            data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=4),
            timestamp_s=11.0,
            seq=2,
        )
        ev_player = F1_25_SPEC.decode_event(raw_player)
        self.assertIsNotNone(ev_player)
        assert ev_player is not None
        self.assertIs(ev_player.payload["is_player"], True)

    def test_f1_pena_warning_is_not_reported_as_time_penalty(self) -> None:
        from racing.app.agent.voice.events import format_proactive_event_prompt

        # Warning (5) for corner cutting gained time (7); time byte = 5 s gained, not a penalty.
        details = bytes([5, 7, 0, 255, 5, 3, 255])
        ev = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=0),
                timestamp_s=10.0,
                seq=1,
            )
        )
        assert ev is not None
        self.assertEqual(ev.payload["penalty"], "warning")
        self.assertEqual(ev.payload["infringement"], "corner_cutting_gained_time")
        self.assertEqual(ev.payload["category"], "warning")
        self.assertNotIn("penalty_seconds", ev.payload)
        self.assertNotIn("time_s", ev.payload)
        self.assertNotIn("other_vehicle_index", ev.payload)
        self.assertNotIn("places_gained", ev.payload)
        self.assertTrue(ev.payload["summary"].startswith("Warning (no time penalty)"))

        prompt = format_proactive_event_prompt(
            _event("penalty_issued", payload=dict(ev.payload)), harness=None  # type: ignore[arg-type]
        )
        self.assertIn("NO time penalty", prompt)
        self.assertIn("only a warning", prompt)

    def test_binding_penalty_is_never_throttled_but_warnings_are(self) -> None:
        clock = FakeClock(287.33)
        policy = EventPolicy(clock=clock)
        warning = _event(
            "penalty_issued", created_at=287.33, valid_until=None, dedupe_key="w", payload={"category": "warning", "is_player": True}
        )
        self.assertEqual(policy.decide(warning).action, EventAction.INJECT_AND_RESPOND)
        clock.advance(0.01)  # recorded F1 26: time penalty 10 ms after a warning
        penalty = _event(
            "penalty_issued",
            created_at=287.34,
            valid_until=None,
            dedupe_key="p",
            payload={"category": "penalty", "penalty_seconds": 3, "is_player": True},
        )
        self.assertEqual(policy.decide(penalty).action, EventAction.INJECT_AND_RESPOND)
        clock.advance(0.5)
        second_warning = _event(
            "penalty_issued", created_at=287.84, valid_until=None, dedupe_key="w2", payload={"category": "warning", "is_player": True}
        )
        self.assertEqual(policy.decide(second_warning).action, EventAction.DROP)

    def test_f1_drive_through_served_becomes_penalty_served(self) -> None:
        from racing.app.agent.voice.events import format_proactive_event_prompt
        from racing.sampler.sinks.events import _map_native_event

        ev = F1_25_SPEC.decode_event(
            RawEvent(channel="f1.event", data=F1_25_PACKETS.pack_event_packet("DTSV"), timestamp_s=292.36, seq=1)
        )
        assert ev is not None
        mapped = _map_native_event(ev, 1)
        assert mapped is not None
        self.assertEqual((mapped.event_type, mapped.payload["penalty"]), ("penalty_served", "drive_through"))
        self.assertEqual(
            EventPolicy(clock=FakeClock(292.36)).decide(_event("penalty_served", created_at=292.36, valid_until=None, payload=mapped.payload)).action,
            EventAction.INJECT_AND_RESPOND,
        )
        prompt = format_proactive_event_prompt(
            _event("penalty_served", payload=mapped.payload), harness=None  # type: ignore[arg-type]
        )
        self.assertIn("served the drive-through", prompt)
        ai = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("SGSV", details=bytes([4]) + bytes(4), player_car_index=0),
                timestamp_s=300.0,
                seq=2,
            )
        )
        assert ai is not None
        self.assertIsNone(_map_native_event(ai, 1))  # another car's stop-go

    def test_f1_pena_time_penalty_exposes_penalty_seconds(self) -> None:
        from racing.app.agent.voice.events import format_proactive_event_prompt

        details = bytes([4, 17, 0, 255, 5, 3, 255])  # 5 s time penalty, pit lane speeding
        ev = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet("PENA", details=details, player_car_index=0),
                timestamp_s=10.0,
                seq=1,
            )
        )
        assert ev is not None
        self.assertEqual(ev.payload["penalty_seconds"], 5)
        self.assertEqual(ev.payload["category"], "penalty")
        self.assertEqual(ev.payload["summary"], "5 second time penalty for pit lane speeding")
        prompt = format_proactive_event_prompt(
            _event("penalty_issued", payload=dict(ev.payload)), harness=None  # type: ignore[arg-type]
        )
        self.assertIn("This IS a 5 second time penalty", prompt)

        # Lap invalidation is neither a warning nor a penalty.
        inval = F1_25_SPEC.decode_event(
            RawEvent(
                channel="f1.event",
                data=F1_25_PACKETS.pack_event_packet(
                    "PENA", details=bytes([10, 26, 0, 255, 255, 3, 255]), player_car_index=0
                ),
                timestamp_s=11.0,
                seq=2,
            )
        )
        assert inval is not None
        self.assertEqual(inval.payload["category"], "lap_invalidated")
        self.assertNotIn("penalty_seconds", inval.payload)

    def test_expired_and_duplicate_events_dropped(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock, dedupe_window_s=10.0)

        expired = _event("penalty_issued", created_at=80.0, valid_until=99.0)
        d_exp = policy.decide(expired)
        self.assertEqual(d_exp.action, EventAction.DROP)
        self.assertEqual(d_exp.reason, "expired")

        ev1 = _event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5})
        self.assertEqual(policy.decide(ev1).action, EventAction.INJECT_AND_RESPOND)

        clock.advance(3.0)
        d_dup = policy.decide(_event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5}))
        self.assertEqual(d_dup.action, EventAction.DROP)
        self.assertEqual(d_dup.reason, "duplicate")

        # After dedupe window expires, the same key is allowed again
        clock.advance(8.5)
        self.assertEqual(
            policy.decide(_event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5})).action,
            EventAction.INJECT_AND_RESPOND,
        )
        self.assertEqual(policy.dropped_expired, 1)
        self.assertEqual(policy.dropped_duplicate, 1)

    def test_opening_lap_burst_throttling_preserves_mandatory_and_critical(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(
            clock=clock,
            dedupe_window_s=10.0,
            per_type_cooldown_s=6.0,
            burst_window_s=8.0,
            burst_max_spoken=2,
        )

        # Two non-critical spoken events fill the burst budget
        self.assertEqual(
            policy.decide(_event("penalty_issued", payload={"seconds": 5})).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.2)
        self.assertEqual(
            policy.decide(_event("drs_state_changed", payload={"enabled": True})).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.2)
        # Third non-critical spoken event within burst_window is throttled
        d_burst = policy.decide(_event("tyre_wear_warning", payload={"corner": "fl", "wear_pct": 72}))
        self.assertEqual(d_burst.action, EventAction.DROP)
        self.assertEqual(d_burst.reason, "burst_throttled")

        # Same type within cooldown also dropped once budget advances or under cooldown
        clock.advance(0.2)
        d_cool = policy.decide(_event("penalty_issued", payload={"seconds": 10}))
        self.assertEqual(d_cool.action, EventAction.DROP)
        self.assertEqual(d_cool.reason, "cooldown")

        # Mandatory & critical events MUST bypass non-critical burst throttling
        self.assertEqual(
            policy.decide(_event("yellow_flag", critical=True, payload={"sector": 1})).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(_event("red_flag", priority=1, critical=True)).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(_event("race_finished", priority=1, critical=True, payload={"position": 2})).action,
            EventAction.INJECT_AND_RESPOND,
        )

        # Paired clear: green_flag after yellow_flag bypasses cooldown and clears yellow_flag dedup
        clock.advance(0.2)
        self.assertEqual(
            policy.decide(_event("green_flag", critical=False)).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(_event("yellow_flag", critical=True, payload={"sector": 1})).action,
            EventAction.SPEAK_FIXED,
        )


class AgentV4EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_feed_policy_scheduler_backend_end_to_end(self) -> None:
        now_s = 200.0
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "v4_flow.db"
            sid = _seed_v4_race_db(db_path, now_s=now_s)
            callout_dir = tmp_path / "callouts"
            _write_wav(callout_dir / "yellow_flag.wav", sample_rate_hz=24000, duration_ms=40)

            _insert_event(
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
            _insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 20.0,
                payload={"rewound_to_lap": 14},
            )
            _insert_event(
                db_path,
                sid,
                event_type="penalty_issued",
                priority=2,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 20.0,
                payload={"penalty": "5s_time_penalty", "reason": "track_limits"},
            )
            _insert_event(
                db_path,
                sid,
                event_type="weather_change",
                priority=3,
                lap=14,
                created_at=now_s - 40.0,
                valid_until=now_s - 5.0,
                payload={"from": "dry", "to": "light_rain"},
            )

            in_stream = _FakeAudioInputStream()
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
                    _event("weather_change", created_at=now_s - 50.0, valid_until=now_s - 10.0)
                )
                self.assertEqual(stale_dec.action, EventAction.DROP)
                self.assertEqual(stale_dec.reason, "expired")
                self.assertEqual(agent.policy.dropped_expired, 1)

    async def test_driver_interruption_during_proactive_event_response(self) -> None:
        now_s = 300.0
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v4_barge_in.db"
            sid = _seed_v4_race_db(db_path, now_s=now_s)
            _insert_event(
                db_path,
                sid,
                event_type="penalty_issued",
                priority=2,
                lap=14,
                created_at=now_s,
                valid_until=now_s + 30.0,
                payload={"penalty": "track_limits_warning"},
            )

            kb = _FakeKeyboardBackend()
            in_stream = _FakeAudioInputStream()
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
                backend = _SlowProactiveBackend(
                    harness,
                    audio_io,
                    scripted_turns=[ScriptedTurn(reply="Copy driver.", audio_duration_ms=40)],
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
                        _event("weather_change", created_at=now_s, valid_until=now_s + 30.0)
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
            sid = _seed_v4_race_db(db_path, now_s=clock.now)
            _insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=clock.now - 10.0,
                valid_until=clock.now + 30.0,
                payload={"rewound_to_lap": 14},
            )

            transports: list[_FakeWebSocketTransport] = []

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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


class LoggingTests(unittest.IsolatedAsyncioTestCase):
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
            sid = _seed_v4_race_db(db_path, now_s=clock.now)
            _insert_event(
                db_path,
                sid,
                event_type="flashback",
                priority=3,
                lap=14,
                created_at=clock.now,
                valid_until=clock.now + 30.0,
                payload={"rewound_to_lap": 14},
            )

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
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


class ConversationPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_turns_persisted_with_session_lap_tools_and_pre_session_support(self) -> None:
        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "conv_persist.db"

            # 1. Pre-session radio check persists cleanly with nullable session_id
            with LocalHarness.from_db(db_path, clock=clock) as harness_empty:
                backend_empty = FakeVoiceBackend(
                    harness_empty,
                    AudioIO(input_stream=_FakeAudioInputStream(), output_stream=MemoryAudioOutputStream()),
                    scripted_turns=[ScriptedTurn(transcript="radio check", reply="Loud and clear.")],
                )
                async with RaceEngineerAgent(
                    harness=harness_empty,
                    backend=backend_empty,
                    audio_io=backend_empty._audio_io,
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
            sid = _seed_v4_race_db(db_path, now_s=clock.now)
            with LocalHarness.from_db(db_path, clock=clock) as harness:
                out_stream = MemoryAudioOutputStream()
                audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)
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
                        _event(
                            "yellow_flag",
                            critical=True,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={"sector": 2},
                        )
                    )
                    clock.advance(2.0)
                    await agent.on_event(
                        _event(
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
            _seed_v4_race_db(db_path, now_s=clock.now)

            transports: list[_FakeWebSocketTransport] = []

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                if "setup" in msg:
                    ws.push_incoming({"setupComplete": {}})

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream()
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    agent._record_turn(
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
            _seed_v4_race_db(db_path, now_s=clock.now)

            client_msgs: list[tuple[bool, str]] = []

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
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
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    # 1. Routine lap -> INJECT_SILENT (no turnComplete=true clientContent)
                    d_routine = await agent.handle_event(
                        _event(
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
                        _event(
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
                        _event(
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
            _seed_v4_race_db(db_path, now_s=clock.now)

            prompts_sent: list[str] = []

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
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
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=harness, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    turn = await agent.on_event(
                        _event(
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
            _seed_v4_race_db(db_path, now_s=clock.now)

            transports: list[_FakeWebSocketTransport] = []
            turn1_activity_ended = asyncio.Event()
            pcm_turn1 = synthesize_tone_pcm(40, sample_rate_hz=24000, freq_hz=440.0)
            pcm_turn2 = synthesize_tone_pcm(60, sample_rate_hz=24000, freq_hz=880.0)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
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

            def _make_transport() -> _FakeWebSocketTransport:
                ws = _FakeWebSocketTransport(on_send=_on_send)
                transports.append(ws)
                return ws

            out_stream = MemoryAudioOutputStream(AudioFormat(sample_rate_hz=24000, channels=1))
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)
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


class GamePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_game_specific_prompts_harness_detection_and_f1_26_event_framing(self) -> None:
        from racing.app.agent.prompt import DEFAULT_SYSTEM_PROMPT, build_system_prompt
        from racing.common.games import get_game_prompt

        self.assertEqual(build_system_prompt(), DEFAULT_SYSTEM_PROMPT)
        self.assertIsNone(get_game_prompt("unknown_sim"))

        p26 = build_system_prompt(game_id="f1_26")
        self.assertIn("Straight Mode", p26)
        self.assertIn("Overtake Mode", p26)
        self.assertIn("never say 'DRS'", p26)
        self.assertIn("NEVER tell the driver to pit to refuel", p26)
        self.assertIn("lift-and-coast", p26)

        p25 = build_system_prompt(game_id="f1_25")
        self.assertIn("traditional DRS", p25)
        self.assertIn("NEVER tell the driver to pit to refuel", p25)

        p_auto = build_system_prompt(game_id="f1")
        self.assertIn("Straight Mode", p_auto)
        self.assertIn("NEVER tell the driver to pit to refuel", p_auto)

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "game_prompt_26.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                with LocalHarness.from_db(conn, clock=clock) as empty_h:
                    self.assertIsNone(empty_h.active_game_id())

                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('u26', 'f1_26', 'Madrid', 'race', 490.0, '{}')"
                    )
            finally:
                conn.close()

            with LocalHarness.from_db(db_path, clock=clock) as h26:
                self.assertEqual(h26.active_game_id(), "f1_26")
                out_stream = MemoryAudioOutputStream()
                audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

                def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                    if "setup" in msg:
                        ws.push_incoming({"setupComplete": {}})

                backend = GeminiLiveBackend(
                    RealtimeConfig(
                        model="gemini-3.8-live",
                        voice="Orus",
                    ),
                    h26,
                    audio_io,
                    api_key="AIza-test",
                    ptt_enabled=True,
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                agent = RaceEngineerAgent(harness=h26, backend=backend, audio_io=audio_io, clock=clock)
                async with agent:
                    self.assertIn("Straight Mode", agent.system_prompt)
                    self.assertIn("Boost mode", agent.system_prompt)

                    pmen_prompt = backend._format_proactive_event_prompt(
                        _event(
                            "drs_state_changed",
                            lap=4,
                            created_at=clock.now,
                            valid_until=clock.now + 15.0,
                            payload={"enabled": False, "native_code": "partial_straight_mode_started", "reason": 2},
                        )
                    )
                    self.assertIn("Partial Straight Mode enabled", pmen_prompt)
                    self.assertIn("Straight Mode terminology", pmen_prompt)

                    oven_prompt = backend._format_proactive_event_prompt(
                        _event(
                            "drs_state_changed",
                            lap=4,
                            created_at=clock.now,
                            valid_until=clock.now + 15.0,
                            payload={"enabled": True, "native_code": "overtake_mode_enabled"},
                        )
                    )
                    self.assertIn("Overtake Mode enabled", oven_prompt)

    async def test_f1_26_non_2026_regulations_switches_prompt_and_hides_2026_ers_fields(self) -> None:
        from racing.common.canonical import OwnCarState, Provenance, SessionState

        clock = FakeClock(600.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "non_2026_regs.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.ers_store_energy_j": Provenance.NATIVE.value,
                    }
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('u26-25car', 'f1_26', 'Monza', 'race', 590.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 599.0, 'f1_26', 'running')"
                    )
                    own26 = OwnCarState(
                        position=3,
                        current_lap=4,
                        ers_deploy_mode="boost",
                        ers_store_energy_j=3_000_000.0,
                        ers_max_store_energy_j=4_000_000.0,
                        ers_harvest_limit_per_lap_j=8_500_000.0,
                        overtake_available=True,
                        overtake_active=False,
                        regulations_2026=True,
                    )
                    conn.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                        "VALUES (1, 'own_car', ?, 599.0, 1)",
                        (json.dumps(own26.to_dict()),),
                    )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    self.assertEqual(h.active_game_id(), "f1_26")

                    out_stream = MemoryAudioOutputStream()
                    audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

                    def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                        if "setup" in msg:
                            ws.push_incoming({"setupComplete": {}})

                    backend = GeminiLiveBackend(
                        RealtimeConfig(
                            model="gemini-3.8-live",
                            voice="Orus",
                        ),
                        h,
                        audio_io,
                        api_key="AIza-test",
                        ptt_enabled=True,
                        transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                        clock=clock,
                    )
                    agent = RaceEngineerAgent(harness=h, backend=backend, audio_io=audio_io, clock=clock)
                    async with agent:
                        self.assertIn("Straight Mode", agent.system_prompt)
                        self.assertIn("never say 'DRS'", agent.system_prompt)

                        own25 = OwnCarState(
                            position=3,
                            current_lap=4,
                            ers_deploy_mode="overtake",
                            ers_store_energy_j=3_000_000.0,
                            ers_max_store_energy_j=4_000_000.0,
                            ers_harvest_limit_per_lap_j=None,
                            overtake_available=None,
                            overtake_active=None,
                            regulations_2026=False,
                        )
                        with conn:
                            conn.execute(
                                "UPDATE current_state SET payload = ?, updated_at = ?, seq = 2 "
                                "WHERE session_id = 1 AND domain = 'own_car'",
                                (json.dumps(own25.to_dict()), clock.now),
                            )
                            session25 = SessionState(game_id="f1_26", session_uid="u26", ruleset="f1_25")
                            conn.execute(
                                "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                                "VALUES (1, 'session', ?, ?, 2)",
                                (json.dumps(session25.to_dict()), clock.now),
                            )

                        self.assertEqual(h.active_game_id(), "f1_25")
                        await agent._sync_game_prompt()
                        self.assertIn("traditional DRS", agent.system_prompt)
                        self.assertNotIn("never say 'DRS'", agent.system_prompt)

                        ers_res = h.call("get_ers_status", {})
                        self.assertTrue(ers_res.available)
                        assert ers_res.data is not None
                        self.assertEqual(ers_res.data["deploy_mode"], "overtake")
                        self.assertNotIn("overtake_available", ers_res.data)
                        self.assertNotIn("overtake_active", ers_res.data)
                        self.assertNotIn("harvest_limit_per_lap_mj", ers_res.data)
            finally:
                conn.close()

    async def test_pit_entry_and_exit_proactive_prompt_includes_tyres_position_strategy(self) -> None:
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

        clock = FakeClock(700.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pit_prompts.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.current_lap": Provenance.NATIVE.value,
                        "own_car.position": Provenance.NATIVE.value,
                        "own_car.in_pits": Provenance.NATIVE.value,
                        "tyres.compound": Provenance.NATIVE.value,
                        "tyres.fl.wear_pct": Provenance.NATIVE.value,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
                        "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
                        "standings.entries": Provenance.NATIVE.value,
                    }
                )
                sess_state = SessionState(
                    game_id="f1_25",
                    session_uid="pit-prompt-1",
                    session_type=SessionType.RACE,
                    track_name="Silverstone",
                    total_laps=20,
                    track_length_m=5891.0,
                )
                own_state = OwnCarState(
                    position=8,
                    current_lap=11,
                    in_pits=False,
                    wing_damage_fl_pct=0.0,
                    wing_damage_fr_pct=0.0,
                )
                tyre_state = TyresState(
                    compound="hard",
                    visual_compound="hard",
                    age_laps=0,
                    fl=TyreCorner(wear_pct=0.5),
                    fr=TyreCorner(wear_pct=0.4),
                    rl=TyreCorner(wear_pct=0.2),
                    rr=TyreCorner(wear_pct=0.2),
                )
                fuel_state = FuelState(fuel_in_tank_kg=18.0, fuel_remaining_laps=10.2)
                standings = StandingsState(
                    player_car_index=0,
                    entries=[
                        DriverStanding(
                            car_index=1,
                            driver_name="Hamilton",
                            position=7,
                            current_lap=11,
                            gap_to_car_ahead_s=1.5,
                            gap_to_leader_s=12.0,
                        ),
                        DriverStanding(
                            car_index=0,
                            driver_name="Player",
                            position=8,
                            current_lap=11,
                            gap_to_car_ahead_s=2.1,
                            gap_to_leader_s=14.1,
                            pit_stops=1,
                        ),
                        DriverStanding(
                            car_index=2,
                            driver_name="Norris",
                            position=9,
                            current_lap=11,
                            gap_to_car_ahead_s=1.4,
                            gap_to_leader_s=15.5,
                        ),
                    ],
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('pit-prompt-1', 'f1_25', 'Silverstone', 'race', 650.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 699.0, 'f1_25', 'running')"
                    )
                    for dom, obj in (
                        ("session", sess_state),
                        ("own_car", own_state),
                        ("tyres", tyre_state),
                        ("fuel", fuel_state),
                        ("standings", standings),
                    ):
                        conn.execute(
                            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                            "VALUES (1, ?, ?, 699.0, 1)",
                            (dom, json.dumps(obj.to_dict())),
                        )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    out_stream = MemoryAudioOutputStream()
                    audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

                    def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
                        if "setup" in msg:
                            ws.push_incoming({"setupComplete": {}})

                    backend = GeminiLiveBackend(
                        RealtimeConfig(
                            model="gemini-3.8-live",
                            voice="Orus",
                        ),
                        h,
                        audio_io,
                        api_key="AIza-test",
                        ptt_enabled=True,
                        transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                        clock=clock,
                    )
                    entry_prompt = backend._format_proactive_event_prompt(
                        _event(
                            "pit_entry",
                            lap=10,
                            created_at=clock.now,
                            valid_until=clock.now + 25.0,
                            payload={"lap": 10, "position": 5, "laps_remaining": 10},
                        )
                    )
                    self.assertIn("[PROACTIVE RADIO CALL", entry_prompt)
                    self.assertIn("entered the pit lane", entry_prompt)
                    self.assertIn('"laps_remaining":9', entry_prompt)
                    self.assertIn('"Hamilton"', entry_prompt)
                    self.assertIn('"pit_stops":1', entry_prompt)

                    exit_prompt = backend._format_proactive_event_prompt(
                        _event(
                            "pit_exit",
                            lap=11,
                            created_at=clock.now,
                            valid_until=clock.now + 30.0,
                            payload={
                                "lap": 11,
                                "position": 8,
                                "position_before_pit": 5,
                                "position_delta": -3,
                                "previous_compound": "medium",
                                "tyre_changed": True,
                                "tyres": {"compound": "hard", "age_laps": 0},
                            },
                        )
                    )
                    self.assertIn("[PROACTIVE RADIO CALL", exit_prompt)
                    self.assertIn("exited the pit lane", exit_prompt)
                    self.assertIn("fitted tyres", exit_prompt)
                    self.assertIn("rejoin position", exit_prompt)
                    self.assertIn("remaining race strategy", exit_prompt)
                    self.assertIn('"compound":"hard"', exit_prompt)
                    self.assertIn('"Hamilton"', exit_prompt)
                    self.assertIn('"Norris"', exit_prompt)
                    self.assertIn('"fuel_remaining_laps":10.2', exit_prompt)
            finally:
                conn.close()

    async def test_f1_low_fuel_context_and_proactive_prompt_never_suggests_refuel(self) -> None:
        from racing.app.agent.voice.events import compact_pit_context, format_proactive_event_prompt
        from racing.common.canonical import FuelState, OwnCarState, Provenance, SessionState, SessionType

        clock = FakeClock(750.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "f1_low_fuel.db"
            conn = connect_db(db_path)
            apply_migrations(conn)
            try:
                caps = json.dumps(
                    {
                        "session.session_type": Provenance.NATIVE.value,
                        "own_car.current_lap": Provenance.NATIVE.value,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE.value,
                        "fuel.fuel_remaining_laps": Provenance.NATIVE.value,
                    }
                )
                with conn:
                    conn.execute(
                        "INSERT INTO sessions (session_uid, game_id, track, session_type, started_at, capabilities) "
                        "VALUES ('f1-low-1', 'f1_26', 'Monza', 'race', 700.0, ?)",
                        (caps,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) "
                        "VALUES (1, 749.0, 'f1_26', 'running')"
                    )
                    sess_state = SessionState(
                        game_id="f1_26",
                        session_uid="f1-low-1",
                        session_type=SessionType.RACE,
                        track_name="Monza",
                        total_laps=20,
                        track_length_m=5793.0,
                    )
                    own_state = OwnCarState(position=4, current_lap=17, in_pits=False)
                    fuel_state = FuelState(
                        fuel_in_tank_kg=3.2,
                        fuel_remaining_laps=2.5,
                        fuel_margin_laps=-1.5,
                    )
                    for dom, obj in (
                        ("session", sess_state),
                        ("own_car", own_state),
                        ("fuel", fuel_state),
                    ):
                        conn.execute(
                            "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) "
                            "VALUES (1, ?, ?, 749.0, 1)",
                            (dom, json.dumps(obj.to_dict())),
                        )

                with LocalHarness.from_db(conn, clock=clock) as h:
                    pit_ctx = compact_pit_context(h)
                    assert pit_ctx is not None
                    self.assertNotIn("pit_needed_for_fuel", pit_ctx["strategy"])
                    self.assertIs(pit_ctx["strategy"]["refueling_allowed"], False)
                    self.assertIs(pit_ctx["strategy"]["fuel_saving_needed"], True)

                    low_fuel_prompt = format_proactive_event_prompt(
                        _event(
                            "low_fuel",
                            lap=17,
                            created_at=clock.now,
                            valid_until=clock.now + 20.0,
                            payload={"margin_laps": -1.5, "fuel_remaining_laps": 2.5},
                        ),
                        h,
                    )
                    self.assertIn("NEVER tell the driver to pit to refuel", low_fuel_prompt)
                    self.assertIn("lift-and-coast", low_fuel_prompt)
                    self.assertIn('"refueling_allowed":false', low_fuel_prompt)
                    self.assertIn('"fuel_saving_needed":true', low_fuel_prompt)
            finally:
                conn.close()


class GeminiToolFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_intermediate_turn_complete_waits_for_spoken_tool_followup(self) -> None:
        import base64

        clock = FakeClock(500.0)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gemini_followup.db"
            _seed_v4_race_db(db_path, now_s=clock.now)
            pcm_out = synthesize_tone_pcm(60, sample_rate_hz=24000, freq_hz=520.0)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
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
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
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
            _seed_v4_race_db(db_path, now_s=clock.now)

            def _on_send(msg: dict[str, object], ws: _FakeWebSocketTransport) -> None:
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
            audio_io = AudioIO(input_stream=_FakeAudioInputStream(), output_stream=out_stream)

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
                    transport_factory=lambda: _FakeWebSocketTransport(on_send=_on_send),
                    clock=clock,
                )
                backend._tool_followup_timeout_s = 0.05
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
            _seed_v4_race_db(db_path, now_s=clock.now)
            harness = LocalHarness.from_db(db_path, clock=clock)
            try:
                audio_io = AudioIO(
                    input_stream=_FakeAudioInputStream(),
                    output_stream=MemoryAudioOutputStream(),
                )
                backend = _SlowProactiveBackend(harness, audio_io)
                agent = RaceEngineerAgent(
                    harness=harness,
                    backend=backend,
                    audio_io=audio_io,
                    clock=clock,
                )
                async with agent:
                    ev1 = _event(
                        "penalty_issued",
                        lap=4,
                        created_at=clock.now,
                        valid_until=clock.now + 30.0,
                        dedupe_key="pen:1",
                        payload={"seconds": 5, "is_player": True},
                    )
                    ev2 = _event(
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

                    fb = _event(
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


if __name__ == "__main__":
    unittest.main()
