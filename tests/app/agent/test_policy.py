"""EventPolicy: routing, silencing, dedupe and throttling of events."""

from __future__ import annotations

import unittest

from racing.app.agent import EventAction, EventPolicy
from racing.app.agent.audio.callouts import FIXED_CALLOUT_EVENT_TYPES
from racing.app.agent.voice.events import format_proactive_event_prompt
from racing.sampler.buffers.base import RawEvent
from racing.sampler.games.f1.auto import F1_25_SPEC
from tests.support.events import fresh_event
from tests.support.f1_packets import F1_25_PACKETS
from tests.support.fakes import FakeClock


class EventPolicyTests(unittest.TestCase):
    def test_action_routing_matches_callout_policy(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock, burst_max_spoken=20, per_type_cooldown_s=0.0)

        for ev_type in sorted(FIXED_CALLOUT_EVENT_TYPES):
            clock.advance(15.0)
            dec = policy.decide(fresh_event(ev_type, created_at=clock.now, valid_until=clock.now + 20.0))
            self.assertEqual(dec.action, EventAction.SPEAK_FIXED, msg=ev_type)

        for ev_type in (
            "race_finished",
            "penalty_issued",
            "tyre_wear_warning",
            "weather_change",
            "drs_state_changed",
        ):
            clock.advance(15.0)
            dec = policy.decide(fresh_event(ev_type, created_at=clock.now, valid_until=clock.now + 20.0))
            self.assertEqual(dec.action, EventAction.INJECT_AND_RESPOND, msg=ev_type)

        clock.advance(15.0)
        self.assertEqual(
            policy.decide(fresh_event("flashback", created_at=clock.now, valid_until=clock.now + 20.0)).action,
            EventAction.INJECT_SILENT,
        )
        clock.advance(15.0)
        self.assertEqual(
            policy.decide(fresh_event("custom_debug_event", created_at=clock.now, valid_until=clock.now + 20.0)).action,
            EventAction.INJECT_SILENT,
        )

    def test_penalty_issued_drops_non_player_and_speaks_player(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        ai_pen = fresh_event("penalty_issued", payload={"vehicle_index": 4, "is_player": False})
        d_ai = policy.decide(ai_pen)
        self.assertEqual(d_ai.action, EventAction.DROP)
        self.assertEqual(d_ai.reason, "non_player_penalty")

        player_pen = fresh_event("penalty_issued", payload={"vehicle_index": 0, "is_player": True, "time_s": 5})
        self.assertEqual(policy.decide(player_pen).action, EventAction.INJECT_AND_RESPOND)

        # Generic/non-F1 penalties without is_player still announce
        clock.advance(15.0)
        generic_pen = fresh_event("penalty_issued", payload={"penalty": "drive_through"})
        self.assertEqual(policy.decide(generic_pen).action, EventAction.INJECT_AND_RESPOND)

    def test_lap_completed_policy_speaks_normally_and_silences_final_lap(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        pb_lap = fresh_event(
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
        routine_lap = fresh_event(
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

        final_flag_lap = fresh_event(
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
        fin = fresh_event("race_finished", lap=4, dedupe_key="native:CHQF")
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        lap_after_chqf = fresh_event(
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
        lap_next_session = fresh_event(
            "lap_completed",
            lap=1,
            dedupe_key="lap_completed:1",
            payload={"lap_number": 1, "lap_time_ms": 85000, "is_valid": False},
        )
        self.assertEqual(policy.decide(lap_next_session).action, EventAction.INJECT_AND_RESPOND)

    def test_position_changed_policy_speaks_normally_and_silences_after_finish(self) -> None:
        clock = FakeClock(100.0)
        policy = EventPolicy(clock=clock)

        pos_ev = fresh_event(
            "position_changed",
            lap=4,
            dedupe_key="pos:5->3:4",
            payload={"previous_position": 5, "new_position": 3, "delta": 2},
        )
        self.assertEqual(policy.decide(pos_ev).action, EventAction.INJECT_AND_RESPOND)

        clock.advance(10.0)
        fin = fresh_event("race_finished", lap=5, dedupe_key="native:CHQF")
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        pos_after = fresh_event(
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
        pit_in = fresh_event(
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
        pit_out = fresh_event(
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
        pos_after_pit = fresh_event(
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
        pos_normal = fresh_event(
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
        pos_pit_unsub = fresh_event(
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
        fin = fresh_event(
            "race_finished",
            lap=20,
            created_at=clock.now,
            valid_until=clock.now + 60.0,
            dedupe_key="native:CHQF",
        )
        self.assertEqual(policy.decide(fin).action, EventAction.INJECT_AND_RESPOND)

        pit_post = fresh_event(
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
        ev1 = fresh_event(
            "position_changed",
            lap=2,
            dedupe_key="pos:10->9:2",
            payload={"previous_position": 10, "new_position": 9, "delta": 1},
        )
        self.assertEqual(policy.decide(ev1).action, EventAction.INJECT_AND_RESPOND)

        # 2. Throttled position_changed during cooldown becomes INJECT_SILENT ("cooldown_silent"), not DROP
        clock.advance(2.0)
        ev_cool = fresh_event(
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
        ev_rev = fresh_event(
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
        ev_fb_pos = fresh_event(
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
        lap_ev = fresh_event(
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

        fb_ev = fresh_event(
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
                fresh_event(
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
                fresh_event(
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
            fresh_event(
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

    def test_f1_pena_warning_is_not_reported_as_time_penalty(self) -> None:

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
            fresh_event("penalty_issued", payload=dict(ev.payload)), harness=None  # type: ignore[arg-type]
        )
        self.assertIn("NO time penalty", prompt)
        self.assertIn("only a warning", prompt)

    def test_binding_penalty_is_never_throttled_but_warnings_are(self) -> None:
        clock = FakeClock(287.33)
        policy = EventPolicy(clock=clock)
        warning = fresh_event(
            "penalty_issued", created_at=287.33, valid_until=None, dedupe_key="w", payload={"category": "warning", "is_player": True}
        )
        self.assertEqual(policy.decide(warning).action, EventAction.INJECT_AND_RESPOND)
        clock.advance(0.01)  # recorded F1 26: time penalty 10 ms after a warning
        penalty = fresh_event(
            "penalty_issued",
            created_at=287.34,
            valid_until=None,
            dedupe_key="p",
            payload={"category": "penalty", "penalty_seconds": 3, "is_player": True},
        )
        self.assertEqual(policy.decide(penalty).action, EventAction.INJECT_AND_RESPOND)
        clock.advance(0.5)
        second_warning = fresh_event(
            "penalty_issued", created_at=287.84, valid_until=None, dedupe_key="w2", payload={"category": "warning", "is_player": True}
        )
        self.assertEqual(policy.decide(second_warning).action, EventAction.DROP)

    def test_f1_drive_through_served_becomes_penalty_served(self) -> None:
        from racing.sampler.rules.native import map_native_event

        ev = F1_25_SPEC.decode_event(
            RawEvent(channel="f1.event", data=F1_25_PACKETS.pack_event_packet("DTSV"), timestamp_s=292.36, seq=1)
        )
        assert ev is not None
        mapped = map_native_event(ev, 1)
        assert mapped is not None
        self.assertEqual((mapped.event_type, mapped.payload["penalty"]), ("penalty_served", "drive_through"))
        self.assertEqual(
            EventPolicy(clock=FakeClock(292.36)).decide(fresh_event("penalty_served", created_at=292.36, valid_until=None, payload=mapped.payload)).action,
            EventAction.INJECT_AND_RESPOND,
        )
        prompt = format_proactive_event_prompt(
            fresh_event("penalty_served", payload=mapped.payload), harness=None  # type: ignore[arg-type]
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
        self.assertIsNone(map_native_event(ai, 1))  # another car's stop-go

    def test_f1_pena_time_penalty_exposes_penalty_seconds(self) -> None:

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
            fresh_event("penalty_issued", payload=dict(ev.payload)), harness=None  # type: ignore[arg-type]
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

        expired = fresh_event("penalty_issued", created_at=80.0, valid_until=99.0)
        d_exp = policy.decide(expired)
        self.assertEqual(d_exp.action, EventAction.DROP)
        self.assertEqual(d_exp.reason, "expired")

        ev1 = fresh_event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5})
        self.assertEqual(policy.decide(ev1).action, EventAction.INJECT_AND_RESPOND)

        clock.advance(3.0)
        d_dup = policy.decide(fresh_event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5}))
        self.assertEqual(d_dup.action, EventAction.DROP)
        self.assertEqual(d_dup.reason, "duplicate")

        # After dedupe window expires, the same key is allowed again
        clock.advance(8.5)
        self.assertEqual(
            policy.decide(fresh_event("penalty_issued", dedupe_key="pen-1", payload={"seconds": 5})).action,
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
            policy.decide(fresh_event("penalty_issued", payload={"seconds": 5})).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.2)
        self.assertEqual(
            policy.decide(fresh_event("drs_state_changed", payload={"enabled": True})).action,
            EventAction.INJECT_AND_RESPOND,
        )
        clock.advance(0.2)
        # Third non-critical spoken event within burst_window is throttled
        d_burst = policy.decide(fresh_event("tyre_wear_warning", payload={"corner": "fl", "wear_pct": 72}))
        self.assertEqual(d_burst.action, EventAction.DROP)
        self.assertEqual(d_burst.reason, "burst_throttled")

        # Same type within cooldown also dropped once budget advances or under cooldown
        clock.advance(0.2)
        d_cool = policy.decide(fresh_event("penalty_issued", payload={"seconds": 10}))
        self.assertEqual(d_cool.action, EventAction.DROP)
        self.assertEqual(d_cool.reason, "cooldown")

        # Mandatory & critical events MUST bypass non-critical burst throttling
        self.assertEqual(
            policy.decide(fresh_event("yellow_flag", critical=True, payload={"sector": 1})).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(fresh_event("red_flag", priority=1, critical=True)).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(fresh_event("race_finished", priority=1, critical=True, payload={"position": 2})).action,
            EventAction.INJECT_AND_RESPOND,
        )

        # Paired clear: green_flag after yellow_flag bypasses cooldown and clears yellow_flag dedup
        clock.advance(0.2)
        self.assertEqual(
            policy.decide(fresh_event("green_flag", critical=False)).action,
            EventAction.SPEAK_FIXED,
        )
        self.assertEqual(
            policy.decide(fresh_event("yellow_flag", critical=True, payload={"sector": 1})).action,
            EventAction.SPEAK_FIXED,
        )
