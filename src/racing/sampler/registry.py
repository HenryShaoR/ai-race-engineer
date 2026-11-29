"""GameRegistry: the supported games, by game_id."""

from __future__ import annotations

from racing.sampler.game_spec import GameSpec
from racing.sampler.games.ac.ac import AC_SPEC
from racing.sampler.games.ac.acc import ACC_SPEC
from racing.sampler.games.ams2.ams2 import AMS2_SPEC
from racing.sampler.games.f1.auto import F1_25_SPEC, F1_26_SPEC, F1_AUTO_SPEC
from racing.sampler.games.rf2.lmu import LMU_SPEC
from racing.sampler.games.rf2.rf2 import RF2_SPEC

GAME_SPECS: tuple[GameSpec, ...] = (
    F1_AUTO_SPEC,
    F1_25_SPEC,
    F1_26_SPEC,
    AC_SPEC,
    ACC_SPEC,
    RF2_SPEC,
    LMU_SPEC,
    AMS2_SPEC,
)


class GameRegistry:
    """Registry of supported games."""

    def __init__(self, specs: tuple[GameSpec, ...] = ()) -> None:
        self._specs: dict[str, GameSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: GameSpec) -> None:
        self._specs[spec.game_id] = spec

    def get(self, game_id: str) -> GameSpec:
        if game_id not in self._specs:
            available = ", ".join(sorted(self._specs)) or "none"
            raise KeyError(f"Unknown game_id {game_id!r} (registered: {available})")
        return self._specs[game_id]

    def specs(self) -> list[GameSpec]:
        """The registered specs in registration order."""
        return list(self._specs.values())

    def list_games(self) -> list[str]:
        return sorted(self._specs)


def default_registry() -> GameRegistry:
    return GameRegistry(GAME_SPECS)
