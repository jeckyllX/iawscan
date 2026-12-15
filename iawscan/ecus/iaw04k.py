"""Weber-Marelli IAW-04K.P8 MPI ECU profile."""

from __future__ import annotations

import time

from ..models import ErrorDef, Fault, ParameterDef, TestDef
from ..protocol import COMM_BAUD, KLineInterface
from .base import (
    ECUProfile,
    WARN_COIL,
    WARN_FUEL_PUMP,
    WARN_INJECTORS,
    dec_injection,
    dec_offset128,
    dec_periode,
    decode_err_04k,
    raw_bytes,
    scale,
    status_bit,
)

# Exact 256-entry NTC lookup table from IES_3.Core/ECU/iaw04k.cs.
CONV_TAB: tuple[float, ...] = (
    125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0,
    125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0, 125.0,
    125.0, 122.1, 119.2, 116.3, 113.4, 110.5, 107.6, 104.7, 101.8,  98.9,  96.0,  93.1,  90.2,  87.3,  84.4,  81.5,
     78.6,  77.4,  76.2,  75.0,  73.8,  72.5,  71.3,  70.1,  68.9,  67.7,  66.5,  65.3,  64.1,  62.8,  61.6,  60.4,
     59.2,  58.5,  57.7,  57.0,  56.3,  55.5,  54.8,  54.1,  53.4,  52.6,  51.9,  51.2,  50.4,  49.7,  49.0,  48.2,
     47.5,  46.9,  46.3,  45.7,  45.1,  44.5,  43.9,  43.3,  42.7,  42.1,  41.5,  40.9,  40.3,  39.7,  39.1,  38.5,
     37.9,  37.4,  36.9,  36.3,  35.8,  35.3,  34.8,  34.2,  33.7,  33.2,  32.7,  32.1,  31.6,  31.1,  30.6,  30.0,
     29.5,  29.0,  28.6,  28.1,  27.6,  27.2,  26.7,  26.2,  25.8,  25.3,  24.8,  24.3,  23.9,  23.4,  22.9,  22.5,
     22.0,  21.5,  21.0,  20.5,  20.0,  19.5,  19.0,  18.5,  18.0,  17.5,  17.0,  16.5,  16.0,  15.5,  15.0,  14.5,
     14.0,  13.5,  13.0,  12.5,  12.1,  11.6,  11.1,  10.6,  10.1,   9.6,   9.1,   8.6,   8.2,   7.7,   7.2,   6.7,
      6.2,   5.7,   5.2,   4.7,   4.2,   3.7,   3.2,   2.7,   2.2,   1.7,   1.2,   0.7,   0.2,  -0.3,  -0.8,  -1.3,
     -1.8,  -2.4,  -3.1,  -3.7,  -4.3,  -4.9,  -5.6,  -6.2,  -6.8,  -7.4,  -8.1,  -8.7,  -9.3,  -9.9, -10.6, -11.2,
    -11.8, -12.9, -13.9, -15.0, -16.0, -17.1, -18.1, -19.2, -20.3, -21.3, -22.4, -23.4, -24.5, -25.5, -26.6, -27.6,
    -28.7, -30.3, -32.0, -33.6, -35.3, -36.9, -38.6, -40.2, -41.9, -43.5, -45.1, -46.8, -48.4, -50.1, -51.7, -53.4,
    -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0,
    -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0, -55.0,
)

_04K_ISO_PREFIXES = ("BC83", "CE85", "3883", "CB82", "CB85", "D002", "3B83", "CD85")


def _dec_conv_tab(address: int):
    def decode(raw: dict[int, int]) -> float | None:
        if address not in raw:
            return None
        return CONV_TAB[raw[address]]

    return decode


def _dec_throttle_p8(raw: dict[int, int]) -> float | None:
    if 0x09 not in raw:
        return None
    val = raw[0x09]
    if val < 171:
        return val * 0.1848 - 1.41
    return val * 0.7058 - 90.0


def _dec_inj_ava(raw: dict[int, int]) -> float | None:
    if 0x0C not in raw:
        return None
    return 720.0 - raw[0x0C] * 90.0 / 4.0


