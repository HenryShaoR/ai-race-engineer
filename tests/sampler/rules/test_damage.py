"""DamageRule: new damage is announced once per hit; damage carried in or repaired is not."""

from __future__ import annotations

from racing.common.canonical import OwnCarState
from racing.common.events.catalog import EventType
from racing.sampler.rules.damage import DamageRule
from tests.support.rules import RuleDriver, frame


def _f(ts: float, aero: float | None = 0.0, **own: object):
    return frame(ts, own_car=OwnCarState(current_lap=4, aero_damage_pct=aero, **own))


def _areas(events) -> list[str]:
    assert all(ev.event_type == EventType.CAR_DAMAGE for ev in events)
    return [ev.payload["area"] for ev in events]


def test_a_hit_fires_once_it_stopped_rising() -> None:
    drive = RuleDriver(DamageRule())
    assert drive(_f(0, 0.0, engine_damage_pct=0.0)) == []
    assert drive(_f(1, 12.0, engine_damage_pct=0.0)) == []  # waiting for the hit to finish
    (ev,) = drive(_f(2, 12.0, engine_damage_pct=0.0))
    assert ev.payload == {"area": "aero", "damage_pct": 12.0, "increase_pct": 12.0, "aero_damage_pct": 12.0,
                          "engine_damage_pct": 0.0, "suspension_damage_pct": None, "part_detached": None,
                          "engine_overheating": None, "engine_failed": None}
    assert (ev.dedupe_key, ev.lap) == ("car_damage:aero:12", 4)
    assert drive.run([_f(t, 12.0) for t in range(3, 8)]) == []


def test_small_rises_add_up_until_5_points_above_the_last_announcement() -> None:
    drive = RuleDriver(DamageRule())
    assert drive.run([_f(0, 10.0), _f(1, 12.0), _f(2, 13.0), _f(3, 14.9), _f(4, 14.9)]) == []
    (ev,) = drive.run([_f(5, 15.0), _f(6, 15.0)])
    assert (ev.payload["damage_pct"], ev.payload["increase_pct"]) == (15.0, 5.0)
    assert drive.run([_f(7, 19.0), _f(8, 19.0)]) == []


def test_a_single_sample_spike_is_ignored() -> None:
    drive = RuleDriver(DamageRule())
    assert drive.run([_f(0, 0.0), _f(1, 30.0), _f(2, 0.0), _f(3, 0.0)]) == []


def test_damage_from_before_the_first_sample_is_not_new() -> None:
    drive = RuleDriver(DamageRule())
    assert drive.run([_f(0, 40.0, part_detached=True), _f(1, 40.0, part_detached=True), _f(2, 41.0)]) == []


def test_a_part_off_or_overheating_fires_and_comes_first() -> None:
    drive = RuleDriver(DamageRule())
    drive(_f(0, 0.0, part_detached=False, engine_overheating=False))
    events = drive.run([_f(t, 20.0, part_detached=True, engine_overheating=False) for t in (1, 2)])
    assert _areas(events) == ["detached"]
    assert (events[0].payload["damage_pct"], events[0].payload["aero_damage_pct"]) == (None, 20.0)
    assert events[0].dedupe_key == "car_damage:detached:on"
    # The aero rise was announced with it; overheating later is new.
    assert _areas(drive.run([_f(t, 20.0, part_detached=True, engine_overheating=True) for t in (3, 4)])) == [
        "overheating"]


def test_the_largest_rise_names_the_area() -> None:
    drive = RuleDriver(DamageRule())
    drive(_f(0, 0.0, engine_damage_pct=0.0, suspension_damage_pct=0.0))
    events = drive.run([_f(t, 8.0, engine_damage_pct=0.0, suspension_damage_pct=30.0) for t in (1, 2)])
    assert _areas(events) == ["suspension"]


def test_a_repair_resets_the_baseline() -> None:
    drive = RuleDriver(DamageRule())
    assert _areas(drive.run([_f(0, 0.0), _f(1, 25.0), _f(2, 25.0)])) == ["aero"]
    assert drive(_f(3, 0.0)) == []  # repaired in the pits
    assert _areas(drive.run([_f(4, 10.0), _f(5, 10.0)])) == ["aero"]


