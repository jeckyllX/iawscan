"""Linux pseudo-terminal protocol tests mirroring IES_3.Tests/LinuxSerialTests.cs."""

from __future__ import annotations

import os
import select
import threading
import time
import unittest

from iawscan import (
    ActiveOutcome,
    CableCondition,
    CableNotAnsweringError,
    CommunicationLostError,
    UnknownECUError,
    connect,
    test_cable,
)


class FakeECU:
    """Emulated K-line + ECU behind a Linux pseudo-terminal."""

    def __init__(self, ecu_type: str = "iaw18fd") -> None:
        self.ecu_type = ecu_type
        self.master_fd, self.slave_fd = os.openpty()
        self.port_name = os.ttyname(self.slave_fd)

        self.announce_iso_after_open = False
        self.announced_iso = self._default_iso(ecu_type)
        self.codric = b"6160206301"
        self.is_off = False
        self.cable_has_no_power = False
        self.garble_echo = False
        self.has_immo = ecu_type != "iaw04k"
        self.active_result_byte: int | None = 0xFF
        self.reject_active_init = False
        self.reject_command: int | None = None
        self.values: dict[int, int] = {}
        self.requests: list[int] = []

        self._in_active_diag = False
        self._onebyte_mode = False
        self._awake = ecu_type == "iaw04k"
        self._wake_stage = 0
        self._stopping = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @staticmethod
    def _default_iso(ecu_type: str) -> bytes:
        if ecu_type == "iaw04k":
            return bytes.fromhex("55CE858394BF")
        if ecu_type == "iaw16f":
            return bytes.fromhex("55D085859443")
        return bytes.fromhex("5531800D1629")

    def _run(self) -> None:
        announced = False
        while not self._stopping:
            if self.announce_iso_after_open and not announced and not self.is_off and not self.cable_has_no_power:
                announced = True
                time.sleep(0.05)
                try:
                    os.write(self.master_fd, self.announced_iso)
                except OSError:
                    pass

            rlist, _, _ = select.select([self.master_fd], [], [], 0.02)
            if not rlist:
                continue
            try:
                data = os.read(self.master_fd, 1)
            except OSError:
                continue
            if not data:
                continue
            self._respond(data[0])

    def _send(self, payload: bytes) -> None:
        try:
            os.write(self.master_fd, payload)
        except OSError:
            pass

    def _respond(self, req: int) -> None:
        self.requests.append(req)
        if self.cable_has_no_power:
            return
        if self.garble_echo:
            self._send(bytes((req ^ 0xFF,)))
            return
        if self.is_off:
            self._awake = self.ecu_type == "iaw04k"
            self._wake_stage = 0
            self._send(bytes((req,)))
            return

        # 1200-baud passive wake-up sequence (0F AA CC): echo only while asleep, then awake.
        if not self._awake:
            if self._wake_stage == 1:
                if req == 0xAA:
                    self._wake_stage = 2
                    self._send(bytes((req,)))
                    return
                self._wake_stage = 0
            elif self._wake_stage == 2:
                if req == 0xCC:
                    self._wake_stage = 0
                    self._awake = True
                    self._send(bytes((req,)))
                    return
                self._wake_stage = 0
            elif req == 0x0F:
                self._wake_stage = 1
                self._send(bytes((req,)))
                return

        if req == 0xAA:
            if self.reject_active_init:
                self._send(bytes((req,)))
                return
            self._in_active_diag = True
            self._onebyte_mode = False
            self._send(bytes((req, 0xAA)))
            return

        if req == 0xFF:
            was_active = self._in_active_diag
            self._in_active_diag = False
            self._onebyte_mode = False
            if was_active:
                self._send(bytes((req, 0xFF)))
            else:
                self._send(bytes((req, 0xFF)))
            return

        if self._in_active_diag:
            if self.reject_command == req:
                self._send(bytes((req, 0x00)))
                return
            if req in (0x8F, 0x92):
                self._onebyte_mode = True
                self._send(bytes((req, req)))
                return
            if self._onebyte_mode:
                self._send(bytes((req, req)))
                return
            self._send(bytes((req, req)))
            # Adjustments (0x8D, 0x91) do not emit an async completion byte; tests/clear do.
            if req not in (0x8D, 0x91) and self.active_result_byte is not None:
                self._send(bytes((self.active_result_byte,)))
            return

        ans = self._answer(req)
        if ans is None:
            self._send(bytes((req,)))
        else:
            self._send(bytes((req, ans)))

    def _answer(self, req: int) -> int | None:
        if req == 0x71:
            if not self.has_immo:
                return None
            return self.values.get(0x71, 0)

        if self.ecu_type == "iaw04k":
            if 0x30 <= req <= 0x35:
                return self.announced_iso[req - 0x30]
            if 0x36 <= req <= 0x3F:
                return self.codric[req - 0x36]
        else:
            if 0x2A <= req <= 0x2F:
                if self.ecu_type == "iaw16f" and req == 0x2A:
                    return 0x00  # IAW-16F does not return 0x55 on 0x2A
                return self.announced_iso[req - 0x2A]
            if 0x17 <= req <= 0x20:
                return self.codric[req - 0x17]

        return self.values.get(req, 0)

    def close(self) -> None:
        self._stopping = True
        self._thread.join(timeout=1.0)
        for fd in (self.slave_fd, self.master_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "FakeECU":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class PtyProtocolTests(unittest.TestCase):
    def test_cable_check_states(self) -> None:
        with FakeECU("iaw18fd") as fake:
            fake.is_off = True
            self.assertEqual(test_cable(fake.port_name).condition, CableCondition.WORKING)

            fake.cable_has_no_power = True
            self.assertEqual(test_cable(fake.port_name).condition, CableCondition.NO_ECHO)

            fake.cable_has_no_power = False
            fake.garble_echo = True
            self.assertEqual(test_cable(fake.port_name).condition, CableCondition.GARBLED)

        missing = test_cable("/dev/no-such-iawscan-port")
        self.assertEqual(missing.condition, CableCondition.PORT_FAILED)

    def test_connect_iaw18fd_quiet_and_live_and_faults(self) -> None:
        with FakeECU("iaw18fd") as fake:
            # 1000 RPM => 15_000_000 / 1000 = 15000 = 0x3A98
            fake.values[0x01] = 0x3A
            fake.values[0x02] = 0x98
            fake.values[0x0A] = 215  # 215 * 0.06424 = 13.8116 V
            fake.values[0x30] = 0x01  # TPS active
            fake.values[0x35] = 0x20  # Short to GND
            fake.values[0x71] = 0x01  # IMMO bit 0

            with connect(port=fake.port_name, ecu="iaw18fd", wait_iso=0) as session:
                self.assertEqual(session.info.iso, "5531800D1629")
                self.assertEqual(session.car_model, "Punto 1242 FIRE 16V CEE F2")
                self.assertTrue(session.info.has_immo)

                live = session.read_live_values(["rpm", "battery"])
                by_key = {v.key: v.value for v in live.values}
                self.assertAlmostEqual(by_key["rpm"], 1000.0, places=2)
                self.assertAlmostEqual(by_key["battery"], 13.8116, places=4)

                faults = session.read_fault_codes()
                self.assertEqual(len(faults.engine), 1)
                self.assertEqual(faults.engine[0].name, "Throttle Position Sensor")
                self.assertTrue(faults.engine[0].active)
                self.assertEqual(faults.engine[0].cause, "Short to GND")
                self.assertEqual(len(faults.immo), 1)
                self.assertEqual(faults.immo[0].cause, "FIAT CODE")

    def test_auto_detection_iaw18fd_iaw16f_and_iaw04k(self) -> None:
        with FakeECU("iaw18fd") as fake18:
            with connect(port=fake18.port_name, ecu="auto", wait_iso=0) as s:
                self.assertEqual(s.ecu.id, "iaw18fd")

        with FakeECU("iaw04k") as fake04k:
            fake04k.announce_iso_after_open = True
            with connect(port=fake04k.port_name, ecu="auto", wait_iso=1.0) as s:
                self.assertEqual(s.ecu.id, "iaw04k")
                self.assertEqual(s.car_model, "Coupe S 2.0")

        with FakeECU("iaw16f") as fake16f:
            fake16f.announce_iso_after_open = True
            with connect(port=fake16f.port_name, ecu="auto", wait_iso=1.0) as s:
                self.assertEqual(s.ecu.id, "iaw16f")
                self.assertEqual(s.car_model, "Cinquecento 899 SPI ECE F2")

    def test_iaw16f_missed_iso_sync_warning_flag(self) -> None:
        with FakeECU("iaw16f") as fake:
            with connect(port=fake.port_name, ecu="iaw16f", wait_iso=0) as s:
                self.assertTrue(s.info.iso_only_at_ignition_on_missed)
                self.assertEqual(s.car_model, "Unknown")

    def test_cable_no_power_raises_and_unknown_ecu_raises(self) -> None:
        with FakeECU("iaw18fd") as fake:
            fake.cable_has_no_power = True
            with self.assertRaises(CableNotAnsweringError):
                connect(port=fake.port_name, ecu="iaw18fd", wait_iso=0)

            fake.cable_has_no_power = False
            fake.is_off = True
            with self.assertRaises(UnknownECUError):
                connect(port=fake.port_name, ecu="auto", wait_iso=0)

    def test_active_tests_clear_and_adjustments(self) -> None:
        with FakeECU("iaw18fd") as fake:
            with connect(port=fake.port_name, ecu="iaw18fd", wait_iso=0) as s:
                res = s.run_test("fuel-pump")
                self.assertEqual(res.outcome, ActiveOutcome.PASSED)
                self.assertIn(0xAA, fake.requests)
                self.assertIn(0x80, fake.requests)
                self.assertIn(0xFF, fake.requests)

                fake.requests.clear()
                clr, _ = s.clear_fault_codes()
                self.assertEqual(clr.outcome, ActiveOutcome.PASSED)
                self.assertIn(0x84, fake.requests)

                fake.requests.clear()
                adj = s.run_adjustment("trim-reset")
                self.assertEqual(adj.outcome, ActiveOutcome.PASSED)
                self.assertEqual(fake.requests.count(0x8D), 2)

                # Test rejection / failure paths
                fake.reject_command = 0x81
                bad = s.run_test("injectors")
                self.assertEqual(bad.outcome, ActiveOutcome.FAILED)
                fake.reject_command = None

                fake.reject_active_init = True
                init_fail = s.run_test("coil1")
                self.assertEqual(init_fail.outcome, ActiveOutcome.INIT_FAILED)
                fake.reject_active_init = False

                # Test timeout when ECU sends no completion byte
                fake.active_result_byte = None
                fake.requests.clear()
                # Speed up test by passing a 0s TestDef
                from iawscan.models import TestDef

                to_res = s.run_test(TestDef("quick", "Quick", (0x82,), 0, False))
                self.assertEqual(to_res.outcome, ActiveOutcome.TIMEOUT)

    def test_onebyte_adjustment_and_04k_clear(self) -> None:
        with FakeECU("iaw16f") as fake16:
            fake16.values[0x0F] = 135
            with connect(port=fake16.port_name, ecu="iaw16f", wait_iso=0) as s:
                seen: list[int] = []

                def cb(initial: int, apply_fn) -> None:
                    seen.append(initial)
                    self.assertTrue(apply_fn(140))

                res = s.run_adjustment("trim-set", onebyte_callback=cb)
                self.assertEqual(res.outcome, ActiveOutcome.PASSED)
                self.assertEqual(seen, [135])
                self.assertIn(0x0F, fake16.requests)
                self.assertIn(0x8F, fake16.requests)
                self.assertIn(140, fake16.requests)

        with FakeECU("iaw04k") as fake04k:
            fake04k.announce_iso_after_open = True
            with connect(port=fake04k.port_name, ecu="iaw04k", wait_iso=0.5) as s:
                clr, _ = s.clear_fault_codes()
                self.assertEqual(clr.outcome, ActiveOutcome.PASSED)
                self.assertIn(0x86, fake04k.requests)

    def test_communication_lost_and_reconnect(self) -> None:
        with FakeECU("iaw18fd") as fake:
            with connect(port=fake.port_name, ecu="iaw18fd", wait_iso=0) as s:
                fake.is_off = True
                with self.assertRaises(CommunicationLostError):
                    s.read_live_values(["rpm", "water_temp", "battery"])

                fake.is_off = False
                s.reconnect()
                live = s.read_live_values(["battery"])
                self.assertEqual(len(live.missing), 0)

    def test_check_write_preconditions_and_raw_guardrail(self) -> None:
        with FakeECU("iaw18fd") as fake:
            fake.values[0x36] = 0x02  # bit 1 = Engine Running
            fake.values[0x0A] = 170   # 170 * 0.06424 = 10.92 V (< 11.0 V)
            with connect(port=fake.port_name, ecu="iaw18fd", wait_iso=0) as s:
                pre = s.check_write_preconditions(require_engine_stopped=True)
                self.assertFalse(pre.ok)
                self.assertTrue(pre.engine_running)
                self.assertIsNotNone(pre.battery_v)
                assert pre.battery_v is not None
                self.assertLess(pre.battery_v, 11.0)
                self.assertEqual(len(pre.blockers), 2)

                # Low-voltage warning band (11.0 <= V < 11.5)
                fake.values[0x36] = 0x00
                fake.values[0x0A] = 175   # 11.24 V
                warn_pre = s.check_write_preconditions(require_engine_stopped=True)
                self.assertTrue(warn_pre.ok)
                self.assertEqual(len(warn_pre.warnings), 1)

                # Healthy key-ON engine-OFF state with unlisted 553180.. ISO
                fake.announced_iso = bytes.fromhex("553180FFFFFF")
                fake.values[0x0A] = 215   # 13.81 V
                ok_pre = s.check_write_preconditions(require_engine_stopped=True)
                self.assertTrue(ok_pre.ok)
                self.assertFalse(ok_pre.engine_running)
                self.assertEqual(ok_pre.warnings, ())

                # Raw guardrail: bytes >= 0x80 blocked unless allow_active=True
                with self.assertRaises(ValueError):
                    s.raw_query(0xAA)
                res_passive = s.raw_query(0x0A)
                self.assertTrue(res_passive.ok)

        # Incompatible ECU ISO mismatch (iaw04k ISO connected under iaw18fd)
        with FakeECU("iaw18fd") as fake_mismatch:
            fake_mismatch.announced_iso = bytes.fromhex("55CE858394BF")  # IAW-04K ISO
            fake_mismatch.values[0x0A] = 215
            with connect(port=fake_mismatch.port_name, ecu="iaw18fd", wait_iso=0) as s:
                pre_mismatch = s.check_write_preconditions(require_engine_stopped=True)
                self.assertFalse(pre_mismatch.ok)
                self.assertEqual(pre_mismatch.detected_ecu_id, "iaw04k")
                self.assertIn("incompatible", pre_mismatch.blockers[0].lower())

        # Unidentified ECU (is_off=True)
        with FakeECU("iaw18fd") as fake_off:
            fake_off.is_off = True
            with connect(port=fake_off.port_name, ecu="iaw18fd", wait_iso=0) as s:
                pre_unid = s.check_write_preconditions(require_engine_stopped=True)
                self.assertFalse(pre_unid.ok)
                self.assertFalse(pre_unid.identified)
                self.assertIn("did not identify", pre_unid.blockers[0].lower())


if __name__ == "__main__":
    unittest.main()
