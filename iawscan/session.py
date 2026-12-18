"""High-level diagnostic session, auto-detection, active operations, and simulation."""

from __future__ import annotations

import math
import os
import random
import threading
import time
from typing import Callable, Iterable

from . import __version__
from .ecus import (
    ECUProfile,
    detect_ecu_from_codric,
    detect_ecu_from_iso,
    get_ecu,
)
from .models import (
    ActiveOutcome,
    ActiveResult,
    AdjustDef,
    CableCondition,
    ConnectionInfo,
    DiagnosticSummary,
    FaultReport,
    LiveReport,
    ParameterDef,
    QueryResult,
    TestDef,
    WritePrecheck,
)
from .protocol import (
    ACTIVE_TIMEOUT_MS,
    CABLE_DIAG_BYTES,
    COMPAT_DELAY_S,
    ISO_SYNC_TIMEOUT_S,
    PASV_DELAY_S,
    READ_TIMEOUT_MS,
    CableNotAnsweringError,
    KLineInterface,
    PortError,
    UnknownECUError,
    check_code,
    exit_active_diag,
    find_ports,
    init_active_diag,
    init_pasv_diag_default,
    poll_requests,
    read_codric_default,
    read_iso_default,
    resolve_port,
    wait_for_iso_sync,
)
from .recorder import SessionEventTypes, SessionRecorder

_DEFAULT_DEMO_ISO_BY_ECU = {
    "iaw18fd": "5531800D1629",
    "iaw18f": "55318002941C",
    "iaw16f": "55D0858F15CE",
    "iaw8f_68": "55B683079126",
    "iaw04k": "55CE858394BF",
    "code": "5531800D1629",
}
_DEMO_CODRIC = "6160206301"

_ADM_FAMILY = {
    "iaw18fd": "iaw18",
    "iaw18f": "iaw18",
    "iaw16f": "iaw16",
    "iaw8f_68": "iaw16",
    "iaw04k": "iaw04k",
    "code": "code",
}


class _SimWave:
    def __init__(self, rng: random.Random, level: int):
        self.level = level
        self.amplitude = rng.randint(2, 5)
        self.speed = 0.15 + rng.random() * 0.5
        self.phase = rng.random() * math.tau

    def at(self, seconds: float, rng: random.Random) -> int:
        val = self.level + self.amplitude * math.sin(seconds * self.speed + self.phase) + (rng.random() - 0.5) * 1.5
        return max(0, min(255, int(round(val))))


