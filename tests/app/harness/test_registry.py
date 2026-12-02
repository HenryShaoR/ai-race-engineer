"""ToolRegistry: tool definitions in each function-calling dialect."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import Provenance
from racing.common.db import apply_migrations, connect_db
from tests.support.synthetic_session import seed_synthetic_session


class RegistryTests(unittest.TestCase):
    def test_provider_schema_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "schemas.db"
            conn = connect_db(db_path)
            try:
                apply_migrations(conn)
                seed_synthetic_session(
                    conn,
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "fuel.fuel_in_tank_kg": Provenance.NATIVE,
                        "own_car.current_lap": Provenance.NATIVE,
                        "own_car.ers_store_energy_j": Provenance.NATIVE,
                        "standings.entries": Provenance.NATIVE,
                    },
                )
                with LocalHarness.from_db(conn) as harness:
                    openai_defs = harness.list_tools("openai")
                    self.assertTrue(all(d["type"] == "function" and "function" in d for d in openai_defs))
                    rt_defs = harness.list_tools("openai_realtime")
                    self.assertTrue(all(d["type"] == "function" and "name" in d for d in rt_defs))
                    gemini_defs = harness.list_tools("gemini")
                    self.assertTrue(all("name" in d and "description" in d for d in gemini_defs))
                    forbidden_gemini = {"additionalProperties", "default", "minimum", "maximum", "$schema"}

                    def _walk_schema(obj: object) -> list[str]:
                        found: list[str] = []
                        if isinstance(obj, dict):
                            for k, v in obj.items():
                                if k in forbidden_gemini:
                                    found.append(k)
                                found.extend(_walk_schema(v))
                        elif isinstance(obj, list):
                            for item in obj:
                                found.extend(_walk_schema(item))
                        return found

                    self.assertEqual(_walk_schema(gemini_defs), [])
                    for d in gemini_defs:
                        if "parameters" in d:
                            self.assertTrue(d["parameters"].get("properties"), msg=d)
                    no_arg_defs = {d["name"]: d for d in gemini_defs}
                    self.assertNotIn("parameters", no_arg_defs["get_race_summary"])
                    self.assertNotIn("parameters", no_arg_defs["get_ers_status"])
                    self.assertIn("parameters", no_arg_defs["get_recent_events"])
                    self.assertIn("parameters", no_arg_defs["get_lap_times"])
                    self.assertIn("last_n", no_arg_defs["get_lap_times"]["parameters"]["properties"])
                    self.assertIn("parameters", no_arg_defs["get_track_map"])
                    self.assertIn("nearby_only", no_arg_defs["get_track_map"]["parameters"]["properties"])
                    anthropic_defs = harness.list_tools("anthropic")
                    self.assertTrue(all("name" in d and "input_schema" in d for d in anthropic_defs))
                    with self.assertRaises(ValueError):
                        harness.list_tools("unknown_provider")
            finally:
                conn.close()
