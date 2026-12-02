"""FlagRule: debouncing, all-clears, the start, safety cars, blue and black flags."""

from __future__ import annotations

import unittest

from racing.common.canonical import (
    CanonicalFrame,
    FlagsState,
    FlagType,
    OwnCarState,
    Provenance,
    SafetyCarStatus,
    SessionType,
)
from racing.sampler.buffers.base import RawEvent, RawSlot, RawSnapshot
from racing.sampler.context import ContextTracker
from racing.sampler.games.f1.auto import F1_25_SPEC
from racing.sampler.rules.flags import FlagRule
from tests.support.f1_packets import F1_25_PACKETS, sample_f1_packets


class FlagRuleTests(unittest.TestCase):
    def test_flag_rule_debouncing_and_paired_clear(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=2, clear_hold_s=0.0)
        tracker = ContextTracker()

        def make_frame(ts: float, seq: int, flag: int) -> object:
            pkts = sample_f1_packets(lap=2, fia_flag=flag)
            slots = {ch: RawSlot(ch, data, ts, seq + i) for i, (ch, data) in enumerate(pkts.items())}
            return decoder.decode(RawSnapshot(ts, slots))

        # Single yellow glitch -> NO event
        f1 = make_frame(1.0, 10, 3)
        self.assertEqual(rule.observe(f1, tracker.update(f1)), [])
        f2 = make_frame(1.1, 20, 0)
        self.assertEqual(rule.observe(f2, tracker.update(f2)), [])

        # Two consecutive yellow samples -> emits yellow_flag
        f3 = make_frame(1.2, 30, 3)
        self.assertEqual(rule.observe(f3, tracker.update(f3)), [])
        f4 = make_frame(1.3, 40, 3)
        ev_yellow = rule.observe(f4, tracker.update(f4))
        self.assertEqual([e.event_type for e in ev_yellow], ["yellow_flag"])

        # Two consecutive green samples -> emits green_flag and expires yellow_flag
        f5 = make_frame(2.0, 50, 1)
        self.assertEqual(rule.observe(f5, tracker.update(f5)), [])
        f6 = make_frame(2.1, 60, 1)
        ev_green = rule.observe(f6, tracker.update(f6))
        self.assertEqual([e.event_type for e in ev_green], ["green_flag"])
        self.assertEqual(ev_green[0].expire_types, ("yellow_flag",))

    def test_yellow_clears_only_after_hold_and_flicker_is_one_yellow(self) -> None:

        rule = FlagRule(debounce_samples=1, clear_hold_s=3.0)
        tracker = ContextTracker()

        def step(ts: float, flag: FlagType) -> list[str]:
            frame = CanonicalFrame(timestamp_s=ts, own_car=OwnCarState(current_lap=2), flags=FlagsState(flag=flag))
            return [e.event_type for e in rule.observe(frame, tracker.update(frame))]

        got: list[str] = []
        # ACC-style flicker while cars pass a stopped car: yellow, short green gaps, yellow again
        for ts, flag in [(243.8, FlagType.YELLOW), (252.6, FlagType.GREEN), (254.0, FlagType.GREEN),
                         (260.5, FlagType.YELLOW), (262.9, FlagType.GREEN), (264.0, FlagType.GREEN),
                         (266.7, FlagType.YELLOW)]:
            got += step(ts, flag)
        self.assertEqual(got, ["yellow_flag"])
        self.assertEqual(step(268.0, FlagType.GREEN), [])
        self.assertEqual(step(271.1, FlagType.GREEN), ["green_flag"])
        # Blue during an open yellow is announced but does not end the yellow
        self.assertEqual(step(275.0, FlagType.YELLOW), ["yellow_flag"])
        self.assertEqual(step(275.5, FlagType.BLUE), ["blue_flag"])
        self.assertEqual(step(276.0, FlagType.YELLOW), [])
        # Red is never held back behind a yellow
        step(280.0, FlagType.YELLOW)
        self.assertEqual(step(280.5, FlagType.RED), ["red_flag"])

    def test_f1_formation_yellow_is_not_a_hazard_and_lights_out_starts_the_race(self) -> None:

        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()
        seq = [0]

        def step(ts: float, *, events: tuple[str, ...] = (), **packet_kw):
            no_zones = packet_kw.get("marshal_zones") == []
            pkts = sample_f1_packets(lap=1, **packet_kw)
            if no_zones:  # the helper substitutes a default zone for an empty list
                pkts["f1.session"] = F1_25_PACKETS.pack_session_packet(
                    session_uid=999, track_id=11, session_type=15, total_laps=53, track_length_m=5793,
                    safety_car_status=packet_kw.get("safety_car", 0), marshal_zones=[], rain_chance_pct=0,
                )
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            raw_events = tuple(
                RawEvent("f1.event", F1_25_PACKETS.pack_event_packet(code), ts, seq[0] + 9) for code in events
            )
            frame = decoder.decode(RawSnapshot(ts, slots, raw_events))
            return frame, [e for e in rule.observe(frame, tracker.update(frame))]

        # Recorded F1 26 race: LGOT before the formation lap, player FIA flag yellow (3) through
        # the formation lap with all marshal zones green, then start lights and lights out.
        f, evs = step(26.35, events=("LGOT",), fia_flag=3, safety_car=0, marshal_zones=[])
        self.assertNotEqual(f.flags.flag, FlagType.YELLOW)  # no marshal zones yet
        self.assertEqual(evs, [])
        f, evs = step(27.43, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 1)])
        self.assertNotEqual(f.flags.flag, FlagType.YELLOW)
        self.assertEqual(evs, [])
        f, evs = step(120.0, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 3)])
        self.assertEqual(f.flags.flag, FlagType.YELLOW)  # a real hazard still comes through zones
        step(150.0, fia_flag=3, safety_car=3, marshal_zones=[(0.0, 1), (0.5, 1)])
        step(204.7, fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        _, evs = step(205.5, events=("STLG",), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        self.assertNotIn("green_flag", [e.event_type for e in evs])
        _, evs = step(210.66, events=("LGOT",), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        starts = [e for e in evs if e.event_type == "green_flag"]
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0].payload["race_start"])
        _, evs = step(260.0, events=("STLG", "LGOT"), fia_flag=0, safety_car=0, marshal_zones=[(0.0, 0)])
        self.assertNotIn("green_flag", [e.event_type for e in evs])  # only one race start

    def test_f1_safety_car_returning_event_latches_safety_car_ending(self) -> None:

        decoder = F1_25_SPEC.build_decoder()
        seq = [0]

        def step(ts: float, safety_car: int, scar: tuple[int, int] | None = None):
            pkts = sample_f1_packets(lap=5, safety_car=safety_car)
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            events = () if scar is None else (
                RawEvent("f1.event", F1_25_PACKETS.pack_event_packet("SCAR", bytes(scar)), ts, seq[0] + 9),
            )
            return decoder.decode(RawSnapshot(ts, slots, events)).flags

        self.assertFalse(step(1.0, 2, (2, 0)).safety_car_ending)  # VSC deployed
        self.assertTrue(step(2.0, 2, (2, 1)).safety_car_ending)  # VSC ending
        self.assertTrue(step(3.0, 2).safety_car_ending)  # stays latched while the VSC is out
        self.assertFalse(step(4.0, 0).safety_car_ending)  # racing again
        self.assertFalse(step(5.0, 1, (1, 0)).safety_car_ending)  # a new safety car does not inherit it
        self.assertFalse(step(6.0, 3, (3, 1)).safety_car_ending)  # the formation lap's car is ignored
        self.assertEqual(decoder.capabilities()["flags.safety_car_ending"], Provenance.NATIVE)

    def test_green_after_formation_is_race_start_and_after_red_is_restart(self) -> None:
        from racing.common.canonical import SafetyCarStatus

        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()

        def step(ts: float, flag: FlagType, sc: SafetyCarStatus = SafetyCarStatus.NONE):
            frame = CanonicalFrame(
                timestamp_s=ts, own_car=OwnCarState(current_lap=1), flags=FlagsState(flag=flag, safety_car=sc)
            )
            return rule.observe(frame, tracker.update(frame))

        self.assertEqual(step(0.0, FlagType.NONE, SafetyCarStatus.FORMATION), [])
        start = step(43.5, FlagType.GREEN)
        self.assertEqual([e.event_type for e in start], ["green_flag"])
        self.assertEqual(start[0].payload, {"cleared": "formation", "race_start": True})
        self.assertEqual(step(60.0, FlagType.NONE), [])
        self.assertEqual(step(61.0, FlagType.GREEN), [])  # later greens without a hazard: silent

        self.assertEqual([e.event_type for e in step(100.0, FlagType.RED)], ["red_flag"])
        restart = step(200.0, FlagType.GREEN)
        self.assertEqual(restart[0].payload, {"cleared": "red", "restart": True})
        self.assertEqual(restart[0].expire_types, ("yellow_flag", "red_flag"))

    def test_f1_blue_flag_from_player_fia_flag_once_per_lap(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FlagRule(debounce_samples=2)
        tracker = ContextTracker()
        seq = [0]

        def step(ts: float, lap: int, flag: int, zones: list[tuple[float, int]] | None = None):
            pkts = sample_f1_packets(lap=lap, fia_flag=flag, marshal_zones=zones)
            seq[0] += 10
            slots = {ch: RawSlot(ch, d, ts, seq[0] + i) for i, (ch, d) in enumerate(pkts.items())}
            frame = decoder.decode(RawSnapshot(ts, slots))
            return [e.event_type for e in rule.observe(frame, tracker.update(frame))], frame

        # A blue marshal zone alone is not a player blue flag.
        _, zone_frame = step(0.5, 2, 0, zones=[(0.0, 2), (0.5, 1)])
        self.assertNotEqual(zone_frame.flags.flag, FlagType.BLUE)

        self.assertEqual(step(1.0, 2, 2)[0], [])
        self.assertEqual(step(1.1, 2, 2)[0], ["blue_flag"])
        # Flicker off and on within the same lap -> no repeat.
        step(1.2, 2, 0), step(1.3, 2, 0)
        self.assertEqual(step(1.4, 2, 2)[0] + step(1.5, 2, 2)[0], [])
        # Next lap announces again.
        step(2.0, 3, 0), step(2.1, 3, 0)
        self.assertEqual(step(2.2, 3, 2)[0] + step(2.3, 3, 2)[0], ["blue_flag"])

    def test_flag_rule_emits_last_lap_black_and_orange(self) -> None:
        from racing.common.events.catalog import EVENT_CATALOG, is_mandatory

        rule = FlagRule(debounce_samples=1)
        tracker = ContextTracker()
        got: list[str] = []
        for i, flag in enumerate([FlagType.WHITE, FlagType.ORANGE, FlagType.BLACK]):
            frame = CanonicalFrame(
                timestamp_s=float(i),
                own_car=OwnCarState(current_lap=5),
                flags=FlagsState(flag=flag),
            )
            got += [e.event_type for e in rule.observe(frame, tracker.update(frame))]
        self.assertEqual(got, ["last_lap", "orange_flag", "black_flag"])
        self.assertTrue(is_mandatory("black_flag"))
        self.assertTrue(EVENT_CATALOG["orange_flag"].critical)
        self.assertFalse(EVENT_CATALOG["blue_flag"].default_subscribed[SessionType.PRACTICE])

    def test_f1_marshal_zones_car_sector_and_yellow_flag_location_enrichment(self) -> None:
        dec = F1_25_SPEC.build_decoder()
        zones = [(0.0, 1), (0.35, 3), (0.55, 1), (0.80, 0)]
        pkts = {
            "f1.session": F1_25_PACKETS.pack_session_packet(
                session_uid=7777,
                track_length_m=5400,
                marshal_zones=zones,
            ),
            "f1.lap_data": F1_25_PACKETS.pack_lap_data_packet(
                session_uid=7777,
                cars={
                    0: {"position": 2, "current_lap": 5, "lap_distance_m": 1200.0, "sector": 1, "result_status": 2},
                    1: {"position": 1, "current_lap": 5, "lap_distance_m": 2100.0, "sector": 2, "result_status": 2},
                },
            ),
            "f1.participants": F1_25_PACKETS.pack_participants_packet(
                session_uid=7777,
                names={0: "Player", 1: "Leader"},
            ),
        }
        slots1 = {ch: RawSlot(ch, data, 10.0, i + 1) for i, (ch, data) in enumerate(pkts.items())}
        f1 = dec.decode(RawSnapshot(10.0, slots1))
        self.assertIsNotNone(f1.flags)
        assert f1.flags is not None
        self.assertEqual(len(f1.flags.marshal_zones), 4)
        self.assertEqual(f1.flags.marshal_zones[1].flag, FlagType.YELLOW)
        self.assertAlmostEqual(f1.flags.marshal_zones[1].start_frac, 0.35, places=2)
        self.assertIsNotNone(f1.standings)
        assert f1.standings is not None
        self.assertEqual([(e.driver_name, e.sector) for e in f1.standings.entries], [("Leader", 3), ("Player", 2)])

        rule = FlagRule(debounce_samples=2)
        tracker = ContextTracker()
        self.assertEqual(rule.observe(f1, tracker.update(f1)), [])
        slots2 = {ch: RawSlot(ch, data, 10.5, i + 10) for i, (ch, data) in enumerate(pkts.items())}
        f2 = dec.decode(RawSnapshot(10.5, slots2))
        evs = rule.observe(f2, tracker.update(f2))
        self.assertEqual([e.event_type for e in evs], ["yellow_flag"])
        payload = evs[0].payload
        self.assertEqual(payload["flag"], "yellow")
        self.assertEqual(payload["sector"], 2)
        self.assertEqual(payload["sectors"], [2])
        self.assertEqual(len(payload["zones"]), 1)
        self.assertEqual(payload["zones"][0]["zone_index"], 2)
        self.assertAlmostEqual(payload["zones"][0]["start_pct"], 35.0, places=1)
        self.assertAlmostEqual(payload["zones"][0]["end_pct"], 55.0, places=1)
        self.assertEqual(payload["zones"][0]["sector"], 2)
