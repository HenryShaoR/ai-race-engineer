"""Per-game rules, terminology prompts, and strategy constants used by the app process.

This is the single app-side place for game-specific knowledge. The sampler keeps its own
game-specific code (packet/struct layouts and field maps under sampler/games/), and
capabilities are derived from those field maps per session, so they are not repeated here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GameRules:
    """App-side behaviour that differs per game."""

    game_id: str
    prompt: str | None = None
    refueling_allowed: bool = True
    # Canonical wear_pct at which tyres are considered finished (laps-to-cliff target).
    tyre_wear_cliff_pct: float = 75.0
    # The config section with this game's own settings (sampler.games.<section>), if it has one.
    config_section: str | None = None
    # How the game is named to people (the GUI); the id stays the config and DB value.
    display_name: str | None = None
    # Rough pit-stop costs, used only when this session has no stop to measure: time lost driving
    # the pit lane instead of the track, and time stood in the box for a tyre change.
    pit_lane_loss_s: float = 20.0
    pit_stop_s: float = 15.0

    @property
    def tyre_warning_pct(self) -> float:
        """Wear at which the driver is warned that the cliff is near."""
        return self.tyre_wear_cliff_pct * TYRE_WARNING_FRACTION_OF_CLIFF


# The tyre-wear warning comes at this share of the game's wear cliff.
TYRE_WARNING_FRACTION_OF_CLIFF = 0.8


# Trend bands as estimated laps of tyre life (cliff / wear rate). These reproduce the original
# F1 bands (2.0 and 4.5 %/lap against a 75 % cliff) and scale to any game's cliff.
LOW_DEG_MIN_LAPS = 37.5
MODERATE_DEG_MIN_LAPS = 75.0 / 4.5


_F1_NO_REFUEL_RULE = (
    " Refueling during a race is strictly prohibited in Formula 1 — NEVER tell the driver "
    "to pit to refuel. When fuel is low or fuel margin is negative, advise fuel saving "
    "(lift-and-coast, short-shifting, or lean fuel mix) to reach the finish."
)


# ACC has other cars only when the UDP broadcasting API is enabled; the leaderboard and gap
# tools are offered exactly when that data exists.
_ACC_OTHER_CARS = (
    " Other cars and lap validity come from ACC's broadcasting API: use the leaderboard and gap "
    "tools when they are offered. If they are not offered (broadcasting disabled), there is no "
    "data about rivals, so never guess their positions or gaps — say the data is not available."
)

# AC has other cars only with the AiRaceEngineer in-game app running.
_AC_OTHER_CARS = (
    " Other cars and lap validity come from the AiRaceEngineer in-game app: use the leaderboard "
    "and gap tools when they are offered. If they are not offered or report no data, there is "
    "no data about rivals, so never guess their positions or gaps — say the data is not available."
)

# rF2 and LMU only report that a penalty is pending, not its kind.
_RF2_FAMILY_PENALTIES = (
    " Penalties: the game reports that a penalty is pending but not whether it is a "
    "drive-through or a stop-and-go, so never name the type or a time unless an event says so; "
    "tell the driver to serve it in the pit lane as shown on their in-car display."
)

GAMES: dict[str, GameRules] = {
    # The sampler picks the running game by its process; sessions record the game it found.
    "auto": GameRules(game_id="auto", display_name="Detect automatically (the running game)"),
    "f1_26": GameRules(
        game_id="f1_26",
        pit_lane_loss_s=18.0,
        pit_stop_s=2.5,
        display_name="F1 26",
        config_section="f1",
        refueling_allowed=False,
        prompt=(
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
    ),
    "f1_25": GameRules(
        game_id="f1_25",
        pit_lane_loss_s=18.0,
        pit_stop_s=2.5,
        display_name="F1 25",
        config_section="f1",
        refueling_allowed=False,
        prompt=(
            "Game-specific context (EA Sports F1 25 / 2025 F1 regulations): "
            "Aerodynamic overtaking aid is traditional DRS (within 1 second in DRS zones, DRSE/DRSD). "
            "ERS uses MGU-K and MGU-H with a 4 MJ battery store and 4 MJ per-lap deployment limit across modes "
            "none, medium, hotlap, and overtake. "
            "Visual tyre compounds are Soft, Medium, Hard, Inter, and Wet on a 22-car grid."
            + _F1_NO_REFUEL_RULE
        ),
    ),
    "f1": GameRules(
        game_id="f1",
        pit_lane_loss_s=18.0,
        pit_stop_s=2.5,
        display_name="F1 25 / F1 26 (detect automatically)",
        config_section="f1",
        refueling_allowed=False,
        prompt=(
            "Game-specific context (Formula 1 auto-detect): "
            "Use crisp F1 radio terminology (Soft, Medium, Hard, Inter, Wet tyres; Safety Car / VSC; ERS). "
            "Match the active session regulations: F1 2025 uses DRS and Overtake ERS mode, whereas F1 2026 replaces "
            "DRS with 'Straight Mode' active aero and 'Overtake Mode' / 'Boost mode' — if telemetry or events indicate "
            "F1 2026 (PMEN/OVEN, boost, or active aero), never say 'DRS'."
            + _F1_NO_REFUEL_RULE
        ),
    ),
    "ac": GameRules(
        game_id="ac",
        pit_lane_loss_s=20.0,
        pit_stop_s=15.0,
        display_name="Assetto Corsa",
        config_section="ac",
        # AC's wear is tiny on the canonical scale (100 - tyreWear); tyres are finished at ~5 %.
        tyre_wear_cliff_pct=5.0,
        prompt=(
            "Game-specific context (Assetto Corsa): cars and series vary, so use neutral racing "
            "terminology. Refuelling is allowed during pit stops. Tyre wear is reported as percent "
            "worn on AC's scale, where about 5 % means the tyres are finished."
            + _AC_OTHER_CARS
        ),
    ),
    "acc": GameRules(
        game_id="acc",
        pit_lane_loss_s=25.0,
        pit_stop_s=30.0,
        display_name="Assetto Corsa Competizione",
        config_section="acc",
        prompt=(
            "Game-specific context (Assetto Corsa Competizione, GT3/GT4 racing): use GT radio "
            "terminology — TC and ABS levels, engine map, brake bias, tyre sets, dry and wet "
            "compounds, drive-through and stop-and-go penalties, mandatory pit stops. Refuelling is "
            "allowed during pit stops. Tyre wear is not available (use tyre temperatures, pressures "
            "and brake pad life in mm instead); local yellows are reported per sector."
            + _ACC_OTHER_CARS
        ),
    ),
    "rf2": GameRules(
        game_id="rf2",
        pit_lane_loss_s=25.0,
        pit_stop_s=30.0,
        display_name="rFactor 2",
        # Estimate: canonical wear is (1 - mWear) * 100; a USF 2000 wore ~1.2 %/lap at Zandvoort.
        tyre_wear_cliff_pct=35.0,
        prompt=(
            "Game-specific context (rFactor 2): cars and series vary, so use neutral racing "
            "terminology. Refuelling is allowed during pit stops. Tyre wear is percent worn "
            "(0 = new); small numbers are normal. Local yellows are reported per sector and a "
            "full-course caution is reported as a safety car. Gaps and the leaderboard come from "
            "the game's own timing." + _RF2_FAMILY_PENALTIES
        ),
    ),
    "lmu": GameRules(
        game_id="lmu",
        pit_lane_loss_s=25.0,
        pit_stop_s=30.0,
        display_name="Le Mans Ultimate",
        config_section="lmu",
        # Estimate: a Hypercar wore ~0.6 %/lap at Bahrain; endurance stints run long.
        tyre_wear_cliff_pct=35.0,
        prompt=(
            "Game-specific context (Le Mans Ultimate, WEC multi-class endurance: Hypercar, LMP2, "
            "LMGT3): use endurance radio terminology. Virtual energy (VE) is the stint limit for "
            "most cars and usually runs out before fuel: when get_fuel_status reports energy, "
            "plan stints and pit windows on the limiting resource it names, and talk about energy "
            "per lap and energy saving (lift and coast), not only fuel. Pit stops refuel and "
            "refill energy; tyre compounds are Soft, Medium, Hard and Wet. Track limits build "
            "penalty points (a penalty follows at the limit reported in the event). Expect "
            "frequent blue flags from faster classes: hold the line and let them by. Local "
            "yellows are per sector; full-course yellows and safety cars are reported as a "
            "safety car." + _RF2_FAMILY_PENALTIES
        ),
    ),
    "ams2": GameRules(
        game_id="ams2",
        pit_lane_loss_s=20.0,
        pit_stop_s=15.0,
        display_name="Automobilista 2",
        prompt=(
            "Game-specific context (Automobilista 2): cars range from karts and historic single-"
            "seaters to GT and prototypes, so use neutral racing terminology. Refuelling is "
            "allowed during pit stops. Penalties name their kind (drive-through or stop-and-go). "
            "Cutting the track or poor driving earns black-and-white flag warnings; after enough "
            "warnings the game gives a drive-through, and more can lead to disqualification, so "
            "after a warning tell the driver to keep it clean and to serve any penalty promptly. "
            "There are no per-sector flags: yellow and double yellow are what the driver is "
            "shown, and full-course cautions are reported as a safety car. Rival gaps are "
            "estimated from track position, so treat small gaps as approximate."
        ),
    ),
}


def _norm(game_id: str | None) -> str | None:
    return game_id.strip().lower() if game_id else None


def rules_for(game_id: str | None) -> GameRules:
    """Return the rules for game_id; F1 variants fall back to 'f1', unknown games to defaults."""
    norm = _norm(game_id)
    if norm is None:
        return GameRules(game_id="unknown")
    if norm in GAMES:
        return GAMES[norm]
    if norm.startswith("f1_"):
        return GAMES["f1"]
    return GameRules(game_id=norm)


def display_name(game_id: str | None) -> str:
    """The game's name for people (the id itself for a game without one)."""
    norm = _norm(game_id)
    rules = GAMES.get(norm) if norm else None
    return (rules.display_name if rules and rules.display_name else None) or (game_id or "Unknown game")


def config_section_for(game_id: str | None) -> str | None:
    """The ``sampler.games`` section holding ``game_id``'s settings (f1_25 -> f1), or None."""
    norm = _norm(game_id)
    return GAMES[norm].config_section if norm in GAMES else None


def tyre_warning_pct(game_id: str | None) -> float:
    """Wear at which the driver is warned that the game's tyre cliff is near."""
    return rules_for(game_id).tyre_warning_pct


def is_refueling_allowed(game_id: str | None) -> bool:
    """Return False for games where in-race refueling is prohibited (Formula 1)."""
    return rules_for(game_id).refueling_allowed


def get_game_prompt(game_id: str | None) -> str | None:
    """Return the regulation/terminology prompt addendum for a supported game_id, or None."""
    return rules_for(game_id).prompt