class Simulator:
    """Generates plausible live parameters and sample faults for offline testing."""

    def __init__(self, ecu: ECUProfile, seed: int | None = None):
        self.ecu = ecu
        self._rng = random.Random(seed)
        self._t0 = time.monotonic()
        self._temps_seen = 0
        self._waves: dict[int, _SimWave] = {}
        self._bool_bytes: dict[int, int] = {}
        self._word_values: dict[tuple[int, int], int] = {}
        self._fault_bytes: dict[int, int] = self._initial_fault_bytes()
        self._calibrate()

    def _target_for(self, param: ParameterDef) -> float:
        unit = param.unit
        if unit == "V":
            return 13.8
        if unit == "mV":
            return 450.0
        if unit == "hPa":
            return 700.0
        if unit == "ms":
            return 3.5
        if unit == "°":
            return 14.0
        if unit == "%":
            return 30.0
        if unit == "°C":
            self._temps_seen += 1
            return 28.0 if self._temps_seen == 1 else 86.0
        if unit == "RPM":
            return 1100.0
        if unit == "":
            return 1.0
        return 12.0

    def _calibrate(self) -> None:
        # Pre-seed boolean status bytes so Engine Running / Sensors OK / Closed Loop look realistic.
        for param in self.ecu.parameters:
            if param.boolean and len(param.requests) == 1:
                addr = param.requests[0]
                if addr not in self._bool_bytes:
                    self._bool_bytes[addr] = 0x16 if addr in (0x36, 0x13) else 0x40 if addr == 0x14 else 0x04

        for param in self.ecu.parameters:
            if param.boolean:
                continue
            target = self._target_for(param)
            if len(param.requests) == 2:
                hi_req, lo_req = param.requests
                if (hi_req, lo_req) == (0x01, 0x02):
                    word = 30000 if self.ecu.id == "iaw04k" else 13636  # ~1000-1100 RPM
                    self._word_values[(hi_req, lo_req)] = word
                elif (hi_req, lo_req) == (0x03, 0x04):
                    word = 875 if self.ecu.id == "iaw04k" else 1750  # 3.50 ms
                    self._word_values[(hi_req, lo_req)] = word
                else:
                    self._waves[hi_req] = _SimWave(self._rng, 0x00)
                    self._waves[lo_req] = _SimWave(self._rng, 0x20)
                continue

            req = param.requests[0]
            if req in self._waves:
                continue
            best = 128
            smallest = float("inf")
            probe: dict[int, int] = {r: 128 for r in param.requests}
            for raw_val in range(256):
                probe[req] = raw_val
                decoded = param.decoder(probe)
                if decoded is None:
                    continue
                dist = abs(decoded - target)
                if dist < smallest:
                    smallest = dist
                    best = raw_val
            self._waves[req] = _SimWave(self._rng, best)

    def _initial_fault_bytes(self) -> dict[int, int]:
        if self.ecu.id in ("iaw18fd", "iaw18f"):
            return {0x30: 0x04, 0x40: 0x05, 0x35: 0x20, 0x71: 0x01}
        if self.ecu.id in ("iaw16f", "iaw8f_68"):
            return {0x10: 0x03, 0x14: 0x0A, 0x2E: 0x08, 0x71: 0x01}
        if self.ecu.id == "iaw04k":
            return {0x0F: 0x04, 0x1D: 0x05, 0x11: 0x08, 0x1F: 0x08}
        return {0x71: 0x01}

    def poll(self, requests: Iterable[int]) -> dict[int, int]:
        now = time.monotonic() - self._t0
        raw: dict[int, int] = {}
        req_set = set(requests)

        for (hi, lo), base_word in self._word_values.items():
            if hi in req_set or lo in req_set:
                jitter = int(round(math.sin(now * 0.6) * (base_word * 0.03)))
                word = max(1, min(65534, base_word + jitter))
                raw[hi] = (word >> 8) & 0xFF
                raw[lo] = word & 0xFF

        for req in req_set:
            if req in raw:
                continue
            if req in self._fault_bytes:
                raw[req] = self._fault_bytes[req]
            elif req in self._bool_bytes:
                raw[req] = self._bool_bytes[req]
            elif req in self._waves:
                raw[req] = self._waves[req].at(now, self._rng)
            else:
                raw[req] = 0
        return raw


def _resolve_param_keys(ecu: ECUProfile, param_keys: Iterable[str] | None) -> tuple[str, ...] | None:
    if param_keys is None:
        return None
    resolved: list[str] = []
    for token in param_keys:
        param = ecu.get_parameter(token)
        if param is None:
            valid = ", ".join(p.key for p in ecu.parameters)
            raise ValueError(f"Unknown parameter {token!r} for {ecu.name}. Valid keys: {valid}")
        if param.key not in resolved:
            resolved.append(param.key)
    return tuple(resolved)


def _fault_signature(report: FaultReport) -> tuple:
    return (
        tuple((f.name, f.active, f.verified, f.stored, f.cause) for f in report.engine),
        tuple((f.name, f.active, f.verified, f.stored, f.cause) for f in report.immo),
    )


