"""Subscriptions: presets, mandatory events, mutes, and when an event is already active."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pytest

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    FlagsState,
    FlagType,
    OwnCarState,
    Provenance,
    SessionType,
    TyreCorner,
    TyresState,
)
from racing.common.db import apply_migrations, connect_db
from racing.common.events.catalog import MANDATORY_EVENT_TYPES
from racing.sampler.registry import default_registry
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


def _active_state(tmp_path: Path, event_type: str, *, game_id: str, **state: object) -> dict:
    """What subscribing to ``event_type`` reports about it being active already."""
    conn = connect_db(tmp_path / "active.db")
    try:
        apply_migrations(conn)
        seed_synthetic_session(conn, game_id=game_id, updated_at=100.0, **state)
        with LocalHarness.from_db(conn, clock=FakeClock(100.5)) as harness:
            res = harness.call("subscribe", {"event_type": event_type})
            assert res.available and res.data is not None
            return res.data
    finally:
        conn.close()


def _supported(tmp_path: Path, game_id: str) -> dict[str, bool]:
    """Which event types get_event_types reports as supported with the game's decoder capabilities."""
    caps = default_registry().get(game_id).build_decoder().capabilities()
    conn = connect_db(tmp_path / "supported.db")
    try:
        apply_migrations(conn)
        seed_synthetic_session(conn, game_id=game_id, capabilities=caps, updated_at=100.0)
        with LocalHarness.from_db(conn, clock=FakeClock(100.5)) as harness:
            data = harness.call("get_event_types").data
            assert data is not None
            return {e["event_type"]: e["supported"] for e in data["event_types"]}
    finally:
        conn.close()


