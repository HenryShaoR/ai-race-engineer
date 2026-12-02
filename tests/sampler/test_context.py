"""ContextTracker: per-tick transitions."""

from __future__ import annotations

import unittest

from racing.common.canonical import (
    CanonicalFrame,
    FuelState,
    OwnCarState,
    RewindInfo,
    SessionState,
)
from racing.sampler.context import ContextTracker


class ContextTrackerTests(unittest.TestCase):
    def test_context_tracker_same_lap_flashback_preserves_lap_position_start(self) -> None:
        tracker = ContextTracker()
        sess = SessionState(game_id="f1_25", session_uid="ctx-fb-1")

        # Start Lap 1 at P17 with 30.0 kg fuel (gt=1.0)
        f1 = CanonicalFrame(
            timestamp_s=1.0,
            game_time_s=1.0,
            session=sess,
            own_car=OwnCarState(current_lap=1, position=17, last_lap_time_ms=0),
            fuel=FuelState(fuel_in_tank_kg=30.0),
        )
        tracker.update(f1)

        # Overtake up to P11 mid-lap (gt=90.0), then rewind within Lap 1 (to gt=85.0)
        f2 = CanonicalFrame(
            timestamp_s=95.0,
            game_time_s=85.0,
            session=sess,
            own_car=OwnCarState(current_lap=1, position=11, last_lap_time_ms=0),
            fuel=FuelState(fuel_in_tank_kg=28.2),
            rewind=RewindInfo(from_game_time_s=90.0, to_game_time_s=85.0),
        )
        ctx_fb = tracker.update(f2)
        self.assertTrue(ctx_fb.rewound)

        # Cross line to Lap 2 at P11 -> lap_position_start must remain P17, not overwritten to P11
        f3 = CanonicalFrame(
            timestamp_s=110.0,
            game_time_s=100.0,
            session=sess,
            own_car=OwnCarState(current_lap=2, position=11, last_lap_time_ms=99500),
            fuel=FuelState(fuel_in_tank_kg=27.9),
        )
        ctx_lap2 = tracker.update(f3)
        self.assertTrue(ctx_lap2.lap_changed)
        self.assertEqual(ctx_lap2.completed_lap_number, 1)
        self.assertEqual(ctx_lap2.lap_position_start, 17)
        self.assertAlmostEqual(ctx_lap2.lap_fuel_start_kg or 0.0, 30.0, places=2)
