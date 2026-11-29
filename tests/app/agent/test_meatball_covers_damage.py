"""EventPolicy: the meatball callout covers the car_damage callout that follows it."""

from __future__ import annotations

from racing.app.agent.policy import EventAction, EventPolicy
from racing.app.harness import EventRecord


def _ev(event_type: str, at: float, **payload: object) -> EventRecord:
    return EventRecord(id=None, session_id=1, type=event_type, priority=1, lap=2, created_at=at,
                       valid_until=at + 30.0, dedupe_key=f"{event_type}:{at}", payload=payload, critical=True)


def test_damage_right_after_the_meatball_is_context_only() -> None:
    policy = EventPolicy()
    assert policy.decide(_ev("orange_flag", 58.0), now_s=58.0).action == EventAction.SPEAK_FIXED
    decision = policy.decide(_ev("car_damage", 58.5, area="suspension"), now_s=58.5)
    assert (decision.action, decision.reason) == (EventAction.INJECT_SILENT, "covered_by_meatball")


def test_an_engine_failure_is_still_spoken() -> None:
    policy = EventPolicy()
    policy.decide(_ev("orange_flag", 58.0), now_s=58.0)
    assert policy.decide(_ev("car_damage", 60.0, area="engine_failed"), now_s=60.0).action == EventAction.SPEAK_FIXED


def test_damage_long_after_the_meatball_or_without_one_is_spoken() -> None:
    policy = EventPolicy()
    assert policy.decide(_ev("car_damage", 10.0, area="aero"), now_s=10.0).action == EventAction.SPEAK_FIXED
    policy.decide(_ev("orange_flag", 58.0), now_s=58.0)
    assert policy.decide(_ev("car_damage", 106.3, area="suspension"), now_s=106.3).action == EventAction.SPEAK_FIXED