class SubscriptionTests(unittest.TestCase):
    def test_subscription_presets_mandatory_mute_expiry_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "subs.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                caps = {
                    "flags.flag": Provenance.NATIVE,
                    "flags.safety_car": Provenance.NATIVE,
                    "weather.weather_condition": Provenance.NATIVE,
                }
                sid = seed_synthetic_session(
                    conn,
                    session_type=SessionType.UNKNOWN,
                    capabilities=caps,
                    started_at=100.0,
                    updated_at=100.0,
                    own_car=OwnCarState(current_lap=4),
                    flags=FlagsState(flag=FlagType.YELLOW),
                )
                clock = FakeClock(initial=100.5)
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as harness:
                    # Mandatory events cannot be unsubscribed or muted
                    for mandatory_type in sorted(MANDATORY_EVENT_TYPES):
                        unsub = harness.call("unsubscribe", {"event_type": mandatory_type})
                        self.assertFalse(unsub.available)
                        muted = harness.call("mute_for", {"event_type": mandatory_type, "laps": 2})
                        self.assertFalse(muted.available)

                    # Subscribe to yellow_flag while yellow flag is active reports active state
                    sub_res = harness.call("subscribe", {"event_type": "yellow_flag"})
                    self.assertTrue(sub_res.available)
                    assert sub_res.data is not None
                    self.assertEqual(sub_res.data["applies_to"], "future_events_only")
                    self.assertTrue(sub_res.data["currently_active"])

                    # Session type resolves from UNKNOWN -> PRACTICE without clobbering user's yellow_flag subscribe
                    with conn:
                        conn.execute(
                            "UPDATE sessions SET session_type = 'practice' WHERE id = ?",
                            (sid,),
                        )
                    catalog_res = harness.call("get_event_types")
                    self.assertTrue(catalog_res.available)
                    assert catalog_res.data is not None
                    by_type = {e["event_type"]: e for e in catalog_res.data["event_types"]}
                    self.assertTrue(by_type["yellow_flag"]["subscribed"])
                    self.assertFalse(by_type["safety_car"]["subscribed"])
                    self.assertFalse(by_type["weather_change"]["subscribed"])

                    # Mute yellow_flag for 3 laps (from lap 4 -> muted_until_lap 7)
                    mute_res = harness.call("mute_for", {"event_type": "yellow_flag", "laps": 3})
                    self.assertTrue(mute_res.available)
                    assert mute_res.data is not None
                    self.assertEqual(mute_res.data["muted_until_lap"], 7)

                # Simulate app restart with a fresh LocalHarness instance reading persisted subscriptions
                with LocalHarness.from_db(conn, clock=clock, initial_cursor=0) as restarted:
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO events (session_id, type, priority, lap, created_at, valid_until, payload)
                            VALUES (?, 'yellow_flag', 2, 5, 100.5, 120.0, '{"lap":5}'),
                                   (?, 'yellow_flag', 2, 7, 100.5, 120.0, '{"lap":7}')
                            """,
                            (sid, sid),
                        )
                    polled = restarted.poll_events()
                    self.assertEqual(len(polled), 1)
                    self.assertEqual(polled[0].lap, 7)

                    # Mute should now be cleared in DB
                    cat_after = restarted.call("get_event_types")
                    by_type_after = {e["event_type"]: e for e in cat_after.data["event_types"]}
                    self.assertIsNone(by_type_after["yellow_flag"]["muted_until_lap"])
                    self.assertFalse(by_type_after["yellow_flag"]["currently_muted"])
            finally:
                conn.close()

    def test_position_changed_subscription_presets_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for stype, expected in (
                (SessionType.RACE, True),
                (SessionType.QUALIFYING, True),
                (SessionType.PRACTICE, False),
            ):
                db_path = Path(tmp) / f"pos_{stype.value}.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    seed_synthetic_session(
                        conn,
                        session_type=stype,
                        capabilities={
                            "session.session_type": Provenance.NATIVE,
                            "own_car.position": Provenance.NATIVE,
                        },
                    )
                    with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                        ev_types = harness.call("get_event_types", {})
                        self.assertTrue(ev_types.available)
                        assert ev_types.data is not None
                        by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                        self.assertIs(by_type["position_changed"]["subscribed"], expected)

                        if expected:
                            unsub = harness.call("unsubscribe", {"event_type": "position_changed"})
                            self.assertTrue(unsub.available)
                            self.assertIs(unsub.data["subscribed"], False)
                            sub = harness.call("subscribe", {"event_type": "position_changed"})
                            self.assertTrue(sub.available)
                            self.assertIs(sub.data["subscribed"], True)
                            mute = harness.call("mute_for", {"event_type": "position_changed", "laps": 2})
                            self.assertTrue(mute.available)
                            self.assertEqual(mute.data["muted_for_laps"], 2)
                finally:
                    conn.close()

    def test_pit_event_subscription_presets_and_active_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for stype, expected in (
                (SessionType.RACE, True),
                (SessionType.QUALIFYING, False),
                (SessionType.PRACTICE, False),
            ):
                db_path = Path(tmp) / f"pit_{stype.value}.db"
                conn = connect_db(db_path)
                try:
                    apply_migrations(conn)
                    seed_synthetic_session(
                        conn,
                        session_type=stype,
                        capabilities={
                            "session.session_type": Provenance.NATIVE,
                            "own_car.in_pits": Provenance.NATIVE,
                        },
                        own_car=OwnCarState(current_lap=5, position=6, in_pits=True),
                    )
                    with LocalHarness.from_db(conn, clock=FakeClock(initial=120.0)) as harness:
                        ev_types = harness.call("get_event_types", {})
                        self.assertTrue(ev_types.available)
                        assert ev_types.data is not None
                        by_type = {e["event_type"]: e for e in ev_types.data["event_types"]}
                        for ev_name in ("pit_entry", "pit_exit"):
                            self.assertTrue(by_type[ev_name]["supported"])
                            self.assertIs(by_type[ev_name]["subscribed"], expected)
                            sub = harness.call("subscribe", {"event_type": ev_name})
                            self.assertTrue(sub.available)
                            self.assertIs(sub.data["subscribed"], True)
                            self.assertIs(sub.data["currently_active"], True)
                            self.assertIn("pit lane", sub.data["active_state"])
                            mute = harness.call("mute_for", {"event_type": ev_name, "laps": 2})
                            self.assertTrue(mute.available)
                            self.assertEqual(mute.data["muted_for_laps"], 2)
                            unsub = harness.call("unsubscribe", {"event_type": ev_name})
                            self.assertTrue(unsub.available)
                            self.assertIs(unsub.data["subscribed"], False)
                finally:
                    conn.close()


@pytest.mark.parametrize(
    ("game_id", "wear", "active"),
    [("f1_25", 30.0, False), ("f1_25", 61.0, True), ("rf2", 30.0, True), ("ac", 4.5, True), ("ac", 3.0, False)],
)
def test_tyre_wear_is_active_past_the_games_warning(tmp_path: Path, game_id: str, wear: float, active: bool) -> None:
    tyres = TyresState(fl=TyreCorner(wear_pct=wear))
    data = _active_state(tmp_path, "tyre_wear_warning", game_id=game_id, tyres=tyres)
    assert data["currently_active"] is active


@pytest.mark.parametrize("game_id", default_registry().list_games())
def test_car_damage_is_supported_in_every_game(tmp_path: Path, game_id: str) -> None:
    assert _supported(tmp_path, game_id)["car_damage"] is True


@pytest.mark.parametrize(
    ("own", "active", "text"),
    [
        (OwnCarState(aero_damage_pct=0.0, engine_damage_pct=0.0), False, None),
        (OwnCarState(aero_damage_pct=50.0), True, "aero 50%"),
        (OwnCarState(aero_damage_pct=0.0, suspension_damage_pct=12.0), True, "suspension 12%"),
        (OwnCarState(aero_damage_pct=0.0, part_detached=True), True, "part detached"),
        (OwnCarState(engine_overheating=True), True, "engine overheating"),
    ],
)
def test_car_damage_is_active_when_any_damage_is_present(
    tmp_path: Path, own: OwnCarState, active: bool, text: str | None
) -> None:
    data = _active_state(tmp_path, "car_damage", game_id="rf2", own_car=own)
    assert data["currently_active"] is active
    if text is not None:
        assert text in data["active_state"]


@pytest.mark.parametrize(("game_id", "supported"), [("lmu", True), ("rf2", True), ("ams2", True), ("ac", False)])
def test_weather_change_needs_rain_now(tmp_path: Path, game_id: str, supported: bool) -> None:
    assert _supported(tmp_path, game_id)["weather_change"] is supported
