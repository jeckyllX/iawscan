"""Magneti Marelli IAW-8F/18F MPI ECU profile."""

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
    decode_err_18f,
    scale,
    status_bit,
)


class IAW18F(ECUProfile):
    id = "iaw18f"
    name = "IAW-8F/18F"
    long_name = "Magneti-Marelli IAW-8F/18F MPI"
    supports_immo = True

    cars = {
        "55318002941C": "Punto 75 1.2 Fire 8V ECE F2",
        "5531808A1323": "Punto 75 1.2 Fire 8V ECE ECOL",
        "5531800E97AB": "Palio 1.2 Fire 8V ECE F2",
        "5531800794A1": "Delta/Dedra Bn/Sw 1.8 ECE F2",
        "55318083949D": "Alfa 145/146 1.3 Boxer ECE F2",
        "55318085941F": "Delta 1.8 90 CV ECE F2",
        "553180869420": "Tipo/Tempra Bn/Sw 1.8 ECE F2",
    }

    parameters = (
        ParameterDef("rpm", "Engine Speed", "RPM", (0x01, 0x02), dec_periode(15_000_000.0), 0),
        ParameterDef("injection_ms", "Injection Duration", "ms", (0x03, 0x04), dec_injection(500.0), 2),
        ParameterDef("advance", "Ignition Advance", "°", (0x05,), scale(0x05, 0.5), 2),
        ParameterDef("map", "Manifold Absolute Pressure", "hPa", (0x06,), scale(0x06, 4.0), 0),
        ParameterDef("air_temp", "Air Temperature", "°C", (0x07,), scale(0x07, 1.0, -40.0), 0),
        ParameterDef("water_temp", "Water Temperature", "°C", (0x08,), scale(0x08, 1.0, -40.0), 0),
        ParameterDef("throttle", "Throttle Opening Angle", "°", (0x09,), scale(0x09, 0.4234, -2.9638), 2),
        ParameterDef("battery", "Battery Voltage", "V", (0x0A,), scale(0x0A, 0.0625), 2),
        ParameterDef("lambda_corr", "Lambda Probe Correction", "", (0x0B,), scale(0x0B, 0.00196, 0.75), 2),
        ParameterDef("stepper_pos", "Idle Stepper Motor Position", "steps", (0x0C,), scale(0x0C, 1.0), 0),
        ParameterDef("stepper_integral", "Idle Stepper Integral Gain", "", (0x0D,), dec_signed8(0x0D), 0),
        ParameterDef("stepper_prop", "Idle Stepper Proportional Gain", "", (0x0E,), dec_signed8(0x0E), 0),
        ParameterDef("trimmer", "Trimmer Position", "steps", (0x0F,), dec_offset128(0x0F), 0),
        ParameterDef("idle_rpm", "Idle Engine Speed", "RPM", (0x16,), scale(0x16, 8.0), 0),
        ParameterDef("idle_offset", "Idle Engine Speed Offset", "RPM", (0x15,), dec_offset128(0x15, 8.0), 0),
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
        TestDef("injectors", "Injectors", (0x81,), 5, False, True, WARN_INJECTORS),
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
        ErrorDef("MAP Sensor", 0x30, 0x39, 0x40, 1, 0x35, 0x3E, 0x45, 7, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Lambda Sensor", 0x30, 0x39, 0x40, 2),
        ErrorDef("Water Temperature Sensor", 0x30, 0x39, 0x40, 3, 0x35, 0x3E, 0x45, 3, "Short to GND", "Short to +Vcc"),
        ErrorDef("Air Temperature Sensor", 0x30, 0x39, 0x40, 4, 0x35, 0x3E, 0x45, 4, "Short to GND", "Short to +Vcc"),
        ErrorDef("Battery Voltage", 0x30, 0x39, 0x40, 5),
        ErrorDef("Idle Regulation", 0x30, 0x39, 0x40, 6, 0x35, 0x3E, 0x45, 1, "No Air", "Too Much Air"),
        ErrorDef("Knocking Sensor", 0x30, 0x39, 0x40, 7),
        ErrorDef("Injectors", 0x31, 0x3A, 0x41, 0, 0x34, 0x3D, 0x44, 0, "Short to GND/Open", "Short to +Vcc"),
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
        ErrorDef("Unknown OUTPUT Error (4a)", 0x32, 0x3B, 0x42, 3),
        ErrorDef("Mixture ratio", 0x32, 0x3B, 0x42, 4, 0x35, 0x3E, 0x45, 6, "Max LEAN", "Max RICH"),
        ErrorDef("Waste Gate", 0x32, 0x3B, 0x42, 5),
        ErrorDef("Consumption Meter", 0x32, 0x3B, 0x42, 6),
        ErrorDef("EGR Control", 0x32, 0x3B, 0x42, 7, 0x35, 0x3E, 0x45, 0, "Short to GND/Open", "Short to +Vcc"),
        ErrorDef("Autocalibration Parameter", 0x33, 0x3C, 0x43, 0, 0x35, 0x3E, 0x45, 2, "Max LEAN", "Max RICH"),
        ErrorDef("ROM", 0x33, 0x3C, 0x43, 1),
        ErrorDef("RAM", 0x33, 0x3C, 0x43, 2),
        ErrorDef("EEPROM", 0x33, 0x3C, 0x43, 3),
        ErrorDef("CPU", 0x33, 0x3C, 0x43, 4),
        ErrorDef("TDC/RPM Sensor", 0x33, 0x3C, 0x43, 5),
        ErrorDef("Automatic Transmission", 0x33, 0x3C, 0x43, 6),
        ErrorDef("EGR Valve", 0x33, 0x3C, 0x43, 7),
    )

    immo_errors = IMMO_ERRORS

    def check_iso(self, iso: str | None) -> bool:
        if not iso or len(iso) < 6:
            return False
        return iso[2:6].upper() == "3180"

    def check_codric(self, codric: str | None) -> bool:
        if not codric or len(codric) < 5:
            return False
        return codric[:5] == "61600"

    def decode_engine_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        return decode_err_18f(self.engine_errors, raw, include_inactive)
