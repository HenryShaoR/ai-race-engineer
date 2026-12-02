"""racing-harness: tools, calls and events against a replay."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from racing.cli.harness import main as harness_cli
from tests.support.f1 import build_f1_replay_fixture


class HarnessCliTests(unittest.TestCase):
    def test_cli_tools_call_and_events_with_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "cli.rec"
            build_f1_replay_fixture(rec_path)
            cfg_path = Path(tmp) / "replay.yaml"
            cfg_path.write_text("sampler:\n  game_id: f1\n", encoding="utf-8")

            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--replay", str(rec_path), "--json", "tools", "--provider", "openai"])
                self.assertEqual(rc, 0)
                tools_out = json.loads(stdout.getvalue())
                self.assertGreaterEqual(len(tools_out), 10)

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli(["--replay", str(rec_path), "--json", "call", "get_gap_to", "--arg", "target=ahead"])
                self.assertEqual(rc, 0)
                gap_out = json.loads(stdout.getvalue())
                self.assertTrue(gap_out["available"])
                self.assertEqual(gap_out["data"]["target"]["driver_name"], "Leclerc")

                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli([
                        "--replay",
                        str(rec_path),
                        "--json",
                        "events",
                        "--unsubscribe",
                        "yellow_flag",
                    ])
                self.assertEqual(rc, 0)
                events_out = json.loads(stdout.getvalue())
                ev_types = [e["type"] for e in events_out]
                self.assertNotIn("yellow_flag", ev_types)
                self.assertIn("low_fuel", ev_types)
                self.assertIn("race_finished", ev_types)

            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    harness_cli(["--config", str(cfg_path), "tools"])

    def test_cli_max_ticks_partial_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_path = Path(tmp) / "partial_cli.rec"
            build_f1_replay_fixture(rec_path)
            cfg_path = Path(tmp) / "partial_replay.yaml"
            cfg_path.write_text("sampler:\n  game_id: f1\n", encoding="utf-8")
            stdout = io.StringIO()
            with mock.patch("racing.common.config.CONFIG_PATH", cfg_path):
                with contextlib.redirect_stdout(stdout):
                    rc = harness_cli([
                        "--replay",
                        str(rec_path),
                        "--max-ticks",
                        "4",
                        "--json",
                        "call",
                        "get_race_summary",
                    ])
            self.assertEqual(rc, 0)
            res = json.loads(stdout.getvalue())
            self.assertTrue(res["available"])
            self.assertEqual(res["data"]["session"]["current_lap"], 2)
