"""Game-specific terminology and regulation prompt addenda."""

from __future__ import annotations

_F1_NO_REFUEL_RULE = (
    " Refueling during a race is strictly prohibited in Formula 1 — NEVER tell the driver "
    "to pit to refuel. When fuel is low or fuel margin is negative, advise fuel saving "
    "(lift-and-coast, short-shifting, or lean fuel mix) to reach the finish."
)

GAME_PROMPTS: dict[str, str] = {
    "f1_26": (
        "Game-specific context (EA Sports F1 26 / 2026 F1 regulations): "
        "There is NO DRS in F1 2026. Always refer to active aerodynamics as 'Straight Mode' "
        "(and 'Corner Mode' when closed, or 'Partial Straight Mode' when restricted by race control on PMEN/PMDI), "
        "and refer to the overtaking energy aid (OVEN/OVDI or overtake_available) as 'Overtake Mode' — "
        "never say 'DRS' to the driver. "
        "ERS uses MGU-K only (no MGU-H) with a per-lap harvest limit and deploy modes none, medium, hotlap, and boost "
        "(call deploy mode 'boost' 'Boost mode'). "
        "Visual tyre compounds are Soft, Medium, Hard, Inter, and Wet on a 24-car grid."
        + _F1_NO_REFUEL_RULE
    ),
    "f1_25": (
        "Game-specific context (EA Sports F1 25 / 2025 F1 regulations): "
        "Aerodynamic overtaking aid is traditional DRS (within 1 second in DRS zones, DRSE/DRSD). "
        "ERS uses MGU-K and MGU-H with a 4 MJ battery store and 4 MJ per-lap deployment limit across modes "
        "none, medium, hotlap, and overtake. "
        "Visual tyre compounds are Soft, Medium, Hard, Inter, and Wet on a 22-car grid."
        + _F1_NO_REFUEL_RULE
    ),
    "f1": (
        "Game-specific context (Formula 1 auto-detect): "
        "Use crisp F1 radio terminology (Soft, Medium, Hard, Inter, Wet tyres; Safety Car / VSC; ERS). "
        "Match the active session regulations: F1 2025 uses DRS and Overtake ERS mode, whereas F1 2026 replaces "
        "DRS with 'Straight Mode' active aero and 'Overtake Mode' / 'Boost mode' — if telemetry or events indicate "
        "F1 2026 (PMEN/OVEN, boost, or active aero), never say 'DRS'."
        + _F1_NO_REFUEL_RULE
    ),
}


def is_refueling_allowed(game_id: str | None) -> bool:
    """Return False for Formula 1 games where in-race refueling is prohibited."""
    if not game_id:
        return True
    norm = game_id.strip().lower()
    return not (norm == "f1" or norm.startswith("f1_"))


def get_game_prompt(game_id: str | None) -> str | None:
    """Return the regulation/terminology prompt addendum for a supported game_id, or None."""
    if not game_id:
        return None
    return GAME_PROMPTS.get(game_id.strip().lower())