class DiagnosticsSession:
    """An open, initialized diagnostic session (real hardware or simulated)."""

    def __init__(
        self,
        ecu: ECUProfile,
        info: ConnectionInfo,
        iface: KLineInterface | None = None,
        compat: bool = False,
        simulator: Simulator | None = None,
        recorder: SessionRecorder | None = None,
    ):
        self.ecu = ecu
        self.info = info
        self.iface = iface
        self.compat = compat
        self._pasv_delay = COMPAT_DELAY_S if compat else PASV_DELAY_S
        self._sim = simulator
        self.recorder = recorder
        self._last_fault_sig: tuple | None = None
        self._closed = False

    @property
    def is_simulation(self) -> bool:
        return self.info.simulation

    @property
    def car_model(self) -> str:
        return self.ecu.car_model(self.info.iso)

    @property
    def ecu_type_display(self) -> str:
        if self.ecu.supports_immo and not self.info.has_immo and self.ecu.id != "code":
            return f"{self.ecu.long_name} ECOL"
        return self.ecu.long_name

    def _require_iface(self) -> KLineInterface:
        if self.iface is None or not self.iface.is_open:
            raise PortError("Diagnostic serial port is not open.")
        return self.iface

    def read_fault_codes(self, include_inactive: bool = False) -> FaultReport:
        """Read engine fault codes and, if present, FIAT CODE immobilizer fault bits."""
        if self.is_simulation:
            assert self._sim is not None
            reqs = self.ecu.engine_err_requests
            raw = self._sim.poll(reqs) if reqs else {}
            engine = self.ecu.decode_engine_errors(raw, include_inactive)
            immo_raw = self._sim.poll(self.ecu.immo_err_requests) if self.ecu.immo_err_requests else None
            immo = self.ecu.decode_immo_errors(immo_raw, include_inactive) if immo_raw is not None else ()
            report = FaultReport(engine=engine, immo=immo, raw=raw, immo_raw=immo_raw)
        else:
            iface = self._require_iface()
            raw, missing = poll_requests(iface, self.ecu.engine_err_requests, self._pasv_delay) if self.ecu.engine_err_requests else ({}, [])
            engine = self.ecu.decode_engine_errors(raw, include_inactive)

            immo = ()
            immo_raw: dict[int, int] | None = None
            immo_missing: list[int] = []
            if self.info.has_immo and self.ecu.immo_err_requests:
                immo_raw, immo_missing = poll_requests(iface, self.ecu.immo_err_requests, self._pasv_delay)
                immo = self.ecu.decode_immo_errors(immo_raw, include_inactive)

            report = FaultReport(
                engine=engine,
                immo=immo,
                raw=raw,
                missing=tuple(missing),
                immo_raw=immo_raw,
                immo_missing=tuple(immo_missing),
            )

        if self.recorder is not None:
            payload = {
                "engine": [f.name for f in report.engine if f.active or f.verified or f.stored],
                "immo": [f.name for f in report.immo if f.active or f.stored],
            }
            self.recorder.event(SessionEventTypes.FAULTS_READ, payload)
            sig = _fault_signature(report)
            if self._last_fault_sig is not None and sig != self._last_fault_sig:
                self.recorder.event(SessionEventTypes.FAULTS_CHANGED, payload)
            self._last_fault_sig = sig

        return report

    def read_live_values(self, param_keys: Iterable[str] | None = None) -> LiveReport:
        """Poll and decode selected (or all) live parameters."""
        selected_keys = _resolve_param_keys(self.ecu, param_keys)
        if selected_keys is None:
            params = self.ecu.parameters
        else:
            wanted = set(selected_keys)
            params = tuple(p for p in self.ecu.parameters if p.key in wanted)

        requests = tuple(sorted({req for p in params for req in p.requests}))
        if self.is_simulation:
            assert self._sim is not None
            raw = self._sim.poll(requests)
            missing: list[int] = []
        else:
            iface = self._require_iface()
            raw, missing = poll_requests(iface, requests, self._pasv_delay) if requests else ({}, [])

        values = self.ecu.decode_parameters(raw, selected_keys)
        if self.recorder is not None and self.recorder.is_recording_data:
            by_key = {v.key: v.value for v in values}
            self.recorder.record_row([by_key.get(p.key) for p in self.ecu.parameters])

        return LiveReport(values=values, raw=raw, missing=tuple(missing))

    def diagnose(self) -> DiagnosticSummary:
        """Run a full diagnostic sweep: identity, fault codes, live snapshot, and health notes."""
        faults = self.read_fault_codes(include_inactive=False)
        live = self.read_live_values()
        by_key = {v.key: v.value for v in live.values}

        notes: list[str] = []
        active_cnt = sum(1 for f in faults.engine if f.active)
        stored_cnt = sum(1 for f in faults.engine if f.stored and not f.active)
        immo_cnt = sum(1 for f in faults.immo if f.active or f.stored)

        if active_cnt:
            notes.append(f"{active_cnt} active engine fault(s) detected.")
        if stored_cnt:
            notes.append(f"{stored_cnt} stored/intermittent engine fault(s) recorded.")
        if immo_cnt:
            notes.append(f"{immo_cnt} FIAT CODE immobilizer fault(s) detected.")
        if not active_cnt and not stored_cnt and not immo_cnt:
            notes.append("No engine or FIAT CODE fault codes reported.")

        vbatt = by_key.get("battery")
        if vbatt is not None:
            if vbatt < 11.8:
                notes.append(f"Low battery voltage ({vbatt:.2f} V) — charge battery or check alternator.")
            elif vbatt > 14.8:
                notes.append(f"High battery voltage ({vbatt:.2f} V) — check voltage regulator.")

        sensors_ok = by_key.get("sensors_ok")
        if sensors_ok is not None and not sensors_ok:
            notes.append("ECU reports Sensor Signals OK = No.")

        running = by_key.get("engine_running")
        if running is not None:
            notes.append("Engine is running." if running else "Engine is stopped (key ON).")

        return DiagnosticSummary(
            info=self.info,
            car_model=self.car_model,
            ecu_type_display=self.ecu_type_display,
            faults=faults,
            live=live,
            notes=tuple(notes),
        )

    def check_write_preconditions(self, require_engine_stopped: bool = True) -> WritePrecheck:
        """Check ECU identity, family compatibility, engine-stopped state, and battery voltage."""
        warnings: list[str] = []
        blockers: list[str] = []
        detected_ecu_id: str | None = None

        if not self.is_simulation:
            if not self.info.identified:
                blockers.append("ECU did not identify itself (no ISO or CODRIC); refusing write/active command.")
            elif self.info.iso and self.ecu.id != "code":
                detected = detect_ecu_from_iso(self.info.iso)
                if detected is not None:
                    detected_ecu_id = detected.id
                    if _ADM_FAMILY.get(detected.id) != _ADM_FAMILY.get(self.ecu.id):
                        blockers.append(
                            f"ECU ISO {self.info.iso} matches {detected.name} ({detected.id}), "
                            f"which uses incompatible active command bytes vs selected {self.ecu.name} ({self.ecu.id})."
                        )

        engine_running: bool | None = None
        battery_v: float | None = None
        keys = [k for k in ("engine_running", "rpm", "battery") if self.ecu.get_parameter(k) is not None]
        if keys and (self.is_simulation or self.info.identified):
            live = self.read_live_values(keys)
            by_key = {v.key: v.value for v in live.values}

            raw_running = by_key.get("engine_running")
            rpm = by_key.get("rpm")
            engine_running = None if raw_running is None else bool(raw_running)
            if rpm is not None:
                if engine_running is None:
                    engine_running = rpm > 0
                elif rpm > 0 and not engine_running:
                    engine_running = True
            battery_v = by_key.get("battery")

            if require_engine_stopped and engine_running is True:
                if raw_running is None and rpm is not None:
                    blockers.append(
                        f"Engine is currently running ({rpm:.0f} RPM); turn the engine OFF "
                        "with ignition ON (MAR) before writing or running tests."
                    )
                else:
                    blockers.append(
                        "Engine is currently running; turn the engine OFF with ignition ON (MAR) before writing or running tests."
                    )
            if battery_v is not None:
                if battery_v < 11.0:
                    blockers.append(
                        f"Battery voltage is critically low ({battery_v:.2f} V < 11.0 V); "
                        "charge battery before writing to ECU."
                    )
                elif battery_v < 11.5:
                    warnings.append(
                        f"Battery voltage is low ({battery_v:.2f} V); low voltage can interrupt ECU communication."
                    )

        return WritePrecheck(
            engine_running=engine_running,
            battery_v=battery_v,
            identified=self.info.identified or self.is_simulation,
            detected_ecu_id=detected_ecu_id,
            warnings=tuple(warnings),
            blockers=tuple(blockers),
        )

    def _run_active_test_def(self, test: TestDef, stop_event: threading.Event | None = None) -> ActiveResult:
        if self.is_simulation:
            return ActiveResult(ActiveOutcome.DEMO, f"Simulation: {test.name} skipped (DEMO).")

        iface = self._require_iface()
        iface.set_timeout_ms(ACTIVE_TIMEOUT_MS)
        try:
            if not init_active_diag(iface):
                return ActiveResult(
                    ActiveOutcome.INIT_FAILED,
                    "ECU did not acknowledge active-diagnostic mode (0xAA).",
                    0xAA,
                )

            for code in test.request_set:
                time.sleep(0.005)
                res = iface.query(code)
                time.sleep(0.010)
                if not res.ok or res.response != code:
                    exit_active_diag(iface)
                    return ActiveResult(
                        ActiveOutcome.FAILED,
                        f"ECU did not acknowledge command 0x{code:02X}.",
                        res.response,
                    )

            deadline = time.monotonic() + (test.timeout_s + 1)
            cancelled = False
            while iface.in_waiting == 0 and time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    cancelled = True
                    break
                try:
                    time.sleep(0.015)
                except KeyboardInterrupt:
                    cancelled = True
                    break

            if cancelled:
                iface.query(0xFF)
                exit_active_diag(iface)
                return ActiveResult(ActiveOutcome.CANCELLED, f"{test.name} cancelled.")

            if iface.in_waiting:
                result_byte = iface.read_byte()
            else:
                iface.query(0xFF)
                result_byte = 0xBB

            exit_active_diag(iface)

            if result_byte == 0xFF:
                return ActiveResult(ActiveOutcome.PASSED, f"{test.name} passed.", result_byte)
            if result_byte == 0xAA:
                return ActiveResult(ActiveOutcome.INIT_FAILED, "ECU reported active-diagnostic init failure (0xAA).", result_byte)
            if result_byte == 0xBB:
                return ActiveResult(
                    ActiveOutcome.TIMEOUT,
                    f"ECU did not report a result within {test.timeout_s + 1} s (0xBB).",
                    result_byte,
                )
            return ActiveResult(ActiveOutcome.FAILED, f"ECU returned result 0x{result_byte:02X}.", result_byte)
        finally:
            iface.set_timeout_ms(READ_TIMEOUT_MS)

    def run_test(self, test_or_key: TestDef | str, stop_event: threading.Event | None = None) -> ActiveResult:
        """Execute an actuator test through Active Diagnostic Mode."""
        if isinstance(test_or_key, str):
            test = self.ecu.get_test(test_or_key)
            if test is None:
                valid = ", ".join(t.key for t in self.ecu.active_tests) or "(none)"
                raise ValueError(f"Unknown test {test_or_key!r} for {self.ecu.name}. Available: {valid}")
        else:
            test = test_or_key

        res = self._run_active_test_def(test, stop_event=stop_event)
        if self.recorder is not None:
            self.recorder.event(
                SessionEventTypes.ACTUATOR_TEST,
                {"test": test.name, "key": test.key, "outcome": res.outcome.value},
            )
        return res

    def clear_fault_codes(self, verify: bool = False) -> tuple[ActiveResult, FaultReport | None]:
        """Erase stored engine fault codes via Active Diagnostic Mode."""
        clear_def = TestDef(
            key="clear-codes",
            name="Clear Fault Codes",
            request_set=(self.ecu.clear_codes_request,),
            timeout_s=self.ecu.clear_codes_timeout_s,
            engine_running=False,
        )
        res = self._run_active_test_def(clear_def)
        if res.outcome == ActiveOutcome.PASSED:
            res = ActiveResult(ActiveOutcome.PASSED, "Fault codes cleared.", res.raw_result)
        elif res.outcome == ActiveOutcome.DEMO:
            res = ActiveResult(ActiveOutcome.DEMO, "Simulation: fault codes clear skipped (DEMO).", res.raw_result)

        if self.recorder is not None:
            self.recorder.event(SessionEventTypes.CLEAR_CODES, {"outcome": res.outcome.value})

        after: FaultReport | None = None
        if verify and res.ok:
            after = self.read_fault_codes()
        return res, after

    def run_adjustment(
        self,
        adjust_or_key: AdjustDef | str,
        value: int | None = None,
        onebyte_callback: Callable[[int, Callable[[int], bool]], None] | None = None,
    ) -> ActiveResult:
        """Execute an ECU adjustment or self-adaptation reset."""
        if isinstance(adjust_or_key, str):
            adj = self.ecu.get_adjustment(adjust_or_key)
            if adj is None:
                valid = ", ".join(a.key for a in self.ecu.adjustments) or "(none)"
                raise ValueError(f"Unknown adjustment {adjust_or_key!r} for {self.ecu.name}. Available: {valid}")
        else:
            adj = adjust_or_key

        if adj.kind == "onebyte":
            if value is not None and not (0 <= value <= 255):
                raise ValueError(f"Adjustment byte value must be in 0..255, got {value!r}")
            if value is None and onebyte_callback is None:
                raise ValueError(f"Adjustment {adj.key!r} requires a byte value (0..255) or an interactive callback.")

        if self.is_simulation:
            if adj.kind == "onebyte" and onebyte_callback is not None:
                onebyte_callback(128, lambda _b: True)
            res = ActiveResult(ActiveOutcome.DEMO, f"Simulation: {adj.name} skipped (DEMO).")
            if self.recorder is not None:
                self.recorder.event(
                    SessionEventTypes.ADJUSTMENT,
                    {"adjustment": adj.name, "key": adj.key, "outcome": res.outcome.value},
                )
            return res

        iface = self._require_iface()
        iface.set_timeout_ms(READ_TIMEOUT_MS)

        status = 0
        if adj.status_byte != 0x00:
            st = iface.query(adj.status_byte)
            if not st.ok or st.response is None:
                return ActiveResult(ActiveOutcome.INIT_FAILED, f"ECU did not return status byte 0x{adj.status_byte:02X}.")
            status = st.response

        if not init_active_diag(iface):
            return ActiveResult(ActiveOutcome.INIT_FAILED, "ECU did not acknowledge active-diagnostic mode (0xAA).", 0xAA)

        for code in adj.pre_set:
            time.sleep(0.005)
            q = iface.query(code)
            if not q.ok or q.response != code:
                exit_active_diag(iface)
                exit_active_diag(iface)
                return ActiveResult(ActiveOutcome.INIT_FAILED, f"ECU rejected adjustment pre-command 0x{code:02X}.", q.response)

        if adj.kind == "onebyte":
            if onebyte_callback is not None:
                onebyte_callback(status, lambda b: iface.query(b & 0xFF).ok)
            elif value is not None:
                iface.query(value & 0xFF)

        for code in adj.post_set:
            time.sleep(0.005)
            q = iface.query(code)
            if not q.ok or q.response != code:
                exit_active_diag(iface)
                exit_active_diag(iface)
                return ActiveResult(ActiveOutcome.FAILED, f"ECU rejected adjustment post-command 0x{code:02X}.", q.response)

        exit_active_diag(iface)
        res = ActiveResult(ActiveOutcome.PASSED, f"{adj.name} completed.", 0xFF)
        if self.recorder is not None:
            self.recorder.event(
                SessionEventTypes.ADJUSTMENT,
                {"adjustment": adj.name, "key": adj.key, "outcome": res.outcome.value},
            )
        return res

    def raw_query(self, request_byte: int, allow_active: bool = False) -> QueryResult:
        """Send a raw single-byte query (0x00..0x7F passive; >=0x80 requires allow_active=True)."""
        if not 0 <= request_byte <= 0xFF:
            raise ValueError(f"Request byte out of range 0..255: {request_byte!r}")
        if request_byte >= 0x80 and not allow_active:
            raise ValueError(
                f"Refusing active/high byte 0x{request_byte:02X} in passive raw_query "
                "(only 0x00..0x7F allowed unless allow_active=True)."
            )
        if self.is_simulation:
            assert self._sim is not None
            raw = self._sim.poll((request_byte,))
            return QueryResult(True, request_byte, raw.get(request_byte, 0))
        iface = self._require_iface()
        time.sleep(0.005)
        return iface.query(request_byte)

    def reconnect(self) -> None:
        """Re-initialize passive diagnostics after communication loss."""
        if not self.is_simulation:
            iface = self._require_iface()
            self.ecu.init_pasv_diag(iface)
        if self.recorder is not None:
            self.recorder.event(SessionEventTypes.COMM_RESTORED)

    def start_recording(self) -> None:
        if self.recorder is not None:
            self.recorder.start_data()

    def stop_recording(self) -> None:
        if self.recorder is not None:
            self.recorder.stop_data()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.recorder is not None:
            self.recorder.event(SessionEventTypes.DISCONNECTED)
            self.recorder.close()
        if self.iface is not None:
            self.iface.close()

    def __enter__(self) -> "DiagnosticsSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _open_recorder(
    record_dir: str | os.PathLike[str] | None,
    ecu: ECUProfile,
    info: ConnectionInfo,
) -> SessionRecorder | None:
    if record_dir is None:
        return None
    ecu_display = f"{ecu.long_name} ECOL" if (ecu.supports_immo and not info.has_immo and ecu.id != "code") else ecu.long_name
    rec = SessionRecorder(
        root=record_dir,
        ecu=ecu,
        info=info,
        ecu_type_display=ecu_display,
        car_model=ecu.car_model(info.iso),
        app_version=__version__,
    )
    rec.event(SessionEventTypes.CONNECTED, {"ecu": ecu.id, "simulation": info.simulation})
    return rec


