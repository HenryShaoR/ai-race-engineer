"""get_ers_status in F1 25 and F1 26, gated by capabilities."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from racing.app.harness import LocalHarness
from racing.common.canonical import (
    OwnCarState,
    Provenance,
)
from racing.common.db import apply_migrations, connect_db
from racing.sampler.games.f1.auto import F1_25_SPEC
from tests.support.fakes import FakeClock
from tests.support.synthetic_session import seed_synthetic_session


class ErsToolTests(unittest.TestCase):
    def test_get_ers_status_f1_25_f1_26_and_capability_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. F1 25 session -> player ERS status + compact summary snippet
            db25 = Path(tmp) / "ers_25.db"
            conn25 = connect_db(db25)
            try:
                apply_migrations(conn25)
                caps25 = F1_25_SPEC.build_decoder().capabilities()
                seed_synthetic_session(conn25, game_id="f1_25", capabilities=caps25)
                own25 = OwnCarState(
                    position=4,
                    current_lap=12,
                    ers_deploy_mode="overtake",
                    ers_store_energy_j=2_600_000.0,
                    ers_max_store_energy_j=4_000_000.0,
                    ers_harvested_mguk_j=1_000_000.0,
                    ers_harvested_mguh_j=500_000.0,
                    ers_deployed_this_lap_j=1_200_000.0,
                    ers_max_deploy_per_lap_j=4_000_000.0,
                )
                with conn25:
                    conn25.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, 'own_car', ?, 120.0, 1)",
                        (json.dumps(own25.to_dict()),),
                    )
                    conn25.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_25', 'running')"
                    )
                with LocalHarness.from_db(conn25, clock=FakeClock(initial=120.5)) as h25:
                    self.assertIn("get_ers_status", [t["name"] for t in h25.list_tools()])
                    ers_res = h25.call("get_ers_status", {})
                    self.assertTrue(ers_res.available)
                    assert ers_res.data is not None
                    self.assertEqual(ers_res.data["store_pct"], 65.0)
                    self.assertEqual(ers_res.data["store_energy_mj"], 2.6)
                    self.assertEqual(ers_res.data["deploy_mode"], "overtake")
                    self.assertEqual(ers_res.data["deployed_this_lap_mj"], 1.2)
                    self.assertEqual(ers_res.data["deploy_remaining_this_lap_mj"], 2.8)
                    self.assertEqual(ers_res.data["deploy_remaining_this_lap_pct"], 70.0)
                    self.assertEqual(ers_res.data["harvested_mguk_mj"], 1.0)
                    self.assertEqual(ers_res.data["harvested_mguh_mj"], 0.5)
                    self.assertEqual(ers_res.data["harvested_total_mj"], 1.5)
                    self.assertNotIn("harvest_limit_per_lap_mj", ers_res.data)
                    self.assertNotIn("overtake_available", ers_res.data)

                    sum_res = h25.call("get_race_summary", {})
                    self.assertTrue(sum_res.available)
                    assert sum_res.data is not None
                    self.assertEqual(
                        sum_res.data["ers"],
                        {"available": True, "store_pct": 65.0, "deploy_mode": "overtake"},
                    )
            finally:
                conn25.close()

            # 2. F1 26 session -> includes harvest limit & overtake status
            db26 = Path(tmp) / "ers_26.db"
            conn26 = connect_db(db26)
            try:
                apply_migrations(conn26)
                seed_synthetic_session(
                    conn26,
                    game_id="f1_26",
                    capabilities={
                        "session.session_type": Provenance.NATIVE,
                        "own_car.ers_store_energy_j": Provenance.NATIVE,
                    },
                )
                own26 = OwnCarState(
                    position=1,
                    current_lap=5,
                    ers_deploy_mode="boost",
                    ers_store_energy_j=3_600_000.0,
                    ers_max_store_energy_j=4_000_000.0,
                    ers_harvested_mguk_j=2_000_000.0,
                    ers_harvested_mguh_j=1_500_000.0,
                    ers_deployed_this_lap_j=800_000.0,
                    ers_max_deploy_per_lap_j=4_000_000.0,
                    ers_harvest_limit_per_lap_j=8_500_000.0,
                    overtake_available=True,
                    overtake_active=False,
                )
                with conn26:
                    conn26.execute(
                        "INSERT INTO current_state (session_id, domain, payload, updated_at, seq) VALUES (1, 'own_car', ?, 120.0, 1)",
                        (json.dumps(own26.to_dict()),),
                    )
                    conn26.execute(
                        "INSERT OR REPLACE INTO heartbeat (id, updated_at, game_id, status) VALUES (1, 120.0, 'f1_26', 'running')"
                    )
                with LocalHarness.from_db(conn26, clock=FakeClock(initial=120.5)) as h26:
                    res26 = h26.call("get_ers_status", {})
                    self.assertTrue(res26.available)
                    assert res26.data is not None
                    self.assertEqual(res26.data["harvest_limit_per_lap_mj"], 8.5)
                    self.assertEqual(res26.data["harvest_remaining_this_lap_mj"], 5.0)
                    self.assertIs(res26.data["overtake_available"], True)
                    self.assertIs(res26.data["overtake_active"], False)
                    sum26 = h26.call("get_race_summary", {})
                    assert sum26.data is not None
                    self.assertIs(sum26.data["ers"]["overtake_available"], True)
            finally:
                conn26.close()

            # 3. Non-ERS game (missing capability) -> hidden from list_tools & unavailable
            db_no = Path(tmp) / "no_ers.db"
            conn_no = connect_db(db_no)
            try:
                apply_migrations(conn_no)
                seed_synthetic_session(
                    conn_no,
                    game_id="acc",
                    capabilities={"session.session_type": Provenance.NATIVE},
                )
                with LocalHarness.from_db(conn_no, clock=FakeClock(initial=120.0)) as h_no:
                    self.assertNotIn("get_ers_status", [t["name"] for t in h_no.list_tools()])
                    res_no = h_no.call("get_ers_status", {})
                    self.assertFalse(res_no.available)
                    sum_no = h_no.call("get_race_summary", {})
                    assert sum_no.data is not None
                    self.assertFalse(sum_no.data["ers"]["available"])
            finally:
                conn_no.close()
