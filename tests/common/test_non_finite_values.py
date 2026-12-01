"""Non-finite floats (e.g. AC's +inf sessionTimeLeft in untimed sessions) must never reach an LLM as invalid JSON."""

from __future__ import annotations

import json
import math
import unittest

from racing.app.agent.voice.events import to_llm_json
from racing.sampler.decoders.field_map import FieldSpec


class NonFiniteValueTests(unittest.TestCase):
    def test_bounds_reject_non_finite_floats(self) -> None:
        spec = FieldSpec("graphics", lambda _p, _c: None, min_val=0.0)
        self.assertFalse(spec.accepts(math.inf))
        self.assertFalse(spec.accepts(math.nan))
        self.assertFalse(FieldSpec("graphics", lambda _p, _c: None).accepts(-math.inf))
        self.assertTrue(spec.accepts(1234.5))

    def test_llm_json_replaces_non_finite_with_null(self) -> None:
        payload = {
            "session_time_left_s": math.inf,
            "nested": [{"gap_s": math.nan}, 1.5, (-math.inf, 2)],
            "last_lap_ms": 91234,
        }
        text = to_llm_json(payload)
        self.assertNotIn("Infinity", text)
        self.assertNotIn("NaN", text)
        self.assertEqual(
            json.loads(text),
            {"session_time_left_s": None, "nested": [{"gap_s": None}, 1.5, [None, 2]], "last_lap_ms": 91234},
        )


if __name__ == "__main__":
    unittest.main()