def test_a_cooled_engine_can_overheat_again() -> None:
    drive = RuleDriver(DamageRule())
    def hot(t: float):
        return _f(t, engine_overheating=True)

    def cool(t: float):
        return _f(t, engine_overheating=False)

    drive(cool(0))
    assert _areas(drive.run([hot(1), hot(2)])) == ["overheating"]
    assert drive.run([cool(3), cool(4)]) == []
    assert _areas(drive.run([hot(5), hot(6)])) == ["overheating"]


def test_a_rewind_to_before_the_hit_announces_it_again_if_it_happens_again() -> None:
    drive = RuleDriver(DamageRule())
    assert _areas(drive.run([_f(0, 0.0), _f(1, 20.0), _f(2, 20.0)])) == ["aero"]
    assert drive(_f(3, 0.0), rewind_to=0.5) == []
    assert _areas(drive.run([_f(4, 20.0), _f(5, 20.0)])) == ["aero"]


def test_a_rewind_that_keeps_the_damage_does_not_repeat_it() -> None:
    drive = RuleDriver(DamageRule())
    assert _areas(drive.run([_f(0, 0.0), _f(1, 20.0), _f(2, 20.0)])) == ["aero"]
    assert drive(_f(3, 20.0), rewind_to=2.5) == []
    assert drive.run([_f(4, 20.0), _f(5, 20.0)]) == []


def test_a_new_session_starts_from_a_new_baseline() -> None:
    drive = RuleDriver(DamageRule())
    assert drive(_f(0, 0.0)) == []
    assert drive(_f(1, 30.0), new_session=True) == []
    assert drive.run([_f(2, 30.0), _f(3, 30.0)]) == []


def test_games_without_damage_emit_nothing() -> None:
    drive = RuleDriver(DamageRule())
    assert drive.run([_f(t, aero=None) for t in range(4)] + [frame(9.0)]) == []


def test_a_hit_climbing_in_steps_is_one_event() -> None:
    drive = RuleDriver(DamageRule())  # ACC: one impact reaches its full damage over ~80 ms
    drive(_f(0.0, 0.0, suspension_damage_pct=0.0))
    steps = [(57.92, 13.6, 14.1), (57.93, 13.7, 16.2), (57.98, 13.7, 22.8), (58.00, 13.7, 26.2)]
    assert drive.run([_f(t, aero, suspension_damage_pct=susp) for t, aero, susp in steps]) == []
    (ev,) = drive.run([_f(t, 13.7, suspension_damage_pct=26.2) for t in (58.2, 58.4, 58.6)])
    assert (ev.payload["area"], ev.payload["damage_pct"], ev.payload["aero_damage_pct"]) == ("suspension", 26.2, 13.7)


def test_damage_that_keeps_creeping_up_is_announced_after_2_seconds() -> None:
    drive = RuleDriver(DamageRule())
    drive(_f(0.0, engine_damage_pct=0.0))
    frames = [_f(1.0 + i * 0.25, engine_damage_pct=6.0 + i) for i in range(9)]  # changes every sample
    assert _areas(drive.run(frames)) == ["engine"]


def test_an_engine_failure_comes_before_any_other_damage() -> None:
    drive = RuleDriver(DamageRule())
    drive(_f(0, 0.0, engine_failed=False, part_detached=False))
    events = drive.run([_f(t, 90.0, engine_failed=True, part_detached=True) for t in (1, 2)])
    assert _areas(events) == ["engine_failed"]
    assert events[0].payload["engine_failed"] is True and events[0].dedupe_key == "car_damage:engine_failed:on"


def test_an_engine_failing_after_the_crash_is_a_second_event() -> None:
    drive = RuleDriver(DamageRule())  # data/acc_crash_engine.rec: wreck, then no power 5 s later
    drive(_f(0, 0.0, engine_failed=False))
    assert _areas(drive.run([_f(t, 100.0, engine_failed=False) for t in (1, 2)])) == ["aero"]
    assert _areas(drive.run([_f(t, 100.0, engine_failed=True) for t in (6, 7)])) == ["engine_failed"]
