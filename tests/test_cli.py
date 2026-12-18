"""CLI and interactive shell tests."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from iawscan import cli


def _run_cli(argv: list[str], stdin_text: str | None = None) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        if stdin_text is not None:
            fake_in = io.StringIO(stdin_text)
            with mock.patch.object(cli.sys, "stdin", fake_in):
                code = cli.main(argv)
        else:
            code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class CLITests(unittest.TestCase):
    def test_ecus_tests_adjusts_and_list_params(self) -> None:
        code, out, _ = _run_cli(["ecus", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual({e["id"] for e in data}, {"iaw16f", "iaw18f", "iaw18fd", "iaw8f_68", "iaw04k", "code"})

        code, out, _ = _run_cli(["tests", "--ecu", "iaw18fd"])
        self.assertEqual(code, 0)
        self.assertIn("fuel-pump", out)

        code, out, _ = _run_cli(["adjusts", "--ecu", "iaw16f"])
        self.assertEqual(code, 0)
        self.assertIn("trim-set", out)

        code, out, _ = _run_cli(["live", "--list-params", "--ecu", "iaw18fd"])
        self.assertEqual(code, 0)
        self.assertIn("water_temp", out)

    def test_sim_flag_both_positions_and_json_outputs(self) -> None:
        for argv in (
            ["--sim", "info", "--json"],
            ["info", "--sim", "--json"],
            ["--sim", "diagnose", "--json"],
            ["--sim", "codes", "--json"],
        ):
            code, out, _ = _run_cli(argv)
            self.assertEqual(code, 0, argv)
            payload = json.loads(out)
            self.assertTrue(isinstance(payload, dict))

        code, out, _ = _run_cli(["--sim", "live", "--params", "rpm,battery", "--count", "2", "--interval", "0", "--json"])
        self.assertEqual(code, 0)
        lines = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual([v["key"] for v in lines[0]["values"]], ["rpm", "battery"])

    def test_sim_active_commands_and_recording(self) -> None:
        code, out, _ = _run_cli(["--sim", "test", "fuel-pump", "--yes", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "demo")

        code, out, _ = _run_cli(["--sim", "adjust", "trim-reset", "--yes", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "demo")

        code, out, _ = _run_cli(["--sim", "adjust", "trim-set", "--ecu", "iaw16f", "--value", "130", "--yes", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["outcome"], "demo")

        code, out, _ = _run_cli(["--sim", "clear", "--yes", "--force", "--verify", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["cleared"])
        self.assertIn("after", payload)

        with tempfile.TemporaryDirectory() as tmp:
            code, _, _ = _run_cli(["live", "--sim", "--count", "2", "--interval", "0", "--record", tmp])
            self.assertEqual(code, 0)
            subdirs = list(Path(tmp).iterdir())
            self.assertEqual(len(subdirs), 1)
            self.assertTrue((subdirs[0] / "data.csv").is_file())

    def test_non_tty_safety_refusal_for_real_write_commands(self) -> None:
        # Fake non-tty stdin and verify confirmation refusal happens before opening any serial port.
        fake_in = io.StringIO("")
        fake_in.isatty = lambda: False  # type: ignore[method-assign]
        with mock.patch.object(cli.sys, "stdin", fake_in):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(["test", "fuel-pump"])
            self.assertEqual(code, 1)
            self.assertIn("Refusing", stderr.getvalue())

            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(["adjust", "trim-set", "--ecu", "iaw16f"])
            self.assertEqual(code, 2)
            self.assertIn("requires --value", stderr.getvalue())

    def test_interactive_shell_scripted(self) -> None:
        script = "info\ncodes\nlive rpm,battery\ntests\ntest fuel-pump\nadjusts\nadjust trim-reset\nquit\n"
        code, out, err = _run_cli(["--sim", "shell"], stdin_text=script)
        self.assertEqual(code, 0, err)
        self.assertIn("SIMULATION", out)
        self.assertIn("Engine Speed", out)
        self.assertIn("[DEMO]", out)

    def test_cli_blocks_real_clear_and_test_when_engine_running_unless_forced(self) -> None:
        from tests.test_pty_protocol import FakeECU

        with FakeECU("iaw18fd") as fake:
            fake.values[0x30] = 0x01  # TPS active fault
            fake.values[0x36] = 0x02  # Engine Running = Yes
            fake.values[0x0A] = 215   # 13.81 V

            code, _, err = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw18fd", "--wait", "0", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("engine is currently running", err.lower())
            self.assertNotIn(0x84, fake.requests)

            code, _, err = _run_cli(["test", "fuel-pump", "--port", fake.port_name, "--ecu", "iaw18fd", "--wait", "0", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("engine is currently running", err.lower())
            self.assertNotIn(0x80, fake.requests)

            # Explicit --force overrides the engine-running guard.
            code, out, _ = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw18fd", "--wait", "0", "--yes", "--force", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["cleared"])
            self.assertIn(0x84, fake.requests)

            # Critically low battery (< 11.0 V) blocks clear unless --force is passed.
            fake.requests.clear()
            fake.values[0x36] = 0x00
            fake.values[0x0A] = 165  # ~10.60 V
            code, _, err = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw18fd", "--wait", "0", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("critically low", err.lower())
            self.assertNotIn(0x84, fake.requests)

            # Mismatched ECU ISO blocks clear unless --force is passed.
            fake.values[0x0A] = 215
            fake.announced_iso = bytes.fromhex("55CE858394BF")  # IAW-04K ISO
            code, _, err = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw18fd", "--wait", "0", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("incompatible", err.lower())
            self.assertNotIn(0x84, fake.requests)

    def test_iaw04k_rpm_blocks_write_when_engine_running(self) -> None:
        from tests.test_pty_protocol import FakeECU

        with FakeECU("iaw04k") as fake:
            fake.values[0x0A] = 215  # ~13.5 V
            # dec_periode(30_000_000): 30000 -> 1000 RPM
            fake.values[0x01] = 0x75
            fake.values[0x02] = 0x30
            fake.values[0x0F] = 0x01

            code, _, err = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw04k", "--wait", "0", "--yes"])
            self.assertEqual(code, 1)
            self.assertIn("1000 rpm", err.lower())
            self.assertNotIn(0x86, fake.requests)

            # Engine stopped (0x0000 -> 0 RPM) allows clear.
            fake.values[0x01] = 0x00
            fake.values[0x02] = 0x00
            code, out, _ = _run_cli(["clear", "--port", fake.port_name, "--ecu", "iaw04k", "--wait", "0", "--yes", "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["cleared"])
            self.assertIn(0x86, fake.requests)

    def test_auto_ecu_enforces_exact_key_confirmation_for_hazardous_test(self) -> None:
        from unittest.mock import patch
        from tests.test_pty_protocol import FakeECU

        class _TtyStringIO(io.StringIO):
            def isatty(self) -> bool:
                return True

        with FakeECU("iaw04k") as fake:
            fake.announce_iso_after_open = True
            fake.values[0x0A] = 215
            fake.values[0x01] = 0x00
            fake.values[0x02] = 0x00

            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch("sys.stdin", _TtyStringIO("yes\n")), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(["test", "injector1", "--port", fake.port_name, "--ecu", "auto", "--wait", "1"])
            self.assertEqual(code, 1)
            self.assertIn("WARNING:", stderr.getvalue())
            self.assertIn("Cancelled.", stdout.getvalue())
            self.assertNotIn(0x8C, fake.requests)

    def test_cli_raw_blocks_high_bytes_without_unsafe(self) -> None:
        code, _, err = _run_cli(["--sim", "raw", "AA"])
        self.assertEqual(code, 2)
        self.assertIn("0xAA", err)

        code, out, _ = _run_cli(["--sim", "raw", "30"])
        self.assertEqual(code, 0)
        self.assertIn("TX 0x30", out)

        code, out, _ = _run_cli(["--sim", "raw", "--unsafe", "--yes", "AA"])
        self.assertEqual(code, 0)
        self.assertIn("TX 0xAA", out)


if __name__ == "__main__":
    unittest.main()
