"""TyreWearRule: a warning near the game's wear cliff and another at it, once per tyre set."""

from __future__ import annotations

from racing.common.canonical import OwnCarState, TyreCorner, TyresState
from racing.common.events.catalog import EventType
from racing.sampler.rules.tyres import TyreWearRule
from tests.support.rules import RuleDriver, frame

# F1: the cliff is 75 %, so the warning comes at 60 %.


def _f(ts: float, wear: float, age: int = 10, game_id: str = "f1_25", compound: str = "soft"):
    tyres = TyresState(visual_compound=compound, age_laps=age, fl=TyreCorner(wear_pct=wear - 3.0),
                       rr=TyreCorner(wear_pct=wear))
    return frame(ts, game_id, tyres=tyres, own_car=OwnCarState(current_lap=12))


def _stages(events) -> list[str]:
    assert all(ev.event_type == EventType.TYRE_WEAR_WARNING for ev in events)
    return [ev.payload["stage"] for ev in events]


def test_each_stage_fires_once_after_two_samples() -> None:
    drive = RuleDriver(TyreWearRule())
    assert drive(_f(0, 55.0)) == []
    assert drive(_f(1, 60.5)) == []  # first sample past 60 %: debouncing
    (ev,) = drive(_f(2, 61.0))
    assert ev.payload == {"stage": "approaching", "corner": "rr", "wear_pct": 61.0, "cliff_pct": 75.0,
                          "compound": "soft", "age_laps": 10}
    assert ev.dedupe_key == "tyre_wear:approaching" and ev.lap == 12
    assert drive.run([_f(t, 62.0 + t) for t in range(3, 8)]) == []
    assert _stages(drive.run([_f(8, 75.0), _f(9, 75.5), _f(10, 76.0)])) == ["at_cliff"]


def test_a_single_sample_past_the_warning_is_ignored() -> None:
    drive = RuleDriver(TyreWearRule())
    assert drive.run([_f(0, 50.0), _f(1, 61.0), _f(2, 59.0), _f(3, 61.0)]) == []


def test_jumping_past_both_stages_announces_the_cliff_only() -> None:
    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([_f(0, 80.0), _f(1, 80.0), _f(2, 81.0), _f(3, 82.0)])) == ["at_cliff"]


def test_the_cliff_follows_the_game() -> None:
    drive = RuleDriver(TyreWearRule())  # rF2's cliff is 35 %: the warning comes at 28 %
    (ev,) = drive.run([_f(0, 28.5, game_id="rf2"), _f(1, 29.0, game_id="rf2")])
    assert (ev.payload["stage"], ev.payload["cliff_pct"]) == ("approaching", 35.0)


def test_a_new_tyre_set_resets_the_stages() -> None:
    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([_f(0, 61.0), _f(1, 61.0)])) == ["approaching"]
    # Fresh tyres (age goes down), then worn past the warning again.
    assert drive.run([_f(2, 2.0, age=0), _f(3, 30.0, age=8)]) == []
    assert _stages(drive.run([_f(4, 61.0, age=20), _f(5, 61.5, age=20)])) == ["approaching"]


def test_a_wear_drop_alone_means_a_new_set() -> None:
    drive = RuleDriver(TyreWearRule())  # games that report no tyre age
    assert _stages(drive.run([_f(0, 61.0), _f(1, 61.0)])) == ["approaching"]
    assert drive(_f(2, 50.0)) == []  # 11 points down: a new set
    assert _stages(drive.run([_f(3, 61.0), _f(4, 61.0)])) == ["approaching"]


def test_rewind_keeps_the_stages_the_wear_is_still_past() -> None:
    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([_f(0, 76.0), _f(1, 76.0)])) == ["at_cliff"]
    # Back to 65 %: still past the warning, no longer at the cliff.
    assert drive(_f(2, 65.0), rewind_to=1.0) == []
    assert drive(_f(3, 66.0)) == []
    assert _stages(drive.run([_f(4, 75.0), _f(5, 75.0)])) == ["at_cliff"]


def test_rewind_to_before_a_pit_stop_is_not_a_new_set() -> None:
    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([_f(0, 61.0), _f(1, 61.0), _f(2, 5.0, age=0, compound="hard")])) == ["approaching"]
    assert drive(_f(3, 62.0), rewind_to=1.0) == []  # the worn softs again
    assert drive.run([_f(4, 62.0), _f(5, 62.0)]) == []


def test_a_new_session_starts_over() -> None:
    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([_f(0, 61.0), _f(1, 61.0)])) == ["approaching"]
    assert drive(_f(2, 61.0), new_session=True) == []
    assert _stages(drive.run([_f(3, 61.0)])) == ["approaching"]


def test_games_without_tyre_wear_emit_nothing() -> None:
    drive = RuleDriver(TyreWearRule())
    assert drive.run([frame(t, "acc", tyres=TyresState()) for t in range(5)]) == []


def test_a_fresh_tyre_elsewhere_does_not_repeat_the_warnings_for_the_worn_one() -> None:
    def f(ts: float, fl: float, rr: float):
        tyres = TyresState(visual_compound="soft", fl=TyreCorner(wear_pct=fl), rr=TyreCorner(wear_pct=rr))
        return frame(ts, "f1_25", tyres=tyres, own_car=OwnCarState(current_lap=12))

    drive = RuleDriver(TyreWearRule())
    assert _stages(drive.run([f(0, 40.0, 61.0), f(1, 40.0, 61.5)])) == ["approaching"]
    assert drive.run([f(2, 0.0, 62.0), f(3, 0.0, 62.5)]) == []  # only the front left was changed
    assert _stages(drive.run([f(t, 1.0, 75.0 + t) for t in range(4, 7)])) == ["at_cliff"]
