"""FuelRule thresholds, and the race fuel margin it reads."""

from __future__ import annotations

import unittest

from racing.common.canonical import CanonicalFrame
from racing.sampler.buffers.base import RawSlot, RawSnapshot
from racing.sampler.context import ContextTracker
from racing.sampler.games.f1.auto import (
    F1_25_SPEC,
    F1_26_SPEC,
)
from racing.sampler.rules.fuel import FuelRule
from tests.support.f1_packets import F1_25_PACKETS, F1_26_PACKETS, sample_f1_packets


class FuelRuleTests(unittest.TestCase):
    def test_fuel_rule_thresholds_with_debounce(self) -> None:
        decoder = F1_25_SPEC.build_decoder()
        rule = FuelRule(
            thresholds_laps=(5.0, 3.0, 2.0, 1.0),
            margin_thresholds_laps=(-0.1, -0.5, -1.0, -2.0),
            debounce_samples=2,
        )
        tracker = ContextTracker()

        def eval_fuel(
            ts: float,
            seq: int,
            rem: float,
            *,
            session_type: int = 15,
            total_laps: int = 53,
            lap: int = 8,
        ) -> list[str]:
            pkts = sample_f1_packets(lap=lap, fuel_rem_laps=rem)
            pkts["f1.session"] = F1_25_PACKETS.pack_session_packet(
                session_uid=999,
                track_id=11,
                session_type=session_type,
                total_laps=total_laps,
                track_length_m=5793,
            )
            slots = {ch: RawSlot(ch, data, ts, seq + i) for i, (ch, data) in enumerate(pkts.items())}
            f = decoder.decode(RawSnapshot(ts, slots))
            return [e.event_type for e in rule.observe(f, tracker.update(f))]

        # Practice session: m_fuelRemainingLaps represents total tank laps -> crosses 5.0 and 3.0
        self.assertEqual(eval_fuel(1.0, 10, 4.8, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(1.1, 20, 4.7, session_type=1, total_laps=0), ["low_fuel"])
        self.assertEqual(eval_fuel(1.2, 30, 4.6, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(2.0, 40, 2.9, session_type=1, total_laps=0), [])
        self.assertEqual(eval_fuel(2.1, 50, 2.8, session_type=1, total_laps=0), ["low_fuel"])

        # Race session with positive margin (+3.2) on short 5-lap race -> never fires low_fuel even if tank < 5 laps
        rule.reset()
        self.assertEqual(eval_fuel(3.0, 60, 3.2, session_type=15, total_laps=5, lap=4), [])
        self.assertEqual(eval_fuel(3.1, 70, 3.2, session_type=15, total_laps=5, lap=5), [])

        # Race session with negative margin (-0.2, -0.6) -> fires on margin thresholds
        self.assertEqual(eval_fuel(4.0, 80, -0.2, session_type=15, total_laps=53, lap=8), [])
        evs_m1 = eval_fuel(4.1, 90, -0.2, session_type=15, total_laps=53, lap=8)
        self.assertEqual(evs_m1, ["low_fuel"])
        self.assertEqual(eval_fuel(4.2, 100, -0.3, session_type=15, total_laps=53, lap=8), [])
        self.assertEqual(eval_fuel(4.3, 110, -0.6, session_type=15, total_laps=53, lap=8), [])
        self.assertEqual(eval_fuel(4.4, 120, -0.6, session_type=15, total_laps=53, lap=8), ["low_fuel"])

    def test_f1_race_fuel_margin_vs_practice_and_no_false_low_fuel(self) -> None:
        for spec, packets in ((F1_25_SPEC, F1_25_PACKETS), (F1_26_SPEC, F1_26_PACKETS)):
            decoder = spec.build_decoder()

            def _decode_step(
                *,
                seq: int,
                session_type: int,
                total_laps: int,
                lap: int,
                lap_dist: float,
                fuel_kg: float,
                mfd_rem: float,
                result_status: int = 2,
            ) -> CanonicalFrame:
                pkts = {
                    "f1.session": packets.pack_session_packet(
                        session_uid=888,
                        track_id=10,
                        session_type=session_type,
                        total_laps=total_laps,
                        track_length_m=7007,
                    ),
                    "f1.lap_data": packets.pack_lap_data_packet(
                        session_uid=888,
                        cars={
                            0: {
                                "position": 1,
                                "current_lap": lap,
                                "lap_distance_m": lap_dist,
                                "result_status": result_status,
                            }
                        },
                    ),
                    "f1.car_status": packets.pack_car_status_packet(
                        session_uid=888,
                        cars={
                            0: {
                                "fuel_in_tank_kg": fuel_kg,
                                "fuel_capacity_kg": 110.0,
                                "fuel_remaining_laps": mfd_rem,
                            }
                        },
                    ),
                }
                slots = {
                    ch: RawSlot(ch, data, float(seq), seq * 10 + i)
                    for i, (ch, data) in enumerate(pkts.items())
                }
                return decoder.decode(RawSnapshot(float(seq), slots))

            # Grid start on Lap 1 (negative lap_distance_m) in 5-lap Spa race with +3.13 MFD surplus
            f1 = _decode_step(
                seq=1, session_type=15, total_laps=5, lap=1, lap_dist=-33.57, fuel_kg=16.6, mfd_rem=3.13
            )
            assert f1.fuel is not None
            self.assertAlmostEqual(f1.fuel.fuel_margin_laps or 0.0, 3.13, places=2)
            self.assertAlmostEqual(f1.fuel.fuel_remaining_laps or 0.0, 8.13, places=2)

            # Lap 5 mid-lap (3153.15 / 7007.0 = 0.45 -> 0.55 race laps left) + 3.19 surplus = 3.74 laps
            f5 = _decode_step(
                seq=2, session_type=15, total_laps=5, lap=5, lap_dist=3153.15, fuel_kg=7.68, mfd_rem=3.19
            )
            assert f5.fuel is not None
            self.assertAlmostEqual(f5.fuel.fuel_margin_laps or 0.0, 3.19, places=2)
            self.assertAlmostEqual(f5.fuel.fuel_remaining_laps or 0.0, 3.74, places=2)

            # Finished race (result_status=3) -> 0 race laps remaining, tank range equals surplus
            f_fin = _decode_step(
                seq=3, session_type=15, total_laps=5, lap=5, lap_dist=165.8, fuel_kg=6.56, mfd_rem=3.21, result_status=3
            )
            assert f_fin.fuel is not None
            self.assertAlmostEqual(f_fin.fuel.fuel_margin_laps or 0.0, 3.21, places=2)
            self.assertAlmostEqual(f_fin.fuel.fuel_remaining_laps or 0.0, 3.21, places=2)

            # Practice session (session_type=1, total_laps=0) -> fuel_margin_laps is None, range = mfd_rem
            f_prac = _decode_step(
                seq=4, session_type=1, total_laps=0, lap=1, lap_dist=500.0, fuel_kg=14.0, mfd_rem=6.5
            )
            assert f_prac.fuel is not None
            self.assertIsNone(f_prac.fuel.fuel_margin_laps)
            self.assertAlmostEqual(f_prac.fuel.fuel_remaining_laps or 0.0, 6.5, places=2)

        # Full 5-lap F1 26 race simulation with +3.18..+3.21 surplus must emit zero low_fuel events
        rule = FuelRule(debounce_samples=1)
        tracker = ContextTracker()
        dec26 = F1_26_SPEC.build_decoder()
        emitted: list[str] = []
        for idx, (lap, dist, kg, mfd) in enumerate(
            [
                (1, -33.57, 16.60, 3.13),
                (1, 3500.0, 15.60, 3.18),
                (2, 3500.0, 13.60, 3.20),
                (3, 3500.0, 11.60, 3.19),
                (4, 3500.0, 9.60, 3.18),
                (5, 3500.0, 7.60, 3.20),
            ],
            start=1,
        ):
            pkts = {
                "f1.session": F1_26_PACKETS.pack_session_packet(
                    session_uid=909, track_id=10, session_type=15, total_laps=5, track_length_m=7007
                ),
                "f1.lap_data": F1_26_PACKETS.pack_lap_data_packet(
                    session_uid=909, cars={0: {"position": 1, "current_lap": lap, "lap_distance_m": dist}}
                ),
                "f1.car_status": F1_26_PACKETS.pack_car_status_packet(
                    session_uid=909,
                    cars={0: {"fuel_in_tank_kg": kg, "fuel_capacity_kg": 110.0, "fuel_remaining_laps": mfd}},
                ),
            }
            slots = {ch: RawSlot(ch, d, float(idx), idx * 10 + j) for j, (ch, d) in enumerate(pkts.items())}
            fr = dec26.decode(RawSnapshot(float(idx), slots))
            emitted.extend(e.event_type for e in rule.observe(fr, tracker.update(fr)))
        self.assertEqual(emitted, [])