def connect(
    port: str | None = None,
    ecu: str = "iaw18fd",
    wait_iso: float = 3.0,
    compat: bool = False,
    simulate: bool = False,
    simulated_iso: str | None = None,
    record_dir: str | os.PathLike[str] | None = None,
    on_wait: Callable[[], None] | None = None,
) -> DiagnosticsSession:
    """Connect to a real ECU over K-line or open a simulated session."""
    auto_mode = ecu.strip().lower() == "auto"

    if simulate:
        if auto_mode:
            profile = detect_ecu_from_iso(simulated_iso) if simulated_iso else None
            if profile is None:
                profile = get_ecu("iaw18fd")
        else:
            profile = get_ecu(ecu)
        iso = simulated_iso or _DEFAULT_DEMO_ISO_BY_ECU.get(profile.id, "5531800D1629")
        info = ConnectionInfo(
            port="SIMULATION",
            ecu_id=profile.id,
            ecu_name=profile.name,
            ecu_long_name=profile.long_name,
            iso=iso,
            codric=_DEMO_CODRIC,
            has_immo=profile.supports_immo,
            iso_from_sync=True,
            simulation=True,
        )
        recorder = _open_recorder(record_dir, profile, info)
        return DiagnosticsSession(
            ecu=profile,
            info=info,
            iface=None,
            compat=compat,
            simulator=Simulator(profile),
            recorder=recorder,
        )

    port_name = resolve_port(port)
    iface = KLineInterface(port_name)
    iface.open()
    try:
        if on_wait is not None and wait_iso > 0:
            on_wait()
        iso_from_sync = wait_for_iso_sync(iface, wait_iso)
        iface.set_timeout_ms(READ_TIMEOUT_MS)

        if auto_mode:
            profile, iso, codric = _connect_auto(iface, iso_from_sync)
        else:
            profile = get_ecu(ecu)
            profile.init_pasv_diag(iface)
            codric = profile.read_codric(iface)
            iso = iso_from_sync if iso_from_sync is not None else profile.read_iso(iface)

            if iso is None and codric is None:
                if iface.exchange(CABLE_DIAG_BYTES) == CableCondition.NO_ECHO:
                    raise CableNotAnsweringError(
                        "The ECU did not answer and the cable's K-line side shows no echo. "
                        "Check the 12 V battery clips, the 3-pin adapter, the selector switch "
                        "(engine / pin 7), and the 4-5 ground bridge if needed."
                    )

        has_immo = check_code(iface) if profile.supports_immo else False
        identified = iso is not None or codric is not None
        iso_missed_16f = iso_from_sync is None and profile.id == "iaw16f" and identified

        iface.set_timeout_ms(READ_TIMEOUT_MS)
        info = ConnectionInfo(
            port=port_name,
            ecu_id=profile.id,
            ecu_name=profile.name,
            ecu_long_name=profile.long_name,
            iso=iso,
            codric=codric,
            has_immo=has_immo,
            iso_from_sync=iso_from_sync is not None,
            simulation=False,
            iso_only_at_ignition_on_missed=iso_missed_16f,
        )
        recorder = _open_recorder(record_dir, profile, info)
        return DiagnosticsSession(
            ecu=profile,
            info=info,
            iface=iface,
            compat=compat,
            simulator=None,
            recorder=recorder,
        )
    except Exception:
        iface.close()
        raise


