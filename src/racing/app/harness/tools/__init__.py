"""Tool implementations and default ToolRegistry factory."""

from __future__ import annotations

from racing.app.harness.registry import Tool, ToolRegistry
from racing.app.harness.services import (
    CapabilityService,
    ErsService,
    EventQueryService,
    FuelService,
    GapService,
    LapService,
    RaceSummaryService,
    TrackMapService,
    TyreService,
)
from racing.app.harness.subscriptions import SubscriptionService
from racing.app.harness.tools.capabilities import CapabilitiesTool
from racing.app.harness.tools.ers import ErsStatusTool
from racing.app.harness.tools.events import RecentEventsTool
from racing.app.harness.tools.fuel import FuelTool
from racing.app.harness.tools.gap import GapTool
from racing.app.harness.tools.laps import LapTimesTool
from racing.app.harness.tools.leaderboard import LeaderboardTool
from racing.app.harness.tools.subscriptions import (
    GetEventTypesTool,
    MuteForTool,
    SubscribeTool,
    UnsubscribeTool,
)
from racing.app.harness.tools.summary import RaceSummaryTool
from racing.app.harness.tools.track_map import TrackMapTool
from racing.app.harness.tools.tyres import TyreStatusTool


def build_default_tools(
    *,
    registry: ToolRegistry,
    capability_service: CapabilityService,
    tyre_service: TyreService,
    fuel_service: FuelService,
    gap_service: GapService,
    lap_service: LapService,
    ers_service: ErsService,
    track_map_service: TrackMapService,
    event_query_service: EventQueryService,
    summary_service: RaceSummaryService,
    subscription_service: SubscriptionService,
) -> list[Tool]:
    """Instantiate the standard Phase 2 harness tools."""
    return [
        RaceSummaryTool(summary_service),
        TyreStatusTool(tyre_service),
        FuelTool(fuel_service),
        ErsStatusTool(ers_service),
        LeaderboardTool(gap_service),
        GapTool(gap_service),
        TrackMapTool(track_map_service),
        LapTimesTool(lap_service),
        CapabilitiesTool(capability_service, registry),
        RecentEventsTool(event_query_service),
        GetEventTypesTool(subscription_service),
        SubscribeTool(subscription_service),
        UnsubscribeTool(subscription_service),
        MuteForTool(subscription_service),
    ]


def build_default_registry(
    *,
    capability_service: CapabilityService,
    tyre_service: TyreService,
    fuel_service: FuelService,
    gap_service: GapService,
    lap_service: LapService,
    ers_service: ErsService,
    track_map_service: TrackMapService,
    event_query_service: EventQueryService,
    summary_service: RaceSummaryService,
    subscription_service: SubscriptionService,
) -> ToolRegistry:
    """Create and populate a ToolRegistry with all core and subscription tools."""
    registry = ToolRegistry()
    for tool in build_default_tools(
        registry=registry,
        capability_service=capability_service,
        tyre_service=tyre_service,
        fuel_service=fuel_service,
        gap_service=gap_service,
        lap_service=lap_service,
        ers_service=ers_service,
        track_map_service=track_map_service,
        event_query_service=event_query_service,
        summary_service=summary_service,
        subscription_service=subscription_service,
    ):
        registry.register(tool)
    return registry


__all__ = [
    "CapabilitiesTool",
    "ErsStatusTool",
    "FuelTool",
    "GapTool",
    "GetEventTypesTool",
    "LapTimesTool",
    "LeaderboardTool",
    "MuteForTool",
    "RaceSummaryTool",
    "RecentEventsTool",
    "SubscribeTool",
    "Tool",
    "TrackMapTool",
    "TyreStatusTool",
    "UnsubscribeTool",
    "build_default_registry",
    "build_default_tools",
]
