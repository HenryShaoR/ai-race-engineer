"""HarnessServices: every harness service, built once from the repositories."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from racing.app.harness.repositories.base import RaceRepository, SubscriptionRepository
from racing.app.harness.services.capabilities import CapabilityService
from racing.app.harness.services.ers import ErsService
from racing.app.harness.services.events import EventQueryService
from racing.app.harness.services.fuel import FuelService
from racing.app.harness.services.gap import GapService
from racing.app.harness.services.laps import LapService
from racing.app.harness.services.pit_rejoin import PitRejoinService
from racing.app.harness.services.summary import RaceSummaryService
from racing.app.harness.services.track_map import TrackMapService
from racing.app.harness.services.tyres import TyreService
from racing.app.harness.subscriptions import SubscriptionService


@dataclass(frozen=True)
class HarnessServices:
    capabilities: CapabilityService
    subscriptions: SubscriptionService
    tyres: TyreService
    fuel: FuelService
    gaps: GapService
    laps: LapService
    ers: ErsService
    track_map: TrackMapService
    events: EventQueryService
    summary: RaceSummaryService
    pit_rejoin: PitRejoinService

    @classmethod
    def build(
        cls,
        race_repo: RaceRepository,
        sub_repo: SubscriptionRepository,
        *,
        clock: Callable[[], float] = time.time,
        stale_threshold_s: float = 5.0,
        wear_cliff_pct: float | None = None,
    ) -> HarnessServices:
        common: dict[str, Any] = {"clock": clock, "stale_threshold_s": stale_threshold_s}
        subscriptions = SubscriptionService(race_repo, sub_repo)
        tyres = TyreService(race_repo, wear_cliff_pct=wear_cliff_pct, **common)
        fuel = FuelService(race_repo, **common)
        gaps = GapService(race_repo, **common)
        ers = ErsService(race_repo, **common)
        events = EventQueryService(race_repo, **common)
        summary = RaceSummaryService(
            race_repo,
            tyre_service=tyres,
            fuel_service=fuel,
            gap_service=gaps,
            event_query_service=events,
            subscription_service=subscriptions,
            ers_service=ers,
            **common,
        )
        return cls(
            capabilities=CapabilityService(race_repo, **common),
            subscriptions=subscriptions,
            tyres=tyres,
            fuel=fuel,
            gaps=gaps,
            laps=LapService(race_repo, **common),
            ers=ers,
            track_map=TrackMapService(race_repo, **common),
            events=events,
            summary=summary,
            pit_rejoin=PitRejoinService(race_repo, gap_service=gaps, **common),
        )