def _connect_auto(iface: KLineInterface, iso_from_sync: str | None) -> tuple[ECUProfile, str | None, str | None]:
    """Mirror IES2 auto-detection flow across IAW-04K and 1200-baud-init ECUs."""
    iaw04k = get_ecu("iaw04k")
    if iso_from_sync is not None and iaw04k.check_iso(iso_from_sync):
        iaw04k.init_pasv_diag(iface)
        codric = iaw04k.read_codric(iface)
        return iaw04k, iso_from_sync, codric

    init_pasv_diag_default(iface)
    codric = read_codric_default(iface)
    iso = iso_from_sync if iso_from_sync is not None else read_iso_default(iface)

    if iso is None and codric is None:
        if iface.exchange(CABLE_DIAG_BYTES) == CableCondition.NO_ECHO:
            raise CableNotAnsweringError(
                "The ECU did not answer and the cable's K-line side shows no echo. "
                "Check the 12 V battery clips, the 3-pin adapter, the selector switch "
                "(engine / pin 7), and the 4-5 ground bridge if needed."
            )
        raise UnknownECUError("ECU did not respond during auto-detection; check ignition and selector switch.")

    profile = detect_ecu_from_iso(iso) or detect_ecu_from_codric(codric)
    if profile is None:
        raise UnknownECUError(
            f"Could not recognize ECU (ISO={iso or '-'}, CODRIC={codric or '-'}). "
            "Pass --ecu explicitly (e.g. --ecu iaw18fd)."
        )
    return profile, iso, codric
