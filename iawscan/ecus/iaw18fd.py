"""Magneti Marelli IAW-18FD/1G7 MPI ECU profile (Lancia Y 1.2 16V, Punto 1.2 16V, etc.)."""

from __future__ import annotations

from ..models import AdjustDef, ErrorDef, Fault, ParameterDef, TestDef
from .base import (
    ECUProfile,
    IMMO_ERRORS,
    WARN_COIL,
    WARN_FUEL_PUMP,
    WARN_INJECTORS,
    WARN_TOGGLE_AUTOCAL,
    dec_injection,
    dec_offset128,
    dec_periode,
    dec_signed8,
    dec_signed16,
    decode_err_18f,
    scale,
    status_bit,
)


class IAW18FD(ECUProfile):
    id = "iaw18fd"
    name = "IAW-18FD/1G7"
    long_name = "Magneti-Marelli IAW-18FD/1G7 MPI"
    supports_immo = True

    cars = {
        "5531800D1629": "Punto 1242 FIRE 16V CEE F2",
        "5531808C16A8": "Siena 1.4 8V (IAW-1G7SP)",
        "553180081523": "Palio 1.0 8V (IAW-1G7SD)",
    }

    parameters = (
        ParameterDef("rpm", "Engine Speed", "RPM", (0x01, 0x02), dec_periode(15_000_000.0), 0),
        ParameterDef("injection_ms", "Injection Duration", "ms", (0x03, 0x04), dec_injection(500.0), 2),
        ParameterDef("advance", "Ignition Advance", "°", (0x05,), scale(0x05, 0.5), 2),
        ParameterDef("map", "Manifold Absolute Pressure", "hPa", (0x06,), scale(0x06, 3.876, 122.6), 0),
        ParameterDef("air_temp", "Air Temperature", "°C", (0x07,), scale(0x07, 0.666, -40.0), 0),
        ParameterDef("water_temp", "Water Temperature", "°C", (0x08,), scale(0x08, 0.666, -40.0), 0),
        ParameterDef("throttle", "Throttle Opening Angle", "°", (0x09,), scale(0x09, 0.4228), 2),
        ParameterDef("battery", "Battery Voltage", "V", (0x0A,), scale(0x0A, 0.06424), 2),
        ParameterDef("lambda_corr", "Lambda Probe Correction", "", (0x0B,), scale(0x0B, 0.00196, 0.75), 2),
        ParameterDef("lambda_mv", "Lambda Probe Voltage", "mV", (0x6F,), scale(0x6F, 5.4348), 2),
        ParameterDef("stepper_pos", "Idle Stepper Motor Position", "steps", (0x0C,), scale(0x0C, 1.0), 0),
        ParameterDef("stepper_integral", "Idle Stepper Integral Gain", "", (0x0D,), dec_signed8(0x0D), 0),
        ParameterDef("stepper_prop", "Idle Stepper Proportional Gain", "", (0x0E,), dec_signed8(0x0E), 0),
        ParameterDef("trimmer", "Trimmer Position", "steps", (0x0F,), dec_offset128(0x0F), 0),
        ParameterDef("autocal", "Autocalibration Correction", "", (0x10, 0x11), dec_signed16(0x10, 0x11), 0),
        ParameterDef("autocal_ac", "Autocalibration Correction with A/C", "", (0x12, 0x13), dec_signed16(0x12, 0x13), 0),
        ParameterDef("idle_rpm", "Idle Engine Speed", "RPM", (0x16,), scale(0x16, 8.0), 0),
        ParameterDef("idle_offset", "Idle Engine Speed Offset", "RPM", (0x15,), dec_offset128(0x15, 8.0), 0),
        ParameterDef("offset1", "Autocalibration Injection Offset @ ZONE 1", "ms", (0x22,), dec_signed8(0x22, 0.016), 3),
        ParameterDef("offset2", "Autocalibration Injection Offset @ ZONE 2", "ms", (0x23,), dec_signed8(0x23, 0.016), 3),
        ParameterDef("offset3", "Autocalibration Injection Offset @ ZONE 3", "ms", (0x24,), dec_signed8(0x24, 0.016), 3),
        ParameterDef("offset4", "Autocalibration Injection Offset @ ZONE 4", "ms", (0x25,), dec_signed8(0x25, 0.016), 3),
        ParameterDef("offset5", "Autocalibration Injection Offset @ ZONE 5", "ms", (0x26,), dec_signed8(0x26, 0.016), 3),
        ParameterDef("offset6", "Autocalibration Injection Offset @ ZONE 6", "ms", (0x27,), dec_signed8(0x27, 0.016), 3),
        ParameterDef("offset_idle", "Autocalibration Injection Offset @ IDLE", "ms", (0x28,), dec_signed8(0x28, 0.004), 3),
        ParameterDef("engine_running", "Engine Running", "", (0x36,), status_bit(0x36, 1), boolean=True),
        ParameterDef("sensors_ok", "Sensor Signals OK", "", (0x36,), status_bit(0x36, 2), boolean=True),
        ParameterDef("throttle_minmax", "Throttle at Min/Max", "", (0x36,), status_bit(0x36, 3), boolean=True),
        ParameterDef("closed_loop", "Lambda Sensor in Closed Loop", "", (0x36,), status_bit(0x36, 4), boolean=True),
        ParameterDef("ac_on", "Air Conditioner ON", "", (0x36,), status_bit(0x36, 5), boolean=True),
        ParameterDef("mix_autocal_ok", "Mixture AutoCalibration ENABLED", "", (0x36,), status_bit(0x36, 6), boolean=True),
        ParameterDef("knock_advance", "Ignition Advance Decrased for Knocking", "", (0x37,), status_bit(0x37, 4), boolean=True),
        ParameterDef("stepper_autocal_ok", "Stepper AutoCalibration ENABLED", "", (0x37,), status_bit(0x37, 5), boolean=True),
        ParameterDef("gear_engaged", "Gear Engaged", "", (0x37,), status_bit(0x37, 6), boolean=True),
    )

    active_tests = (
        TestDef("fuel-pump", "Fuel Pump Relay", (0x80,), 30, False, True, WARN_FUEL_PUMP),
        TestDef("injectors", "Injectors", (0x81,), 10, False, True, WARN_INJECTORS),
        TestDef("coil1", "Coil 1", (0x82,), 5, False, True, WARN_COIL),
        TestDef("coil2", "Coil 2", (0x83,), 5, False, True, WARN_COIL),
        TestDef("evap", "EVAP Valve", (0x85,), 7, False),
        TestDef("rev-meter", "REV Meter", (0x86,), 2, False),
        TestDef("ac-relay", "AC Relay", (0x87,), 30, False),
        TestDef("mil", "MIL Lamp", (0x88,), 30, False),
        TestDef("egr", "EGR Valve", (0x89,), 30, False),
        TestDef("consumption-meter", "Consumption Meter", (0x8A,), 30, False),
    )

    adjustments = (
        AdjustDef("toggle-trim-ac", "Toggle fuel trim autocalibration", "toggle", (0x8D,), dangerous=True, warning=WARN_TOGGLE_AUTOCAL),
        AdjustDef("toggle-step-ac", "Toggle idle stepper autocalibration", "toggle", (0x91,), dangerous=True, warning=WARN_TOGGLE_AUTOCAL),
        AdjustDef("trim-reset", "Fuel trim autocalibration reset", "toggle", (0x8D, 0x8D)),
        AdjustDef("step-reset", "Idle stepper autocalibration reset", "toggle", (0x91, 0x91)),
    )

    engine_err_requests = (
        0x30, 0x31, 0x32, 0x33, 0x34, 0x35,
        0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E,
        0x40, 0x41, 0x42, 0x43, 0x44, 0x45,
    )
    immo_err_requests = (0x71, 0x72)
    clear_codes_request = 0x84
    clear_codes_timeout_s = 10

    engine_errors = (
        ErrorDef("Throttle Position Sensor", 0x30, 0x39, 0x40, 0, 0x35, 0x3E, 0x45, 5, "Short to GND", "Short to +Vcc"),
        ErrorDef("Unknown INPUT ERROR (2)", 0x30, 0x39, 0x40, 1),
        ErrorDef("Lambda Sensor", 0x30, 0x39, 0x40, 2),
        ErrorDef("Water Temperature Sensor", 0x30, 0x39, 0x40, 3, 0x35, 0x3E, 0x45, 3, "Short to GND", "Short to +Vcc"),
        ErrorDef("Air Temperature Sensor", 0x30, 0x39, 0x40, 4, 0x35, 0x3E, 0x45, 4, "Short to GND", "Short to +Vcc"),
        ErrorDef("Battery Voltage", 0x30, 0x39, 0x40, 5),
        ErrorDef("Idle Regulation", 0x30, 0x39, 0x40, 6, 0x35, 0x3E, 0x45, 1, "No Air", "Too Much Air"),
        ErrorDef("Knocking Sensor", 0x30, 0x39, 0x40, 7),
        ErrorDef("Injectors (group 1)", 0x31, 0x3A, 0x41, 0, 0x34, 0x3D, 0x44, 0, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Ignition Coil 1", 0x31, 0x3A, 0x41, 1, 0x34, 0x3D, 0x44, 1, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Ignition Coil 2", 0x31, 0x3A, 0x41, 2, 0x34, 0x3D, 0x44, 2, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Idle Stepper Motor", 0x31, 0x3A, 0x41, 3, 0x34, 0x3D, 0x44, 3, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("EVAP Valve", 0x31, 0x3A, 0x41, 4, 0x34, 0x3D, 0x44, 4, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Air Conditioner", 0x31, 0x3A, 0x41, 5, 0x34, 0x3D, 0x44, 5, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Fuel Pump", 0x31, 0x3A, 0x41, 6, 0x34, 0x3D, 0x44, 6, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("MIL Lamp", 0x31, 0x3A, 0x41, 7, 0x34, 0x3D, 0x44, 7, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Unknown OUTPUT Error (1a)", 0x32, 0x3B, 0x42, 0),
        ErrorDef("Unknown OUTPUT Error (2a)", 0x32, 0x3B, 0x42, 1),
        ErrorDef("Unknown OUTPUT Error (3a)", 0x32, 0x3B, 0x42, 2),
        ErrorDef("Injectors (group 2)", 0x32, 0x3B, 0x42, 3, 0x35, 0x3E, 0x45, 7, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Mixture ratio", 0x32, 0x3B, 0x42, 4, 0x35, 0x3E, 0x45, 6, "Max LEAN", "Max RICH"),
        ErrorDef("Waste Gate", 0x32, 0x3B, 0x42, 5),
        ErrorDef("Consumption Meter", 0x32, 0x3B, 0x42, 6),
        ErrorDef("MAP Sensor", 0x32, 0x3B, 0x42, 7, 0x35, 0x3E, 0x45, 0, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Autocalibration Parameter", 0x33, 0x3C, 0x43, 0, 0x35, 0x3E, 0x45, 2, "Max LEAN", "Max RICH"),
        ErrorDef("RAM", 0x33, 0x3C, 0x43, 1),
        ErrorDef("ROM", 0x33, 0x3C, 0x43, 2),
        ErrorDef("EEPROM", 0x33, 0x3C, 0x43, 3),
        ErrorDef("CPU", 0x33, 0x3C, 0x43, 4),
        ErrorDef("TDC/RPM Sensor", 0x33, 0x3C, 0x43, 5),
        ErrorDef("Automatic Transmission", 0x33, 0x3C, 0x43, 6),
        ErrorDef("EGR Valve", 0x33, 0x3C, 0x43, 7),
    )

    immo_errors = IMMO_ERRORS

    def check_iso(self, iso: str | None) -> bool:
        if not iso or len(iso) < 8:
            return False
        return iso[2:8].upper() in ("31800D", "31808C", "318008")

    def check_codric(self, codric: str | None) -> bool:
        if not codric or len(codric) < 5:
            return False
        return codric[:5] in ("61600", "61602")

    def decode_engine_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        return decode_err_18f(self.engine_errors, raw, include_inactive)
