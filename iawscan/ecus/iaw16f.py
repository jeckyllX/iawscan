"""Magneti Marelli IAW-6F/16F SPI ECU profile."""

from __future__ import annotations

from ..models import AdjustDef, ErrorDef, Fault, ParameterDef, TestDef
from .base import (
    ECUProfile,
    IMMO_ERRORS,
    WARN_COIL,
    WARN_FUEL_PUMP,
    WARN_INJECTORS,
    WARN_ONEBYTE_CALIBRATION,
    WARN_TOGGLE_AUTOCAL,
    dec_injection,
    dec_offset128,
    dec_periode,
    dec_signed8,
    dec_signed16,
    decode_err_16f,
    scale,
    status_bit,
)


class IAW16F(ECUProfile):
    id = "iaw16f"
    name = "IAW-6F/16F"
    long_name = "Magneti-Marelli IAW-6F/16F SPI"
    supports_immo = True

    cars = {
        "55D085859443": "Cinquecento 899 SPI ECE F2",
        "55D0858694C4": "Cinquecento 1108 SPI ECE F2",
        "55D0850194BF": "Punto 1.1 SPI Em.04 Est Europa",
        "55D085029440": "Punto 55 1.1 SPI 5M/6M ECE F2",
        "55D0850494C2": "Punto 60 1.2 SPI CM ECE F2 T.i.T.",
        "55D085079445": "Punto Selecta 1.2 SPI ECE F2",
        "554C851092C8": "Panda 1000 SPI ECOL",
        "55D085089446": "Panda 1000 SPI ECE F2",
        "55D0850B9449": "Panda 1108 SPI CA ECE F2",
        "55D0850E15CD": "Tipo/Tempra 1.6 SPI USA'83 (TOFAS)",
        "55D08510154F": "Lancia Y 1.2 SPI CA ECE F2",
        "55D0858994C7": "Panda 899 SPI ECE F2",
        "55D0858A94C8": "Panda 1108 4x4/4x4 ECE F2",
        "55D0858C15CB": "Tipo/Tempra 1.6 SPI Em.04 (TOFAS)",
        "55D0858F15CE": "Lancia Y 1.2 SPI CM ECE F2",
        "55D085911651": "Tipo 1372 SPI ECE 04 (TOFAS)",
        "55D085921652": "131 Bn/Sw 1.6 SPI USA'83 (TOFAS)",
        "55D085139754": "Seicento 0.9 CM SPI F2",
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
        ParameterDef("lambda_corr", "Lambda Probe Correction", "", (0x0B,), scale(0x0B, 0.002656, 0.66), 2),
        ParameterDef("stepper_pos", "Idle Stepper Motor Position", "steps", (0x0C,), scale(0x0C, 1.0), 0),
        ParameterDef("stepper_integral", "Idle Stepper Integral Gain", "", (0x0D,), dec_signed8(0x0D), 0),
        ParameterDef("stepper_prop", "Idle Stepper Proportional Gain", "", (0x0E,), dec_signed8(0x0E), 0),
        ParameterDef("trimmer", "Trimmer Position", "steps", (0x0F,), dec_offset128(0x0F), 0),
        ParameterDef("autocal", "Autocalibration Correction", "", (0x22, 0x23), dec_signed16(0x22, 0x23), 0),
        ParameterDef("autocal_ac", "Autocalibration Correction with A/C", "", (0x24, 0x25), dec_signed16(0x24, 0x25), 0),
        ParameterDef("idle_rpm", "Idle Engine Speed", "RPM", (0x26,), scale(0x26, 8.0), 0),
        ParameterDef("idle_offset", "Idle Engine Speed Offset", "RPM", (0x27,), dec_offset128(0x27, 8.0), 0),
        ParameterDef("stepper_delta", "Stepper Correction (Delta)", "", (0x28,), dec_offset128(0x28), 0),
        ParameterDef("stepper_flt", "Stepper Correction from FLT", "", (0x29,), dec_offset128(0x29), 0),
        ParameterDef("ad_offset", "AC Offset Parameter (min. load, EVAP off)", "", (0x32, 0x33), dec_signed16(0x32, 0x33), 0),
        ParameterDef("ad_off_purg", "AC Offset Parameter (min. load, EVAP on)", "", (0x34, 0x35), dec_signed16(0x34, 0x35), 0),
        ParameterDef("ad_off_pl", "AC Offset Parameter (min. load)", "", (0x36, 0x37), dec_signed16(0x36, 0x37), 0),
        ParameterDef("ad_gain", "AC Gain Parameter (med. load)", "", (0x38, 0x39), dec_signed16(0x38, 0x39), 0),
        ParameterDef("engine_running", "Engine Running", "", (0x13,), status_bit(0x13, 1), boolean=True),
        ParameterDef("sensors_ok", "Sensor Signals OK", "", (0x13,), status_bit(0x13, 2), boolean=True),
        ParameterDef("throttle_minmax", "Throttle at Min/Max", "", (0x13,), status_bit(0x13, 3), boolean=True),
        ParameterDef("closed_loop", "Lambda Sensor in Closed Loop", "", (0x13,), status_bit(0x13, 4), boolean=True),
        ParameterDef("ac_on", "Air Conditioner ON", "", (0x13,), status_bit(0x13, 5), boolean=True),
        ParameterDef("mix_autocal_ok", "Mixture AutoCalibration ENABLED", "", (0x13,), status_bit(0x13, 6), boolean=True),
        ParameterDef("stepper_autocal_ok", "Stepper AutoCalibration ENABLED", "", (0x2A,), status_bit(0x2A, 2), boolean=True),
        ParameterDef("power_latch_ok", "Power Latch Line OK", "", (0x2A,), status_bit(0x2A, 6, inverted=True), boolean=True),
    )

    active_tests = (
        TestDef("fuel-pump", "Fuel Pump Relay", (0x80,), 30, False, True, WARN_FUEL_PUMP),
        TestDef("injector", "Injector", (0x81,), 5, False, True, WARN_INJECTORS),
        TestDef("coil1", "Coil 1", (0x82,), 5, False, True, WARN_COIL),
        TestDef("coil2", "Coil 2", (0x83,), 5, False, True, WARN_COIL),
        TestDef("evap", "EVAP Valve", (0x85,), 7, False),
        TestDef("rev-meter", "REV Meter", (0x86,), 2, False),
        TestDef("ac-relay", "AC Relay", (0x87,), 30, False),
        TestDef("generic-relay", "Generic Relay", (0x88,), 30, False),
    )

    adjustments = (
        AdjustDef("toggle-trim-ac", "Toggle fuel trim autocalibration", "toggle", (0x89,), dangerous=True, warning=WARN_TOGGLE_AUTOCAL),
        AdjustDef("toggle-step-ac", "Toggle idle stepper autocalibration", "toggle", (0x91,), dangerous=True, warning=WARN_TOGGLE_AUTOCAL),
        AdjustDef("trim-reset", "Fuel trim autocalibration reset", "toggle", (0x89, 0x89)),
        AdjustDef("step-reset", "Idle stepper autocalibration reset", "toggle", (0x91, 0x91)),
        AdjustDef("trim-set", "Set trimmer position (TRIMRAM)", "onebyte", (0x8F,), (0xFF,), 0x0F, 0xFF, True, WARN_ONEBYTE_CALIBRATION),
        AdjustDef("step-set", "Set stepper correction (ALFAFTR)", "onebyte", (0x92,), (0xFF,), 0x29, 0xFF, True, WARN_ONEBYTE_CALIBRATION),
    )

    engine_err_requests = (0x10, 0x11, 0x12, 0x14, 0x15, 0x16, 0x2B, 0x2C, 0x2D, 0x2E, 0x2F, 0x30)
    immo_err_requests = (0x71, 0x72)
    clear_codes_request = 0x84
    clear_codes_timeout_s = 10

    engine_errors = (
        ErrorDef("Throttle Position Sensor", 0x10, 0, 0x14, 0, 0x2B, 0, 0x2E, 0, "Short to GND", "Short to +Vcc"),
        ErrorDef("MAP Sensor", 0x10, 0, 0x14, 1, 0x2B, 0, 0x2E, 1, "Short to +Vcc", "Short to GND"),
        ErrorDef("Lambda Sensor", 0x10, 0, 0x14, 2, 0x2B, 0, 0x2E, 2),
        ErrorDef("Water Temperature Sensor", 0x10, 0, 0x14, 3, 0x2B, 0, 0x2E, 3, "Short to GND", "Short to +Vcc"),
        ErrorDef("Air Temperature Sensor", 0x10, 0, 0x14, 4, 0x2B, 0, 0x2E, 4, "Short to GND", "Short to +Vcc"),
        ErrorDef("Battery Voltage", 0x10, 0, 0x14, 5, 0x2B, 0, 0x2E, 5, "Above MAX", "Below MIN"),
        ErrorDef("Idle Regulation", 0x10, 0, 0x14, 6, 0x2B, 0, 0x2E, 6),
        ErrorDef("Unknown INPUT ERROR (8)", 0x10, 0, 0x14, 7, 0x2B, 0, 0x2E, 7),
        ErrorDef("Injector", 0x11, 0, 0x15, 0, 0x2C, 0, 0x2F, 0, "Short to GND/+Vcc/Therm", "Open Circuit"),
        ErrorDef("Ignition Coil 1", 0x11, 0, 0x15, 1, 0x2C, 0, 0x2F, 1, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Ignition Coil 2", 0x11, 0, 0x15, 2, 0x2C, 0, 0x2F, 2, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Idle Stepper Motor", 0x11, 0, 0x15, 3, 0x2C, 0, 0x2F, 3, "Short to GND/+Vcc/Therm", "Open Circuit"),
        ErrorDef("EVAP Valve", 0x11, 0, 0x15, 4, 0x2C, 0, 0x2F, 4, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Air Conditioner", 0x11, 0, 0x15, 5, 0x2C, 0, 0x2F, 5, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Fuel Pump", 0x11, 0, 0x15, 6, 0x2C, 0, 0x2F, 6, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Generic System Relay", 0x11, 0, 0x15, 7, 0x2C, 0, 0x2F, 7, "Short to +Vcc", "Short to GND/Open"),
        ErrorDef("Autocalibration Parameter", 0x12, 0, 0x16, 0, 0x2D, 0, 0x30, 0, "Max RICH", "Max LEAN"),
        ErrorDef("RAM", 0x12, 0, 0x16, 1, 0x2D, 0, 0x30, 1),
        ErrorDef("ROM", 0x12, 0, 0x16, 2, 0x2D, 0, 0x30, 2),
        ErrorDef("EEPROM", 0x12, 0, 0x16, 3, 0x2D, 0, 0x30, 3),
        ErrorDef("CPU", 0x12, 0, 0x16, 4, 0x2D, 0, 0x30, 4),
        ErrorDef("TDC/RPM Sensor", 0x12, 0, 0x16, 5, 0x2D, 0, 0x30, 5),
        ErrorDef("Unknown FUNC ERROR (7)", 0x12, 0, 0x16, 6, 0x2D, 0, 0x30, 6),
        ErrorDef("Unknown FUNC ERROR (8)", 0x12, 0, 0x16, 7, 0x2D, 0, 0x30, 7),
    )

    immo_errors = IMMO_ERRORS

    def check_iso(self, iso: str | None) -> bool:
        if not iso or len(iso) < 6:
            return False
        return iso[2:6].upper() == "D085"

    def check_codric(self, codric: str | None) -> bool:
        if not codric or len(codric) < 5:
            return False
        return codric[:5] == "61602"

    def decode_engine_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        return decode_err_16f(self.engine_errors, raw, include_inactive)
