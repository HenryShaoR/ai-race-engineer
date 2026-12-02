"""Config fields typed with a StrEnum read their value case- and space-insensitively."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import pytest

from racing.common.config import from_mapping


class Colour(StrEnum):
    RED = "red"
    BLUE = "blue"


@dataclass
class Section:
    colour: Colour = Colour.RED


def test_an_enum_field_reads_its_member() -> None:
    assert from_mapping(Section, {"colour": " Blue "}, "config.paint").colour is Colour.BLUE
    assert from_mapping(Section, {}, "config.paint").colour is Colour.RED


def test_an_unknown_value_names_the_choices() -> None:
    with pytest.raises(ValueError, match=r"Invalid paint.colour 'green'; expected one of \['blue', 'red'\]"):
        from_mapping(Section, {"colour": "green"}, "config.paint")
    with pytest.raises(ValueError, match="Invalid paint.colour 'None'"):
        from_mapping(Section, {"colour": None}, "config.paint")