def _dec_t_vae(raw: dict[int, int]) -> float | None:
    if 0x0D not in raw:
        return None
    # C# uses integer division: Buffer[0x0D] * 100 / 255
    return float((raw[0x0D] * 100) // 255)


def _dec_k_o2_04k(raw: dict[int, int]) -> float | None:
    values = raw_bytes(raw, 0x12, 0x13)
    if values is None:
        return None
    return ((values[0] << 8) | values[1]) / 8000.0


class IAW04K(ECUProfile):
    id = "iaw04k"
    name = "IAW-04K.P8"
    long_name = "Weber-Marelli IAW-04K.P8 MPI"
    supports_immo = False

    cars = {
        "55BC83019429": "Alfa 155 2.0 16V 4x4",
        "55CE850894C4": "Dedra 2.0 16V",
        "55CE85079443": "Dedra 2.0 16V 4x4",
        "553883029426": "Tempra 2.0 8V 4x4",
        "553883019425": "Tempra 2.0 8V M/T",
        "5538830194A8": "Tempra 2.0 8V A/T",
        "55CB8202943B": "Dedra 2.0 8V A/T",
        "55CE8504943B": "Nuova Delta 2.0 T/C",
        "55CE85049440": "Nuova Delta 2.0",
        "55CB850194BA": "Coupe S 2.0 T/C",
        "55CE858394BF": "Coupe S 2.0",
        "55CD852613E0": "Delta Evoluzione 2000 16V 4x4",
        "55CB859B13D3": "Coupe ESSE 2.0 16V T/C",
        "55CB8592134A": "Nuova Delta 2.0 16V T/C 4x2",
        "55CE8501943D": "Nuova Delta 2.0 16V",
        "55D00292914A": "TIPO 2000 16V",
        "55CD850813C2": "Delta Evoluzione 2.0 16V ECO",
    }

    parameters = (
        ParameterDef("rpm", "Engine Speed", "RPM", (0x01, 0x02), dec_periode(30_000_000.0), 0),
        ParameterDef("injection_ms", "Injection Duration", "ms", (0x03, 0x04), dec_injection(250.0), 2),
        ParameterDef("advance", "Ignition Advance", "°", (0x05,), scale(0x05, 0.25), 2),
        ParameterDef("map", "Manifold Absolute Pressure", "hPa", (0x06,), scale(0x06, 3.8340, 121.32), 0),
        ParameterDef("map_turbo", "Manifold Absolute Pressure (TURBO)", "hPa", (0x06,), scale(0x06, 8.5539, 60.83), 0),
        ParameterDef("air_temp", "Air Temperature", "°C", (0x07,), _dec_conv_tab(0x07), 1),
        ParameterDef("water_temp", "Water Temperature", "°C", (0x08,), _dec_conv_tab(0x08), 1),
        ParameterDef("throttle", "Throttle Opening Angle", "°", (0x09,), _dec_throttle_p8, 2),
        ParameterDef("battery", "Battery Voltage", "V", (0x0A,), scale(0x0A, 0.0628), 2),
        ParameterDef("stepper_pos", "Idle Stepper Motor Position", "steps", (0x0B,), dec_offset128(0x0B), 0),
        ParameterDef("trimmer", "Trimmer Position", "steps", (0x19,), dec_offset128(0x19), 0),
        ParameterDef("inj_timing", "Injection Timing Angle", "°", (0x0C,), _dec_inj_ava, 0),
        ParameterDef("vae_duty", "VAE Duty Cycle (Idle Control)", "%", (0x0D,), _dec_t_vae, 0),
        ParameterDef("lambda_corr", "Lambda Probe Correction", "", (0x12, 0x13), _dec_k_o2_04k, 2),
        ParameterDef("closed_loop", "Lambda in Closed Loop", "", (0x14,), status_bit(0x14, 6), boolean=True),
        ParameterDef("autocal_eprom", "Self-Adaptation Activated in EPROM", "", (0x1B,), status_bit(0x1B, 6), boolean=True),
        ParameterDef("autocal_eeprom", "Self-Adaptation Activated in EEPROM", "", (0x1C,), status_bit(0x1C, 6), boolean=True),
        ParameterDef("idle_autocal_eprom", "Idle Self-Adaptation Activated in EPROM", "", (0x1B,), status_bit(0x1B, 5), boolean=True),
        ParameterDef("idle_autocal_eeprom", "Idle Self-Adaptation Activated in EEPROM", "", (0x1C,), status_bit(0x1C, 5), boolean=True),
        ParameterDef("knock_advance", "Ignition Advance Decrased for Knocking", "", (0x15,), status_bit(0x15, 1), boolean=True),
        ParameterDef("signal_panel_ok", "Signal panel OK", "", (0x15,), status_bit(0x15, 2), boolean=True),
        ParameterDef("throttle_minmax", "Throttle at Min/Max", "", (0x15,), status_bit(0x15, 3), boolean=True),
        ParameterDef("abs_active", "ABS active", "", (0x15,), status_bit(0x15, 4), boolean=True),
        ParameterDef("ac_on", "Air Conditioner ON", "", (0x15,), status_bit(0x15, 5), boolean=True),
        ParameterDef("gear_engaged", "Gear Engaged", "", (0x15,), status_bit(0x15, 6), boolean=True),
        ParameterDef("vae_cleaning", "VAE Self Cleaning underway", "", (0x15,), status_bit(0x15, 7), boolean=True),
    )

    active_tests = (
        TestDef("fuel-pump", "Fuel Pump Relay", (0x80,), 30, False, True, WARN_FUEL_PUMP),
        TestDef("injectors", "Injectors", (0x81,), 5, False, True, WARN_INJECTORS),
        TestDef("injector1", "Injector 1", (0x8C,), 5, False, True, WARN_INJECTORS),
        TestDef("injector2", "Injector 2", (0x8D,), 5, False, True, WARN_INJECTORS),
        TestDef("injector3", "Injector 3", (0x8E,), 5, False, True, WARN_INJECTORS),
        TestDef("injector4", "Injector 4", (0x8F,), 5, False, True, WARN_INJECTORS),
        TestDef("coil1", "Coil 1", (0x82,), 5, False, True, WARN_COIL),
        TestDef("coil2", "Coil 2", (0x85,), 5, False, True, WARN_COIL),
        TestDef("vae", "Idle Control Valve (VAE)", (0x83,), 5, False),
        TestDef("overboost", "Over Boost", (0x84,), 5, False),
        TestDef("evap", "EVAP Valve", (0x90,), 5, False),
        TestDef("rev-meter", "REV Meter", (0x89,), 2, False),
        TestDef("consumption-meter", "Consumption Meter", (0x88,), 10, False),
    )

    adjustments = ()

    engine_err_requests = (0x0F, 0x10, 0x11, 0x16, 0x17, 0x18, 0x1D, 0x1E, 0x1F)
    immo_err_requests = ()
    clear_codes_request = 0x86
    clear_codes_timeout_s = 10

    engine_errors = (
        ErrorDef("VAE blocked open or closed", 0x0F, 0x16, 0x1D, 0),
        ErrorDef("Mixture ratio", 0x0F, 0x16, 0x1D, 1, 0x11, 0x18, 0x1F, 0, "Max RICH", "Max LEAN"),
        ErrorDef("Air Temperature Sensor", 0x0F, 0x16, 0x1D, 2, 0x11, 0x18, 0x1F, 1, "Open Circuit", "Short to +Vcc"),
        ErrorDef("Knocking sensor", 0x0F, 0x16, 0x1D, 3),
        ErrorDef("Water Temperature Sensor", 0x0F, 0x16, 0x1D, 4, 0x11, 0x18, 0x1F, 2, "Open Circuit", "Short to +Vcc"),
        ErrorDef("Lambda Sensor", 0x0F, 0x16, 0x1D, 5),
        ErrorDef("MAP Sensor", 0x0F, 0x16, 0x1D, 6, 0x11, 0x18, 0x1F, 7, "Open Circuit", "Short to +Vcc"),
        ErrorDef("Throttle Position Sensor", 0x0F, 0x16, 0x1D, 7, 0x11, 0x18, 0x1F, 3, "Open Circuit", "Short to +Vcc"),
        ErrorDef("Cam sensor", 0x10, 0x17, 0x1E, 0, 0x11, 0x18, 0x1F, 6, "Open Circuit", "Short to +Vcc"),
        ErrorDef("Signal Panel Sequence", 0x10, 0x17, 0x1E, 1),
        ErrorDef("EPROM", 0x10, 0x17, 0x1E, 2),
        ErrorDef("EEPROM", 0x10, 0x17, 0x1E, 3),
        ErrorDef("Neutral/drive signal", 0x10, 0x17, 0x1E, 4),
        ErrorDef("Digimatic signal", 0x10, 0x17, 0x1E, 5),
        ErrorDef("RAM", 0x10, 0x17, 0x1E, 6),
        ErrorDef("SMOT sensor", 0x10, 0x17, 0x1E, 7, 0x11, 0x18, 0x1F, 5, "Open Circuit", "Short to +Vcc"),
    )

    immo_errors = ()

    def init_pasv_diag(self, iface: KLineInterface) -> None:
        iface.baudrate = COMM_BAUD

    def read_iso(self, iface: KLineInterface) -> str | None:
        out = bytearray()
        for index, request in enumerate(range(0x30, 0x36)):
            time.sleep(0.005)
            result = iface.query(request)
            if not result.ok or result.response is None:
                return None
            if index == 0 and result.response != 0x55:
                return None
            out.append(result.response)
        return bytes(out).hex().upper()

    def read_codric(self, iface: KLineInterface) -> str | None:
        chars: list[str] = []
        for request in range(0x36, 0x40):
            time.sleep(0.005)
            result = iface.query(request)
            if not result.ok or result.response is None:
                return None
            chars.append(chr(result.response))
        return "".join(chars)

    def check_iso(self, iso: str | None) -> bool:
        if not iso or len(iso) < 6:
            return False
        return iso[2:6].upper() in _04K_ISO_PREFIXES

    def check_codric(self, codric: str | None) -> bool:
        if not codric or len(codric) < 6:
            return False
        return codric[:6] in ("616000", "616002")

    def decode_engine_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        return decode_err_04k(self.engine_errors, raw, include_inactive)
