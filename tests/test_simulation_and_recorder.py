"""Tests for simulation mode across all ECUs and SessionRecorder artifacts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from iawscan import ActiveOutcome, ECUS, connect


class SimulationAndRecorderTests(unittest.TestCase):
    def test_simulation_all_ecus(self) -> None:
        for ecu_id, profile in ECUS.items():
            with self.subTest(ecu=ecu_id):
                with connect(ecu=ecu_id, simulate=True) as session:
                    self.assertTrue(session.is_simulation)
                    self.assertEqual(session.ecu.id, ecu_id)

                    summary = session.diagnose()
                    self.assertEqual(len(summary.live.values), len(profile.parameters))
                    self.assertGreater(len(summary.notes), 0)

                    clr, after = session.clear_fault_codes(verify=True)
                    self.assertEqual(clr.outcome, ActiveOutcome.DEMO)
                    self.assertIsNotNone(after)

                    if profile.active_tests:
                        t_res = session.run_test(profile.active_tests[0])
                        self.assertEqual(t_res.outcome, ActiveOutcome.DEMO)

                    if profile.adjustments:
                        adj = profile.adjustments[0]
                        val = 128 if adj.kind == "onebyte" else None
                        a_res = session.run_adjustment(adj, value=val)
                        self.assertEqual(a_res.outcome, ActiveOutcome.DEMO)

    def test_session_recorder_writes_header_events_and_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with connect(ecu="iaw18fd", simulate=True, record_dir=tmp) as session:
                rec = session.recorder
                self.assertIsNotNone(rec)
                assert rec is not None
                rec_dir = Path(rec.directory)

                session.start_recording()
                session.read_live_values()
                session.read_live_values(["rpm", "battery"])
                session.stop_recording()
                session.read_fault_codes()
                session.run_test("fuel-pump")
                session.run_adjustment("trim-reset")
                session.clear_fault_codes()

            header = json.loads((rec_dir / "session.json").read_text(encoding="utf-8"))
            self.assertEqual(header["format_version"], 1)
            self.assertEqual(header["ecu_id"], "iaw18fd")
            self.assertTrue(header["simulation"])
            self.assertIsNotNone(header["ended_utc"])
            self.assertEqual(header["data_rows"], 2)
            self.assertEqual(len(header["columns"]), len(ECUS["iaw18fd"].parameters))

            events = [
                json.loads(line)
                for line in (rec_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            event_types = [e["type"] for e in events]
            for expected in (
                "connected",
                "data_started",
                "data_stopped",
                "faults_read",
                "actuator_test",
                "adjustment",
                "clear_codes",
                "disconnected",
            ):
                self.assertIn(expected, event_types)

            csv_lines = (rec_dir / "data.csv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(csv_lines), 3)
            self.assertTrue(csv_lines[0].startswith("t_s;utc;Engine Speed [RPM];"))
            self.assertEqual(len(csv_lines[0].split(";")), 2 + len(ECUS["iaw18fd"].parameters))


if __name__ == "__main__":
    unittest.main()
