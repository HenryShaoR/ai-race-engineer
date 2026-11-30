"""combine_compounds: the car's compound from its four corners."""

from __future__ import annotations

import pytest

from racing.common.canonical import combine_compounds


@pytest.mark.parametrize(("corners", "car"), [
    (("Soft", "Soft", "Soft", "Soft"), "Soft"),
    ((None, None, None, None), None),
    (("Soft", None, "Soft", None), "Soft"),  # unknown corners are ignored while the rest agree
    (("Medium", "Medium", "Soft", "Soft"), "Medium/Soft"),
    (("Soft", "Medium", "Hard", "Wet"), "FL Soft, FR Medium, RL Hard, RR Wet"),
    (("Soft", "Soft", "Soft", "Wet"), "FL Soft, FR Soft, RL Soft, RR Wet"),
    (("Soft", None, "Hard", "Hard"), "FL Soft, FR ?, RL Hard, RR Hard"),
])
def test_combine_compounds(corners: tuple, car: str | None) -> None:
    assert combine_compounds(*corners) == car
