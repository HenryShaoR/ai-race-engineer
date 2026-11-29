"""Tool implementations and default ToolRegistry factory."""

from __future__ import annotations

from racing.app.harness.registry import Tool, ToolRegistry
from racing.app.harness.services.bundle import HarnessServices
from racing.app.harness.tools.capabilities import CapabilitiesTool
from racing.app.harness.tools.ers import ErsStatusTool
from racing.app.harness.tools.events import RecentEventsTool
from racing.app.harness.tools.fuel import FuelTool
from racing.app.harness.tools.gap import GapTool
from racing.app.harness.tools.laps import LapTimesTool
from racing.app.harness.tools.leaderboard import LeaderboardTool
from racing.app.harness.tools.pit_rejoin import PitRejoinTool
from racing.app.harness.tools.subscriptions import (
    GetEventTypesTool,
    MuteForTool,
    SubscribeTool,
    UnsubscribeTool,
)
from racing.app.harness.tools.summary import RaceSummaryTool
from racing.app.harness.tools.track_map import TrackMapTool
from racing.app.harness.tools.tyres import TyreStatusTool


def build_default_registry(services: HarnessServices) -> ToolRegistry:
    """A ToolRegistry holding every harness tool."""
    registry = ToolRegistry()
    for tool in (
        RaceSummaryTool(services.summary),
        TyreStatusTool(services.tyres),
        FuelTool(services.fuel),
        ErsStatusTool(services.ers),
        LeaderboardTool(services.gaps),
        GapTool(services.gaps),
        PitRejoinTool(services.pit_rejoin),
        TrackMapTool(services.track_map),
        LapTimesTool(services.laps),
        CapabilitiesTool(services.capabilities, registry),
        RecentEventsTool(services.events),
        GetEventTypesTool(services.subscriptions),
        SubscribeTool(services.subscriptions),
        UnsubscribeTool(services.subscriptions),
        MuteForTool(services.subscriptions),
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
    "PitRejoinTool",
    "MuteForTool",
    "RaceSummaryTool",
    "RecentEventsTool",
    "SubscribeTool",
    "Tool",
    "TrackMapTool",
    "TyreStatusTool",
    "UnsubscribeTool",
    "build_default_registry",
]
