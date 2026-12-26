"""Command-line interface and interactive shell for IAW ECU diagnostics."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from typing import Any, Callable

import serial

from . import __version__
from .airbag import (
    AirbagConnectionInfo,
    AirbagFaultReport,
    clear_airbag_faults,
    read_airbag_faults,
    read_airbag_info,
)
from .ecus import get_ecu, list_ecus
from .ecus.base import ECUProfile, format_codric, format_iso
from .models import (
    ActiveOutcome,
    ActiveResult,
    CableCheckResult,
    CableCondition,
    DiagnosticSummary,
    FaultReport,
    LiveReport,
)
from .protocol import (
    IAWScanError,
    PortError,
    describe_ports,
    resolve_port,
    test_cable,
)
from .session import DiagnosticsSession, connect


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, **kwargs)


def hex_list(values: tuple[int, ...] | list[int]) -> list[str]:
    return [f"0x{value:02X}" for value in values]


def open_session(args: argparse.Namespace) -> DiagnosticsSession:
    wait = float(args.wait)

    def on_wait() -> None:
        if not args.sim:
            target = args.port or "(auto)"
            eprint(f"Waiting up to {wait:g} s for the ignition-on ISO announcement on {target}...")

    return connect(
        port=args.port,
        ecu=args.ecu,
        wait_iso=wait,
        compat=bool(args.compat),
        simulate=bool(args.sim),
        record_dir=args.record,
        on_wait=on_wait,
    )


def _offline_profile(ecu_arg: str) -> ECUProfile:
    if ecu_arg.strip().lower() == "auto":
        return get_ecu("iaw18fd")
    return get_ecu(ecu_arg)


def fault_to_dict(fault) -> dict[str, Any]:
    return {
        "name": fault.name,
        "active": fault.active,
        "verified": fault.verified,
        "stored": fault.stored,
        "cause": fault.cause,
    }


def report_to_dict(report: FaultReport) -> dict[str, Any]:
    return {
        "engine_faults": [fault_to_dict(f) for f in report.engine],
        "immo_faults": [fault_to_dict(f) for f in report.immo],
        "missing_requests": hex_list(report.missing),
        "immo_missing_requests": hex_list(report.immo_missing),
        "raw": {f"0x{k:02X}": v for k, v in sorted(report.raw.items())},
    }


def info_to_dict(session: DiagnosticsSession) -> dict[str, Any]:
    info = session.info
    return {
        "port": info.port,
        "ecu_id": info.ecu_id,
        "ecu_name": info.ecu_name,
        "ecu_type": session.ecu_type_display,
        "iso": info.iso,
        "iso_formatted": format_iso(info.iso),
        "car_model": session.car_model,
        "codric": info.codric,
        "codric_formatted": format_codric(info.codric),
        "has_immo": info.has_immo,
        "identified": info.identified,
        "iso_from_sync": info.iso_from_sync,
        "simulation": info.simulation,
        "iso_only_at_ignition_on_missed": info.iso_only_at_ignition_on_missed,
        "session_dir": str(session.recorder.directory) if session.recorder else None,
    }


def live_to_dict(report: LiveReport, sample: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "missing_requests": hex_list(report.missing),
        "values": [
            {
                "key": v.key,
                "name": v.name,
                "unit": v.unit,
                "value": v.value,
                "text": v.text,
            }
            for v in report.values
        ],
    }
    if sample is not None:
        payload["sample"] = sample
    return payload


def print_info(session: DiagnosticsSession) -> None:
    info = session.info
    print(f"Port:                 {info.port}")
    print(f"ECU:                  {session.ecu_type_display} [{info.ecu_id}]")
    print(f"ISO:                  {format_iso(info.iso)}")
    print(f"Car (project table):  {session.car_model}")
    print(f"CODRIC:               {format_codric(info.codric)}")
    if session.ecu.supports_immo:
        print(f"FIAT CODE interface:  {'present' if info.has_immo else 'not detected'}")
    if info.iso_from_sync:
        print("ISO source:           ignition-on announcement")
    if info.simulation:
        print("Mode:                 SIMULATION")
    if session.recorder is not None:
        print(f"Recording to:         {session.recorder.directory}")
    if info.iso_only_at_ignition_on_missed:
        print("Note: IAW-16F sends its full ISO only at ignition-on; turn key OFF then ON during connect to identify car model.")
    if not info.identified and not info.simulation:
        print("Warning: ECU did not identify itself; check ignition and selector switch.")


def print_connection_summary(session: DiagnosticsSession) -> None:
    info = session.info
    sim_tag = " [SIM]" if info.simulation else ""
    print(f"ECU: {info.ecu_name}    ISO: {format_iso(info.iso)}    Car: {session.car_model}{sim_tag}")


def print_faults(report: FaultReport, session: DiagnosticsSession, include_all: bool = False) -> None:
    print_connection_summary(session)
    print()

    if report.missing:
        eprint(f"Warning: no response for request(s): {', '.join(hex_list(report.missing))}")

    if session.ecu.engine_errors:
        print("Engine faults (A=active, V=verified, S=stored):")
        if report.engine:
            name_width = max(len(f.name) for f in report.engine)
            print(f"  A V S  {'Fault':<{name_width}}  Cause")
            for fault in report.engine:
                flags = (
                    ("*" if fault.active else "-")
                    + " "
                    + ("*" if fault.verified else "-")
                    + " "
                    + ("*" if fault.stored else "-")
                )
                print(f"  {flags}  {fault.name:<{name_width}}  {fault.cause or '-'}")
        else:
            print("  No engine fault codes stored/active.")
        if include_all and report.engine:
            print("  (Inactive entries were included because --all was given.)")

    if session.info.has_immo or session.ecu.id == "code":
        if session.ecu.engine_errors:
            print()
        if report.immo_missing:
            eprint(f"Warning: no response for CODE request(s): {', '.join(hex_list(report.immo_missing))}")
        print("FIAT CODE interface faults (A=active, S=stored):")
        if report.immo:
            name_width = max(len(f.name) for f in report.immo)
            print(f"  A S  {'Fault':<{name_width}}  Cause")
            for fault in report.immo:
                flags = ("*" if fault.active else "-") + " " + ("*" if fault.stored else "-")
                print(f"  {flags}  {fault.name:<{name_width}}  {fault.cause or '-'}")
        else:
            print("  No CODE interface fault codes.")


def print_values(report: LiveReport, sample: int | None = None) -> None:
    if not report.values:
        print("No parameters to display.")
        return
    name_width = max(len(v.name) for v in report.values)
    if sample is not None:
        print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} (sample {sample}) ---")
    print(f"{'Parameter':<{name_width}}  {'Value':>12}  Unit")
    print(f"{'-' * name_width}  {'-' * 12}  ----")
    for value in report.values:
        print(f"{value.name:<{name_width}}  {value.text:>12}  {value.unit}")


def print_diagnosis(summary: DiagnosticSummary, session: DiagnosticsSession) -> None:
    print_info(session)
    print()
    print("Diagnostic Notes:")
    for note in summary.notes:
        print(f"  - {note}")
    print()
    print_faults(summary.faults, session, include_all=False)
    print()
    print("Live Parameters:")
    print_values(summary.live)


def _confirm(prompt: str, skip: bool, confirm_word: str | None = None) -> bool:
    if skip:
        return True
    if not sys.stdin.isatty():
        eprint("Refusing write/active operation without --yes when stdin is not a terminal.")
        return False
    expected = confirm_word or "yes"
    answer = input(f"{prompt} Type '{expected}' to continue: ").strip()
    if confirm_word is not None:
        return answer == confirm_word
    return answer.lower() in ("yes", "y")


def _check_real_write_preconditions(
    session: DiagnosticsSession,
    *,
    require_engine_stopped: bool = True,
    force: bool = False,
    json_mode: bool = False,
    clear_json_shape: bool = False,
    before_report: FaultReport | None = None,
) -> bool:
    if session.is_simulation:
        return True
    pre = session.check_write_preconditions(require_engine_stopped=require_engine_stopped)
    for warning in pre.warnings:
        eprint(f"Warning: {warning}")
    if not pre.ok and not force:
        detail = " ".join(pre.blockers) + " (Pass --force to override.)"
        if json_mode:
            if clear_json_shape:
                payload: dict[str, Any] = {
                    "cleared": False,
                    "outcome": "blocked_precondition",
                    "detail": detail,
                    "warnings": list(pre.warnings),
                    "blockers": list(pre.blockers),
                }
                if before_report is not None:
                    payload["before"] = report_to_dict(before_report)
            else:
                payload = {
                    "ok": False,
                    "outcome": "blocked_precondition",
                    "detail": detail,
                    "warnings": list(pre.warnings),
                    "blockers": list(pre.blockers),
                }
            print(json.dumps(payload, indent=2))
        else:
            for blocker in pre.blockers:
                eprint(f"Blocked: {blocker}")
            eprint("Pass --force to override safety preconditions.")
        return False
    return True


def cmd_ports(args: argparse.Namespace) -> int:
    rows = describe_ports()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "device": r.device,
                        "by_id": r.by_id,
                        "chip": r.chip,
                        "description": r.description,
                        "hwid": r.hwid,
                        "is_usb_adapter": r.is_usb_adapter,
                    }
                    for r in rows
                ],
                indent=2,
            )
        )
        return 0 if rows else 1

    if not rows:
        print("No serial ports found.")
        return 1
    for row in rows:
        print(f"Device:      {row.device}")
        if row.by_id:
            print(f"By-id:       {row.by_id}")
        if row.chip:
            print(f"Chip:        {row.chip}")
        print(f"Description: {row.description}")
        if row.hwid:
            print(f"HWID:        {row.hwid}")
        print()
    return 0


def cmd_ecus(args: argparse.Namespace) -> int:
    profiles = list_ecus()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "id": p.id,
                        "name": p.name,
                        "long_name": p.long_name,
                        "supports_immo": p.supports_immo,
                        "parameters": len(p.parameters),
                        "tests": len(p.active_tests),
                        "adjustments": len(p.adjustments),
                        "cars": [{"iso": iso, "model": model} for iso, model in p.cars.items()],
                    }
                    for p in profiles
                ],
                indent=2,
            )
        )
        return 0

    for p in profiles:
        print(f"{p.id:<10}  {p.long_name}")
        print(
            f"            params={len(p.parameters)}, tests={len(p.active_tests)}, "
            f"adjustments={len(p.adjustments)}, clear=0x{p.clear_codes_request:02X}"
        )
        for iso, model in p.cars.items():
            print(f"              {format_iso(iso)}  {model}")
    return 0


def cmd_cable_test(args: argparse.Namespace) -> int:
    port = resolve_port(args.port)
    if not args.json:
        print(f"Testing cable on {port} ...")
    result: CableCheckResult = test_cable(port)
    condition = result.condition
    if args.json:
        print(json.dumps({"port": port, "condition": condition.value, "detail": result.detail}, indent=2))
        return 0 if condition == CableCondition.WORKING else 1

    if condition == CableCondition.WORKING:
        print("OK: K-line echoes correctly at 1200 and 7680 baud.")
        return 0
    if condition == CableCondition.NO_ECHO:
        print(
            "No echo on the K-line.\n"
            "USB works (the port opened), but the K-line side does not answer.\n"
            "Usually this means the adapter's 12 V battery clips are not connected to a "
            "powered 12 V battery, or the 3-pin plug is not fully seated. If 12 V is present, "
            "bridge OBD pins 4 and 5 in the adapter (with clips disconnected first)."
        )
        return 1
    if condition == CableCondition.GARBLED:
        print(
            "The K-line echoed, but the bytes were wrong.\n"
            "Check the selector switch, cable seating, and for noise/another device on the bus."
        )
        return 1
    print(f"Cable test failed: {result.detail or 'could not open port'}")
    return 1


def cmd_info(args: argparse.Namespace) -> int:
    with open_session(args) as session:
        if args.json:
            print(json.dumps(info_to_dict(session), indent=2))
        else:
            print_info(session)
        return 0 if (session.info.identified or session.is_simulation) else 1


def cmd_diagnose(args: argparse.Namespace) -> int:
    with open_session(args) as session:
        summary = session.diagnose()
        if args.json:
            payload = {
                "info": info_to_dict(session),
                "notes": list(summary.notes),
                "faults": report_to_dict(summary.faults),
                "live": live_to_dict(summary.live),
            }
            print(json.dumps(payload, indent=2))
        else:
            print_diagnosis(summary, session)
        return 0


def cmd_codes(args: argparse.Namespace) -> int:
    with open_session(args) as session:
        if not args.watch:
            report = session.read_fault_codes(include_inactive=args.all)
            if args.json:
                payload = report_to_dict(report)
                payload["ecu"] = info_to_dict(session)
                print(json.dumps(payload, indent=2))
            else:
                print_faults(report, session, include_all=args.all)
            return 0

        interval = max(0.2, float(args.interval))
        try:
            while True:
                report = session.read_fault_codes(include_inactive=args.all)
                if args.json:
                    payload = report_to_dict(report)
                    payload["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    print(json.dumps(payload), flush=True)
                else:
                    print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---")
                    print_faults(report, session, include_all=args.all)
                    print()
                time.sleep(interval)
        except KeyboardInterrupt:
            eprint("\nStopped.")
            return 130


def cmd_clear(args: argparse.Namespace) -> int:
    with open_session(args) as session:
        before = session.read_fault_codes()
        has_faults = bool(before.engine or before.immo)
        if not args.json:
            print_connection_summary(session)
            if has_faults:
                print("Currently reported fault codes:")
                for fault in before.engine:
                    flags = ("A" if fault.active else ".") + ("V" if fault.verified else ".") + ("S" if fault.stored else ".")
                    print(f"  [{flags}] {fault.name}" + (f" ({fault.cause})" if fault.cause else ""))
                for fault in before.immo:
                    flags = ("A" if fault.active else ".") + ("S" if fault.stored else ".")
                    print(f"  CODE [{flags}] {fault.name}")
            else:
                print("No stored/active engine fault codes reported.")

        if not has_faults and not args.force:
            if args.json:
                print(json.dumps({"cleared": False, "outcome": "nothing_to_clear", "before": report_to_dict(before)}, indent=2))
            return 0 if args.yes else 1

        if not args.sim and not args.yes:
            if not sys.stdin.isatty():
                eprint("Refusing to clear codes without --yes when stdin is not a terminal.")
                return 2
            if not _confirm("Ensure ignition is ON and engine is STOPPED. Erase stored engine fault codes?", skip=False):
                print("Cancelled; no changes made.")
                return 1

        if not _check_real_write_preconditions(
            session,
            require_engine_stopped=True,
            force=bool(args.force),
            json_mode=bool(args.json),
            clear_json_shape=True,
            before_report=before,
        ):
            return 1

        result, after = session.clear_fault_codes(verify=bool(args.verify))
        if args.json:
            payload: dict[str, Any] = {
                "cleared": result.ok,
                "outcome": result.outcome.value,
                "detail": result.detail,
                "before": report_to_dict(before),
            }
            if after is not None:
                payload["after"] = report_to_dict(after)
            print(json.dumps(payload, indent=2))
            return 0 if result.ok else 1

        print(result.detail)
        if after is not None:
            print()
            print("Fault codes after clear:")
            print_faults(after, session)
        return 0 if result.ok else 1


def cmd_live(args: argparse.Namespace) -> int:
    if args.list_params:
        profile = _offline_profile(args.ecu)
        if args.json:
            print(
                json.dumps(
                    [{"key": p.key, "name": p.name, "unit": p.unit, "boolean": p.boolean} for p in profile.parameters],
                    indent=2,
                )
            )
            return 0
        key_w = max(len(p.key) for p in profile.parameters)
        name_w = max(len(p.name) for p in profile.parameters)
        print(f"Parameters for {profile.long_name}:")
        for p in profile.parameters:
            print(f"  {p.key:<{key_w}}  {p.name:<{name_w}}  {p.unit}")
        return 0

    param_keys: list[str] | None = None
    if args.params:
        param_keys = [tok.strip() for tok in args.params.split(",") if tok.strip()]

    count = int(args.count)
    interval = max(0.0, float(args.interval))
    with open_session(args) as session:
        if session.recorder is not None:
            session.start_recording()
        if not session.info.identified and not session.is_simulation:
            eprint("Warning: ECU did not identify itself; trying to read live data anyway.")
        sample = 0
        try:
            while True:
                sample += 1
                report = session.read_live_values(param_keys)
                if report.missing:
                    eprint("Warning: no response for request(s): " + ", ".join(hex_list(report.missing)))
                if args.json:
                    print(json.dumps(live_to_dict(report, sample)), flush=True)
                else:
                    print_values(report, sample if (count == 0 or count > 1) else None)
                    print()
                if count != 0 and sample >= count:
                    break
                time.sleep(interval)
        except KeyboardInterrupt:
            eprint("\nStopped.")
            return 130
        finally:
            if session.recorder is not None:
                session.stop_recording()
    return 0


def cmd_tests(args: argparse.Namespace) -> int:
    profile = _offline_profile(args.ecu)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "key": t.key,
                        "name": t.name,
                        "requests": hex_list(t.request_set),
                        "timeout_s": t.timeout_s,
                        "engine_running": t.engine_running,
                        "dangerous": t.dangerous,
                        "warning": t.warning,
                    }
                    for t in profile.active_tests
                ],
                indent=2,
            )
        )
        return 0

    print(f"Actuator tests for {profile.long_name}:")
    if not profile.active_tests:
        print("  (none)")
        return 0
    key_w = max(len(t.key) for t in profile.active_tests)
    name_w = max(len(t.name) for t in profile.active_tests)
    for t in profile.active_tests:
        reqs = ",".join(hex_list(t.request_set))
        tag = "  [HAZARD]" if t.dangerous else ""
        print(f"  {t.key:<{key_w}}  {t.name:<{name_w}}  timeout={t.timeout_s:2d}s  req={reqs}{tag}")
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    auto_mode = args.ecu.strip().lower() == "auto"
    if not auto_mode:
        profile = _offline_profile(args.ecu)
        if profile.get_test(args.name) is None:
            valid = ", ".join(t.key for t in profile.active_tests) or "(none)"
            raise ValueError(f"Unknown test {args.name!r} for {profile.name}. Available: {valid}")

    if not args.sim and not args.yes and not sys.stdin.isatty():
        eprint("Refusing write/active operation without --yes when stdin is not a terminal.")
        return 1

    with open_session(args) as session:
        resolved_test = session.ecu.get_test(args.name)
        if resolved_test is None:
            valid = ", ".join(t.key for t in session.ecu.active_tests) or "(none)"
            raise ValueError(f"Unknown test {args.name!r} for {session.ecu.name}. Available: {valid}")

        req_stopped = not resolved_test.engine_running
        if not _check_real_write_preconditions(
            session,
            require_engine_stopped=req_stopped,
            force=bool(args.force),
            json_mode=bool(args.json),
        ):
            return 1

        if not args.sim and not args.yes:
            if resolved_test.warning:
                eprint(f"WARNING: {resolved_test.warning}")
            state = "engine RUNNING" if resolved_test.engine_running else "ignition ON and engine STOPPED"
            prompt = f"Run actuator test '{resolved_test.name}' (max {resolved_test.timeout_s}s; ensure {state})?"
            confirm_word = resolved_test.key if resolved_test.dangerous else None
            if not _confirm(prompt, skip=False, confirm_word=confirm_word):
                print("Cancelled.")
                return 1

        res: ActiveResult = session.run_test(resolved_test)
        if args.json:
            print(
                json.dumps(
                    {
                        "test": args.name,
                        "outcome": res.outcome.value,
                        "ok": res.ok,
                        "detail": res.detail,
                        "raw_result": res.raw_result,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[{res.outcome.value.upper()}] {res.detail}")
        return 0 if res.ok else 1


def cmd_adjusts(args: argparse.Namespace) -> int:
    profile = _offline_profile(args.ecu)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "key": a.key,
                        "name": a.name,
                        "kind": a.kind,
                        "pre_set": hex_list(a.pre_set),
                        "post_set": hex_list(a.post_set),
                        "status_byte": f"0x{a.status_byte:02X}" if a.status_byte else None,
                        "dangerous": a.dangerous,
                        "warning": a.warning,
                    }
                    for a in profile.adjustments
                ],
                indent=2,
            )
        )
        return 0

    print(f"Adjustments for {profile.long_name}:")
    if not profile.adjustments:
        print("  (none)")
        return 0
    key_w = max(len(a.key) for a in profile.adjustments)
    name_w = max(len(a.name) for a in profile.adjustments)
    for a in profile.adjustments:
        reqs = ",".join(hex_list(a.pre_set))
        tag = "  [HAZARD]" if a.dangerous else ""
        print(f"  {a.key:<{key_w}}  {a.name:<{name_w}}  type={a.kind:<7}  cmd={reqs}{tag}")
    return 0


def _interactive_onebyte(adj_name: str, initial: int, apply_fn: Callable[[int], bool]) -> None:
    print(f"{adj_name} — current raw byte: {initial} (0x{initial:02X})")
    print("Enter new byte value (0..255) to apply, or blank / 'done' to finish:")
    while True:
        try:
            raw = input("  value> ").strip().lower()
        except EOFError:
            break
        if raw in ("", "done", "quit", "exit", "q"):
            break
        try:
            val = int(raw, 0)
        except ValueError:
            print("  Invalid integer; enter 0..255.")
            continue
        if not 0 <= val <= 255:
            print("  Out of range; enter 0..255.")
            continue
        ok = apply_fn(val)
        print(f"  Applied {val} (0x{val:02X}): {'OK' if ok else 'no response'}")


def cmd_adjust(args: argparse.Namespace) -> int:
    auto_mode = args.ecu.strip().lower() == "auto"
    if not auto_mode:
        profile = _offline_profile(args.ecu)
        adj = profile.get_adjustment(args.name)
        if adj is None:
            valid = ", ".join(a.key for a in profile.adjustments) or "(none)"
            raise ValueError(f"Unknown adjustment {args.name!r} for {profile.name}. Available: {valid}")
        if adj.kind == "onebyte" and args.value is None and not sys.stdin.isatty():
            eprint(f"Adjustment {adj.key!r} is 'onebyte' and requires --value 0..255 when stdin is not a terminal.")
            return 2

    if args.value is not None and not (0 <= args.value <= 255):
        eprint("--value must be between 0 and 255.")
        return 2

    if not args.sim and not args.yes and not sys.stdin.isatty():
        eprint("Refusing write/active operation without --yes when stdin is not a terminal.")
        return 1

    with open_session(args) as session:
        resolved_adj = session.ecu.get_adjustment(args.name)
        if resolved_adj is None:
            valid = ", ".join(a.key for a in session.ecu.adjustments) or "(none)"
            raise ValueError(f"Unknown adjustment {args.name!r} for {session.ecu.name}. Available: {valid}")

        if resolved_adj.kind == "onebyte" and args.value is None and not sys.stdin.isatty():
            eprint(f"Adjustment {resolved_adj.key!r} is 'onebyte' and requires --value 0..255 when stdin is not a terminal.")
            return 2

        if not _check_real_write_preconditions(
            session,
            require_engine_stopped=True,
            force=bool(args.force),
            json_mode=bool(args.json),
        ):
            return 1

        if not args.sim and not args.yes:
            confirm_word = resolved_adj.key if resolved_adj.dangerous else None
            if resolved_adj.warning:
                eprint(f"WARNING: {resolved_adj.warning}")
            if not _confirm(f"Run ECU adjustment '{resolved_adj.name}' (ensure ignition ON, engine STOPPED)?", skip=False, confirm_word=confirm_word):
                print("Cancelled.")
                return 1

        callback = None
        if resolved_adj.kind == "onebyte" and args.value is None:
            callback = lambda initial, apply_fn: _interactive_onebyte(resolved_adj.name, initial, apply_fn)
        res = session.run_adjustment(resolved_adj, value=args.value, onebyte_callback=callback)
        if args.json:
            print(
                json.dumps(
                    {
                        "adjustment": args.name,
                        "outcome": res.outcome.value,
                        "ok": res.ok,
                        "detail": res.detail,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[{res.outcome.value.upper()}] {res.detail}")
        return 0 if res.ok else 1


def parse_hex_byte(token: str) -> int:
    text = token.strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    try:
        value = int(text, 16)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a hex byte: {token!r}") from exc
    if not 0 <= value <= 0xFF:
        raise argparse.ArgumentTypeError(f"byte out of range 00..FF: {token!r}")
    return value


def cmd_raw(args: argparse.Namespace) -> int:
    if not args.bytes:
        eprint("Give at least one hex byte, for example: iawscan raw 30")
        return 2
    high_bytes = [b for b in args.bytes if b >= 0x80]
    if high_bytes and not args.unsafe:
        eprint(
            "Refusing byte(s) >= 0x80 ("
            + ", ".join(hex_list(high_bytes))
            + "): bytes >= 0x80 enter Active Diagnostic Mode or trigger ECU commands. "
            "Pass --unsafe only if you know the exact command."
        )
        return 2
    if high_bytes and not args.sim and not args.yes:
        if not _confirm(
            "Send unsafe raw byte(s) >= 0x80 (" + ", ".join(hex_list(high_bytes)) + ") directly to ECU?",
            skip=False,
        ):
            print("Cancelled.")
            return 1
    with open_session(args) as session:
        for value in args.bytes:
            result = session.raw_query(value, allow_active=bool(args.unsafe))
            if result.ok and result.echo is not None and result.response is not None:
                print(f"TX 0x{value:02X}  echo 0x{result.echo:02X}  RX 0x{result.response:02X}")
            elif result.echo is not None:
                print(f"TX 0x{value:02X}  echo 0x{result.echo:02X}  no response")
            else:
                print(f"TX 0x{value:02X}  no response")
        return 0


def _shell_help() -> None:
    print(
        "Interactive commands:\n"
        "  info                    Show ECU identity and connection info\n"
        "  diagnose                Run full diagnostic check (faults + live + notes)\n"
        "  codes [all]             Read engine and FIAT CODE fault codes\n"
        "  clear [--force]         Clear stored fault codes (prompts for confirmation)\n"
        "  live [k1,k2...]         Read one snapshot of live parameters\n"
        "  tests                   List actuator tests for connected ECU\n"
        "  test <key>              Run an actuator test\n"
        "  adjusts                 List adjustments / resets for connected ECU\n"
        "  adjust <key> [0..255]   Run an adjustment or reset\n"
        "  raw <hex...>            Send raw passive single-byte queries\n"
        "  record start|stop       Start or stop CSV data logging (requires --record)\n"
        "  reconnect               Re-send 1200-baud passive diagnostic init\n"
        "  help                    Show this help\n"
        "  quit / exit             Close session and exit"
    )


def cmd_shell(args: argparse.Namespace) -> int:
    with open_session(args) as session:
        print_connection_summary(session)
        print("Type 'help' for commands, 'quit' to exit.")
        while True:
            try:
                line = input("iaw> ").strip()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue
            if not line:
                continue
            try:
                parts = shlex.split(line)
            except ValueError as exc:
                eprint(f"Parse error: {exc}")
                continue
            op, rest = parts[0].lower(), parts[1:]
            try:
                if op in ("quit", "exit", "q"):
                    break
                elif op in ("help", "?"):
                    _shell_help()
                elif op == "info":
                    print_info(session)
                elif op == "diagnose":
                    print_diagnosis(session.diagnose(), session)
                elif op == "codes":
                    include_all = "all" in rest or "--all" in rest
                    print_faults(session.read_fault_codes(include_inactive=include_all), session, include_all)
                elif op == "clear":
                    force = "--force" in rest or "force" in rest
                    before = session.read_fault_codes()
                    if not before.engine and not before.immo and not force:
                        print("No fault codes to clear (pass 'clear --force' to send command anyway).")
                        continue
                    if not _check_real_write_preconditions(session, require_engine_stopped=True, force=force):
                        continue
                    if not session.is_simulation and not _confirm("Erase stored fault codes?", skip=False):
                        print("Cancelled.")
                        continue
                    res, after = session.clear_fault_codes(verify=True)
                    print(f"[{res.outcome.value.upper()}] {res.detail}")
                    if after is not None:
                        print_faults(after, session)
                elif op == "live":
                    keys = [k for arg in rest for k in arg.split(",") if k.strip()] or None
                    print_values(session.read_live_values(keys))
                elif op == "tests":
                    for t in session.ecu.active_tests:
                        print(f"  {t.key:<18}  {t.name} (timeout {t.timeout_s}s)")
                    if not session.ecu.active_tests:
                        print("  (none)")
                elif op == "test":
                    if not rest:
                        print("Usage: test <key>")
                        continue
                    force = "--force" in rest
                    test_key = next((tok for tok in rest if not tok.startswith("-")), "")
                    if not test_key:
                        print("Usage: test <key>")
                        continue
                    t_def = session.ecu.get_test(test_key)
                    req_stopped = True if t_def is None else (not t_def.engine_running)
                    if not _check_real_write_preconditions(session, require_engine_stopped=req_stopped, force=force):
                        continue
                    if t_def is not None and t_def.warning:
                        eprint(f"WARNING: {t_def.warning}")
                    confirm_word = t_def.key if (t_def is not None and t_def.dangerous) else None
                    if not session.is_simulation and not _confirm(f"Run test '{test_key}'?", skip=False, confirm_word=confirm_word):
                        print("Cancelled.")
                        continue
                    res = session.run_test(test_key)
                    print(f"[{res.outcome.value.upper()}] {res.detail}")
                elif op == "adjusts":
                    for a in session.ecu.adjustments:
                        tag = " [HAZARD]" if a.dangerous else ""
                        print(f"  {a.key:<18}  {a.name} ({a.kind}){tag}")
                    if not session.ecu.adjustments:
                        print("  (none)")
                elif op == "adjust":
                    if not rest:
                        print("Usage: adjust <key> [0..255]")
                        continue
                    force = "--force" in rest
                    pos = [tok for tok in rest if not tok.startswith("-")]
                    if not pos:
                        print("Usage: adjust <key> [0..255]")
                        continue
                    val = int(pos[1], 0) if len(pos) > 1 else None
                    adj = session.ecu.get_adjustment(pos[0])
                    if adj is None:
                        print(f"Unknown adjustment: {pos[0]}")
                        continue
                    if not _check_real_write_preconditions(session, require_engine_stopped=True, force=force):
                        continue
                    if adj.warning:
                        eprint(f"WARNING: {adj.warning}")
                    confirm_word = adj.key if adj.dangerous else None
                    if not session.is_simulation and not _confirm(f"Run adjustment '{adj.name}'?", skip=False, confirm_word=confirm_word):
                        print("Cancelled.")
                        continue
                    cb = None
                    if adj.kind == "onebyte" and val is None:
                        cb = lambda initial, fn: _interactive_onebyte(adj.name, initial, fn)
                    res = session.run_adjustment(adj, value=val, onebyte_callback=cb)
                    print(f"[{res.outcome.value.upper()}] {res.detail}")
                elif op == "raw":
                    if not rest:
                        print("Usage: raw [--unsafe] <hex...>")
                        continue
                    unsafe = "--unsafe" in rest
                    toks = [t for t in rest if t != "--unsafe"]
                    if not toks:
                        print("Usage: raw [--unsafe] <hex...>")
                        continue
                    bytes_to_send = [parse_hex_byte(tok) for tok in toks]
                    high_bytes = [b for b in bytes_to_send if b >= 0x80]
                    if high_bytes and not unsafe:
                        print("Refusing byte(s) >= 0x80 without --unsafe.")
                        continue
                    if high_bytes and not session.is_simulation and not _confirm(
                        "Send unsafe raw byte(s) >= 0x80 (" + ", ".join(hex_list(high_bytes)) + ")?",
                        skip=False,
                    ):
                        print("Cancelled.")
                        continue
                    for b in bytes_to_send:
                        r = session.raw_query(b, allow_active=unsafe)
                        if r.ok and r.echo is not None and r.response is not None:
                            print(f"TX 0x{b:02X}  echo 0x{r.echo:02X}  RX 0x{r.response:02X}")
                        else:
                            print(f"TX 0x{b:02X}  no response")
                elif op == "record":
                    if session.recorder is None:
                        print("Recording is disabled; start shell with '--record DIR' to enable.")
                        continue
                    sub = rest[0].lower() if rest else "status"
                    if sub == "start":
                        session.start_recording()
                        print(f"Recording data to {session.recorder.directory}")
                    elif sub == "stop":
                        session.stop_recording()
                        print("Data recording stopped.")
                    else:
                        print(f"Recording {'active' if session.recorder.is_recording_data else 'paused'} in {session.recorder.directory}")
                elif op == "reconnect":
                    session.reconnect()
                    print("Passive diagnostics re-initialized.")
                else:
                    print(f"Unknown command: {op}. Type 'help' for a list.")
            except (IAWScanError, PortError, ValueError, serial.SerialException) as exc:
                eprint(f"Error: {exc}")
    return 0


def print_airbag_info(info: AirbagConnectionInfo) -> None:
    print(f"Port:        {info.port or '(simulation)'}")
    print(f"Protocol:    {info.protocol.upper()} @ {info.baud} baud")
    print(f"Init byte:   0x{info.wire_byte:02X}")
    print(f"ISO keyword: {' '.join(f'{b:02X}' for b in info.keyword)}")
    if info.id_strings:
        print("ECU IDs:")
        for line in info.id_strings:
            print(f"  {line}")
    elif info.raw_id_blocks:
        print("ECU ID blocks (raw hex):")
        for blk in info.raw_id_blocks:
            print(f"  {blk.hex(' ').upper()}")
    else:
        print("ECU IDs:     (none received)")
    if info.session_dir:
        print(f"Recording to: {info.session_dir}")
    if info.simulation:
        print("Mode:        SIMULATION (read-only)")


def print_airbag_faults(report: AirbagFaultReport) -> None:
    print_airbag_info(report.info)
    print()
    if report.decoded_faults is not None:
        df = report.decoded_faults
        print(f"Airbag fault (0x02):        {df['airbag_fault_code']} - {df['airbag_fault_text']}")
        print(f"Pretensioner fault (0x0B):  {df['pretensioner_fault_code']} - {df['pretensioner_fault_text']}")
        print(f"Defective index 1 (0x03):   {df['defective_index_1']}")
        if "key_on_since_failure" in df:
            print(f"Key ON since failure (0x08): {df['key_on_since_failure']}")
        print(f"Time elapsed 1 (0x09):      {df['time_elapsed_1']}")
        print(f"Write protect (0x01):       {df['write_protect']}")
        return
    if not report.groups:
        print("Stored fault bytes: none (0 bytes returned by 0x07 ReadTroubleCodes).")
        return
    print(f"Raw fault payload ({len(report.raw_payload)} bytes): {report.raw_payload.hex(' ').upper()}")
    print(f"Fault groups ({len(report.groups)}):")
    for group in report.groups:
        suffix = "" if len(group.raw) == 5 else f" ({len(group.raw)} bytes)"
        print(f"  [{group.index}] {group.hex}{suffix}")


def _airbag_attempt_printer(quiet: bool) -> Callable[[str, int, int, int, int], None] | None:
    if quiet:
        return None

    def _on_attempt(protocol: str, baud: int, wire_byte: int, idx: int, total: int) -> None:
        eprint(
            f"Probing Airbag ECU ({idx}/{total}): {protocol.upper()} @ {baud} baud, "
            f"5-baud init byte 0x{wire_byte:02X}..."
        )

    return _on_attempt


def _print_airbag_hardware_notice(args: argparse.Namespace) -> None:
    if args.sim or args.json:
        return
    eprint(
        "Read-only Airbag scan: connect the 3-pin adapter to the cabin Airbag plug "
        "(White/Red + Black/Violet), supply +12 V/ground on the adapter clips, "
        "and set ignition ON (MAR), engine OFF."
    )


def cmd_airbag_info(args: argparse.Namespace) -> int:
    _print_airbag_hardware_notice(args)
    info = read_airbag_info(
        port=args.port,
        protocol=args.protocol,
        baud=args.baud,
        addr=args.addr,
        simulate=bool(args.sim),
        record_dir=args.record,
        on_attempt=_airbag_attempt_printer(quiet=bool(args.json or args.sim)),
    )
    if args.json:
        print(json.dumps(info.to_dict(), indent=2))
    else:
        print_airbag_info(info)
    return 0


def cmd_airbag_faults(args: argparse.Namespace) -> int:
    _print_airbag_hardware_notice(args)
    report = read_airbag_faults(
        port=args.port,
        protocol=args.protocol,
        baud=args.baud,
        addr=args.addr,
        simulate=bool(args.sim),
        record_dir=args.record,
        on_attempt=_airbag_attempt_printer(quiet=bool(args.json or args.sim)),
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print_airbag_faults(report)
    return 0


def cmd_airbag_clear(args: argparse.Namespace) -> int:
    if not args.sim and not args.yes and not sys.stdin.isatty():
        eprint("Refusing Airbag clear without --yes when stdin is not a terminal.")
        return 2

    if not args.sim and not args.json:
        eprint(
            "Airbag CLEAR (write operation): connect the 3-pin adapter to the cabin Airbag plug, "
            "supply +12 V/ground on the adapter clips, and ensure ignition is ON (MAR) and engine is OFF."
        )

    def _confirm_clear(info: AirbagConnectionInfo, before: Any) -> bool:
        if not args.json:
            print_airbag_info(info)
            print()
            df = before.to_dict()
            print(f"Current airbag fault (0x02): {df['airbag_fault_code']} - {df['airbag_fault_text']}")
            print(f"Write protect (0x01):        {df['write_protect']}")
            print()
        return _confirm(
            "Ensure ignition is ON (MAR) and engine is OFF. Send Allied 1F clear frame (04 FB 04 FB)?",
            skip=False,
        )

    info, before, result = clear_airbag_faults(
        port=args.port,
        protocol=args.protocol,
        baud=args.baud,
        addr=args.addr,
        simulate=bool(args.sim),
        force=bool(args.force),
        confirm_write=bool(args.sim or args.yes),
        record_dir=args.record,
        on_attempt=_airbag_attempt_printer(quiet=bool(args.json or args.sim)),
        confirm_fn=None if (args.sim or args.yes) else _confirm_clear,
    )

    if result is None:
        if before.airbag_fault_code == 0x00 and not args.force:
            if args.json:
                print(
                    json.dumps(
                        {
                            "cleared": False,
                            "outcome": "nothing_to_clear",
                            "info": info.to_dict(),
                            "before": before.to_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                print_airbag_info(info)
                print("\nNo airbag fault stored in register 0x02 (pass --force to send 04 FB 04 FB anyway).")
            return 0
        if args.json:
            print(
                json.dumps(
                    {
                        "cleared": False,
                        "outcome": "cancelled",
                        "info": info.to_dict(),
                        "before": before.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            print("Cancelled; no clear frame sent.")
        return 1

    if args.json:
        payload = result.to_dict()
        payload["info"] = info.to_dict()
        print(json.dumps(payload, indent=2))
        return 0 if result.cleared else 1

    print_airbag_info(info)
    print()
    print(f"Sent clear frame: {result.tx_frame.hex(' ').upper()}")
    rx_text = result.rx_reply.hex(" ").upper() if result.rx_reply else "(no reply)"
    ack_note = " (ACK)" if result.rx_reply == bytes((0x04, 0xFB, 0xFF, 0x00)) else ""
    print(f"Raw ECU reply:    {rx_text}{ack_note}")
    print()
    before_d = result.before.to_dict()
    after_d = result.after.to_dict()
    print(f"Before (0x02):    {before_d['airbag_fault_code']} - {before_d['airbag_fault_text']}")
    print(f"After  (0x02):    {after_d['airbag_fault_code']} - {after_d['airbag_fault_text']}")
    print(f"After  (0x0B):    {after_d['pretensioner_fault_code']} - {after_d['pretensioner_fault_text']}")
    print(f"After  (0x01):    {after_d['write_protect']}")
    print()
    print("OK: register 0x02 cleared to 0x00." if result.cleared else "Notice: register 0x02 is still non-zero after clear.")
    return 0 if result.cleared else 1


def _add_airbag_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--port", "-p",
        default=argparse.SUPPRESS,
        help="serial port (default: auto-detect /dev/serial/by-id or /dev/ttyUSB*)",
    )
    parser.add_argument(
        "--protocol",
        choices=("auto", "allied1f", "fiat9141", "kwp71"),
        default="auto",
        help="Airbag protocol: auto (default), allied1f, fiat9141, or kwp71",
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=None,
        help="baud rate override (default: 4800 for FIAT-9141/KWP-71)",
    )
    parser.add_argument(
        "--addr",
        type=parse_hex_byte,
        default=None,
        metavar="HEX",
        help="5-baud slow-init wire byte override (e.g. 0x80 or 0x00)",
    )
    parser.add_argument(
        "--sim",
        action="store_true",
        default=argparse.SUPPRESS,
        help="run in offline simulation mode without connecting to a car",
    )
    parser.add_argument(
        "--record",
        nargs="?",
        const="sessions",
        default=argparse.SUPPRESS,
        metavar="DIR",
        help="record session.json and wire.jsonl (default dir: ./sessions)",
    )
    parser.add_argument("--json", action="store_true", help="output JSON")


def _add_conn_args(parser: argparse.ArgumentParser, is_top_level: bool = False) -> None:
    d = (lambda val: val) if is_top_level else (lambda _val: argparse.SUPPRESS)
    parser.add_argument(
        "--port", "-p",
        default=d(None),
        help="serial port (default: auto-detect /dev/serial/by-id or /dev/ttyUSB*)",
    )
    parser.add_argument(
        "--ecu", "-e",
        default=d("iaw18fd"),
        help="ECU profile: iaw18fd (default), iaw18f, iaw16f, iaw8f_68, iaw04k, code, or auto",
    )
    parser.add_argument(
        "--wait", "-w",
        type=float,
        default=d(3.0),
        metavar="SECONDS",
        help="listen this long at 1200 baud for ignition-on ISO announcement (default: 3; 0 disables)",
    )
    parser.add_argument(
        "--compat",
        action="store_true",
        default=d(False),
        help="use 20 ms inter-byte polling delay instead of 4 ms (for finicky adapters)",
    )
    parser.add_argument(
        "--sim",
        action="store_true",
        default=d(False),
        help="run in offline simulation mode without connecting to a car",
    )
    if is_top_level:
        parser.add_argument(
            "--record-dir",
            dest="record",
            default=None,
            metavar="DIR",
            help="record session.json, events.jsonl, and data.csv into DIR",
        )
    else:
        parser.add_argument(
            "--record",
            nargs="?",
            const="sessions",
            default=argparse.SUPPRESS,
            metavar="DIR",
            help="record session.json, events.jsonl, and data.csv (default dir: ./sessions)",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iawscan",
        description=(
            "Diagnostics library and CLI for pre-EOBD Magneti/Weber-Marelli IAW ECUs "
            "(IAW-18FD, IAW-18F, IAW-16F, IAW-8F.68, IAW-04K.P8, FIAT CODE) "
            "over a KKL 409.1 K-line cable."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_conn_args(parser, is_top_level=True)
    sub = parser.add_subparsers(dest="command", required=True)

    p_ports = sub.add_parser("ports", help="list serial ports and detected USB chips")
    p_ports.add_argument("--json", action="store_true", help="output JSON")
    p_ports.set_defaults(func=cmd_ports)

    p_ecus = sub.add_parser("ecus", help="list supported ECU profiles and vehicles")
    p_ecus.add_argument("--json", action="store_true", help="output JSON")
    p_ecus.set_defaults(func=cmd_ecus)

    p_cable = sub.add_parser(
        "cable-test",
        help="test the KKL cable's K-line echo (requires 12 V on the adapter clips)",
    )
    p_cable.add_argument("--port", "-p", default=argparse.SUPPRESS, help="serial port (default: auto-detect)")
    p_cable.add_argument("--json", action="store_true", help="output JSON")
    p_cable.set_defaults(func=cmd_cable_test)

    p_info = sub.add_parser("info", help="connect and read ECU identity")
    _add_conn_args(p_info)
    p_info.add_argument("--json", action="store_true", help="output JSON")
    p_info.set_defaults(func=cmd_info)

    p_diag = sub.add_parser("diagnose", help="full diagnostic check (identity + faults + live snapshot + notes)")
    _add_conn_args(p_diag)
    p_diag.add_argument("--json", action="store_true", help="output JSON")
    p_diag.set_defaults(func=cmd_diagnose)

    p_codes = sub.add_parser("codes", help="read fault codes")
    _add_conn_args(p_codes)
    p_codes.add_argument("--all", action="store_true", help="include fault entries with no active flags")
    p_codes.add_argument("--watch", action="store_true", help="poll fault codes continuously")
    p_codes.add_argument("--interval", "-i", type=float, default=1.0, metavar="SECONDS", help="delay between polls when --watch is set")
    p_codes.add_argument("--json", action="store_true", help="output JSON")
    p_codes.set_defaults(func=cmd_codes)

    p_clear = sub.add_parser("clear", help="erase stored fault codes (write operation)")
    _add_conn_args(p_clear)
    p_clear.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompt")
    p_clear.add_argument("--force", action="store_true", help="send clear command even if no fault codes are currently shown")
    p_clear.add_argument("--verify", action="store_true", help="re-read fault codes after clearing")
    p_clear.add_argument("--json", action="store_true", help="output JSON")
    p_clear.set_defaults(func=cmd_clear)

    p_live = sub.add_parser("live", help="read live parameter values")
    _add_conn_args(p_live)
    p_live.add_argument("--params", help="comma-separated parameter keys (e.g. rpm,water_temp,battery)")
    p_live.add_argument("--list-params", action="store_true", help="list parameter keys for --ecu and exit")
    p_live.add_argument("--count", "-n", type=int, default=1, metavar="N", help="number of samples; 0 = continuous (default: 1)")
    p_live.add_argument("--interval", "-i", type=float, default=0.5, metavar="SECONDS", help="delay between samples (default: 0.5)")
    p_live.add_argument("--json", action="store_true", help="output JSON (JSON Lines if multiple samples)")
    p_live.set_defaults(func=cmd_live)

    p_tests = sub.add_parser("tests", help="list actuator tests for --ecu (offline)")
    _add_conn_args(p_tests)
    p_tests.add_argument("--json", action="store_true", help="output JSON")
    p_tests.set_defaults(func=cmd_tests)

    p_test = sub.add_parser("test", help="run an actuator test (active diagnostic write operation)")
    _add_conn_args(p_test)
    p_test.add_argument("name", help="test key or name (see 'iawscan tests')")
    p_test.add_argument("--yes", "-y", action="store_true", help="skip safety confirmation prompt")
    p_test.add_argument("--force", action="store_true", help="override engine-running precondition check")
    p_test.add_argument("--json", action="store_true", help="output JSON")
    p_test.set_defaults(func=cmd_test)

    p_adjusts = sub.add_parser("adjusts", help="list ECU adjustments and resets for --ecu (offline)")
    _add_conn_args(p_adjusts)
    p_adjusts.add_argument("--json", action="store_true", help="output JSON")
    p_adjusts.set_defaults(func=cmd_adjusts)

    p_adjust = sub.add_parser("adjust", help="run an ECU adjustment or adaptation reset (write operation)")
    _add_conn_args(p_adjust)
    p_adjust.add_argument("name", help="adjustment key or name (see 'iawscan adjusts')")
    p_adjust.add_argument("--value", type=int, help="byte value (0..255) for onebyte adjustments (e.g. trim-set)")
    p_adjust.add_argument("--yes", "-y", action="store_true", help="skip safety confirmation prompt")
    p_adjust.add_argument("--force", action="store_true", help="override engine-running precondition check")
    p_adjust.add_argument("--json", action="store_true", help="output JSON")
    p_adjust.set_defaults(func=cmd_adjust)

    p_raw = sub.add_parser("raw", help="send raw single-byte passive queries (hex; 0x00..0x7F unless --unsafe)")
    _add_conn_args(p_raw)
    p_raw.add_argument("--unsafe", action="store_true", help="allow sending bytes >= 0x80 (active/write range)")
    p_raw.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompt when --unsafe is set")
    p_raw.add_argument("bytes", nargs="*", type=parse_hex_byte, metavar="BYTE")
    p_raw.set_defaults(func=cmd_raw)

    p_shell = sub.add_parser("shell", help="open an interactive diagnostic session")
    _add_conn_args(p_shell)
    p_shell.set_defaults(func=cmd_shell)

    p_airbag = sub.add_parser(
        "airbag",
        help="Allied 1F / FIAT-9141 / KWP-71 Airbag ECU diagnostics (cabin 3-pin plug)",
    )
    airbag_sub = p_airbag.add_subparsers(dest="airbag_command", required=True)

    p_ab_info = airbag_sub.add_parser(
        "info",
        help="read Airbag ECU ISO keyword and identification strings (read-only)",
    )
    _add_airbag_args(p_ab_info)
    p_ab_info.set_defaults(func=cmd_airbag_info)

    p_ab_faults = airbag_sub.add_parser(
        "faults",
        help="read Airbag ECU identity and stored fault bytes (read-only)",
    )
    _add_airbag_args(p_ab_faults)
    p_ab_faults.set_defaults(func=cmd_airbag_faults)

    p_ab_clear = airbag_sub.add_parser(
        "clear",
        help="send Allied 1F clear-errors frame 04 FB 04 FB and re-read faults (write operation)",
    )
    _add_airbag_args(p_ab_clear)
    p_ab_clear.set_defaults(protocol="allied1f", func=cmd_airbag_clear)
    p_ab_clear.add_argument("--yes", "-y", action="store_true", help="skip confirmation prompt")
    p_ab_clear.add_argument(
        "--force",
        action="store_true",
        help="send 04 FB 04 FB even if register 0x02 currently reads 0x00",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (IAWScanError, PortError, ValueError, serial.SerialException) as exc:
        eprint(f"Error: {exc}")
        return 1
    except KeyboardInterrupt:
        eprint("\nStopped.")
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
