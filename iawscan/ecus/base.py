"""Shared decoding helpers and base class for Magneti/Weber-Marelli IAW ECUs."""

from __future__ import annotations

from typing import Callable

from ..models import (
    AdjustDef,
    ErrorDef,
    Fault,
    ParameterDef,
    ParameterValue,
    TestDef,
)
from ..protocol import (
    KLineInterface,
    init_pasv_diag_default,
    read_codric_default,
    read_iso_default,
)

WARN_FUEL_PUMP = "Energizes fuel pump up to 30 s and pressurizes fuel lines; verify no fuel leaks."
WARN_INJECTORS = "Pulses fuel injectors with engine stopped; repeated runs can flood cylinders (hydrolock / catalyst damage)."
WARN_COIL = "Fires high-voltage ignition sparks; shock hazard and fire hazard if fuel vapors are present."
WARN_TOGGLE_AUTOCAL = (
    "Toggles self-adaptation ON or OFF; running once can leave autocalibration disabled. "
    "Use trim-reset or step-reset to reset learned values safely."
)
WARN_ONEBYTE_CALIBRATION = "Writes a raw calibration byte directly to the ECU; record the current value first."


def bit(raw: dict[int, int], address: int, bit_index: int) -> bool:
    if address == 0:
        return False
    value = raw.get(address)
    return bool(value is not None and (value & (1 << bit_index)))


def signed8(value: int) -> int:
    return value - 256 if value >= 128 else value


def signed16(hi: int, lo: int) -> int:
    return int.from_bytes(bytes((hi, lo)), "big", signed=True)


def raw_bytes(raw: dict[int, int], *addresses: int) -> tuple[int, ...] | None:
    values = []
    for address in addresses:
        if address not in raw:
            return None
        values.append(raw[address])
    return tuple(values)


def status_bit(address: int, bit_index: int, inverted: bool = False) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        if address not in raw:
            return None
        is_set = bool(raw[address] & (1 << bit_index))
        if inverted:
            return 0.0 if is_set else 1.0
        return 1.0 if is_set else 0.0

    return decode


def scale(address: int, factor: float, offset: float = 0.0) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        if address not in raw:
            return None
        return raw[address] * factor + offset

    return decode


def dec_signed8(address: int, factor: float = 1.0, offset: float = 0.0) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        if address not in raw:
            return None
        return signed8(raw[address]) * factor + offset

    return decode


def dec_signed16(address_hi: int, address_lo: int) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        values = raw_bytes(raw, address_hi, address_lo)
        if values is None:
            return None
        return float(signed16(values[0], values[1]))

    return decode


def dec_periode(dividend: float = 15_000_000.0) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        values = raw_bytes(raw, 0x01, 0x02)
        if values is None:
            return None
        b1, b2 = values
        if (b1 | b2) == 0 or (b1 & b2) == 255:
            return 0.0
        return dividend / ((b1 << 8) | b2)

    return decode


def dec_injection(divisor: float = 500.0) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        values = raw_bytes(raw, 0x03, 0x04)
        if values is None:
            return None
        return ((values[0] << 8) | values[1]) / divisor

    return decode


def dec_offset128(address: int, factor: float = 1.0) -> Callable[[dict[int, int]], float | None]:
    def decode(raw: dict[int, int]) -> float | None:
        if address not in raw:
            return None
        return (raw[address] - 128) * factor

    return decode


def format_iso(iso: str | None) -> str:
    if not iso:
        return "-"
    raw = iso.replace("-", "").upper()
    if len(raw) == 12 and all(c in "0123456789ABCDEF?" for c in raw):
        return "-".join(raw[i:i + 2] for i in range(0, 12, 2))
    return iso


def format_codric(codric: str | None) -> str:
    if not codric:
        return "-"
    if len(codric) == 10:
        return f"{codric[:5]}.{codric[5:8]}.{codric[8:]}"
    return codric


def format_parameter_value(parameter: ParameterDef, value: float | None) -> str:
    if value is None:
        return "N/A"
    if parameter.boolean:
        return "Yes" if value else "No"
    return f"{value:.{parameter.precision}f}"


IMMO_ERRORS: tuple[ErrorDef, ...] = (
    ErrorDef("ECU not synchronized with CODE", 0x71, 0, 0x72, 0),
    ErrorDef("ECU Disallowed to Start Engine", 0x71, 0, 0x72, 1),
    ErrorDef("ECU has received the 'Universal Code'", 0x71, 0, 0x72, 2),
    ErrorDef("Unknown CODE ERROR (4)", 0x71, 0, 0x72, 3),
    ErrorDef("Backdoor Activated", 0x71, 0, 0x72, 4),
    ErrorDef("Key Code Error", 0x71, 0, 0x72, 5),
    ErrorDef("Incorrect or Unrecognized Code", 0x71, 0, 0x72, 6),
    ErrorDef("No Code Received or Link Down", 0x71, 0, 0x72, 7),
)


def decode_err_18f(defs: tuple[ErrorDef, ...], raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
    """Decode faults for IAW-18FD and IAW-8F/18F (supports Active, Verified, Stored)."""
    out: list[Fault] = []
    for d in defs:
        active = bit(raw, d.r_active, d.bit)
        verified = bit(raw, d.r_verified, d.bit)
        stored = bit(raw, d.r_stored, d.bit)
        cause = ""
        if d.r_active_ext != 0:
            if active:
                ext = bit(raw, d.r_active_ext, d.bit_ext)
            elif verified:
                ext = bit(raw, d.r_verified_ext, d.bit_ext)
            else:
                ext = bit(raw, d.r_stored_ext, d.bit_ext)
            cause = d.high_ext if ext else d.low_ext
        if include_inactive or active or verified or stored:
            out.append(Fault(d.name, active, verified, stored, cause))
    return tuple(out)


def decode_err_16f(defs: tuple[ErrorDef, ...], raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
    """Decode faults for IAW-6F/16F (Active, Stored; cause checks Stored first)."""
    out: list[Fault] = []
    for d in defs:
        active = bit(raw, d.r_active, d.bit)
        stored = bit(raw, d.r_stored, d.bit)
        cause = ""
        if d.r_active_ext != 0:
            ext = bit(raw, d.r_stored_ext, d.bit_ext) if stored else bit(raw, d.r_active_ext, d.bit_ext)
            cause = d.high_ext if ext else d.low_ext
        if include_inactive or active or stored:
            out.append(Fault(d.name, active, False, stored, cause))
    return tuple(out)


def decode_err_8f68(defs: tuple[ErrorDef, ...], raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
    """Decode faults for IAW-8F.68 (Active, Stored; no extended cause bytes)."""
    out: list[Fault] = []
    for d in defs:
        active = bit(raw, d.r_active, d.bit)
        stored = bit(raw, d.r_stored, d.bit)
        if include_inactive or active or stored:
            out.append(Fault(d.name, active, False, stored, ""))
    return tuple(out)


def decode_err_04k(defs: tuple[ErrorDef, ...], raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
    """Decode faults for IAW-04K.P8 (Active, Stored; cause checks Active, r_verified, Stored)."""
    out: list[Fault] = []
    for d in defs:
        active = bit(raw, d.r_active, d.bit)
        stored = bit(raw, d.r_stored, d.bit)
        cause = ""
        if d.r_active_ext != 0:
            if active:
                ext = bit(raw, d.r_active_ext, d.bit_ext)
            elif bit(raw, d.r_verified, d.bit):
                ext = bit(raw, d.r_verified_ext, d.bit_ext)
            else:
                ext = bit(raw, d.r_stored_ext, d.bit_ext)
            cause = d.high_ext if ext else d.low_ext
        if include_inactive or active or stored:
            out.append(Fault(d.name, active, False, stored, cause))
    return tuple(out)


def decode_err_code(defs: tuple[ErrorDef, ...], raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
    """Decode FIAT CODE immobilizer fault flags."""
    out: list[Fault] = []
    for d in defs:
        active = bit(raw, d.r_active, d.bit)
        stored = bit(raw, d.r_stored, d.bit)
        if include_inactive or active or stored:
            out.append(Fault(d.name, active, False, stored, "FIAT CODE"))
    return tuple(out)


def _normalize_slug(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


class ECUProfile:
    """Base definition for an IAW / FIAT CODE control unit."""

    id: str = ""
    name: str = ""
    long_name: str = ""
    supports_immo: bool = True
    cars: dict[str, str] = {}
    parameters: tuple[ParameterDef, ...] = ()
    engine_err_requests: tuple[int, ...] = ()
    immo_err_requests: tuple[int, ...] = ()
    engine_errors: tuple[ErrorDef, ...] = ()
    immo_errors: tuple[ErrorDef, ...] = ()
    active_tests: tuple[TestDef, ...] = ()
    adjustments: tuple[AdjustDef, ...] = ()
    clear_codes_request: int = 0x84
    clear_codes_timeout_s: int = 10

    def init_pasv_diag(self, iface: KLineInterface) -> None:
        init_pasv_diag_default(iface)

    def read_iso(self, iface: KLineInterface) -> str | None:
        return read_iso_default(iface)

    def read_codric(self, iface: KLineInterface) -> str | None:
        return read_codric_default(iface)

    def check_iso(self, iso: str | None) -> bool:
        return False

    def check_codric(self, codric: str | None) -> bool:
        return False

    def car_model(self, iso: str | None) -> str:
        if not iso:
            return "Unknown"
        key = iso.replace("-", "").upper()
        return self.cars.get(key, "Unknown")

    def decode_parameters(self, raw: dict[int, int], keys: tuple[str, ...] | None = None) -> tuple[ParameterValue, ...]:
        selected = self.parameters
        if keys is not None:
            wanted = set(keys)
            selected = tuple(p for p in self.parameters if p.key in wanted)
        out: list[ParameterValue] = []
        for param in selected:
            value = param.decoder(raw)
            out.append(
                ParameterValue(
                    key=param.key,
                    name=param.name,
                    unit=param.unit,
                    value=value,
                    text=format_parameter_value(param, value),
                )
            )
        return tuple(out)

    def decode_engine_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        return ()

    def decode_immo_errors(self, raw: dict[int, int], include_inactive: bool = False) -> tuple[Fault, ...]:
        if not self.immo_errors:
            return ()
        return decode_err_code(self.immo_errors, raw, include_inactive)

    def get_parameter(self, key: str) -> ParameterDef | None:
        needle = _normalize_slug(key)
        for p in self.parameters:
            if p.key == key or _normalize_slug(p.key) == needle or _normalize_slug(p.name) == needle:
                return p
        return None

    def get_test(self, key: str) -> TestDef | None:
        needle = _normalize_slug(key)
        for t in self.active_tests:
            if t.key == key or _normalize_slug(t.key) == needle or _normalize_slug(t.name) == needle:
                return t
        return None

    def get_adjustment(self, key: str) -> AdjustDef | None:
        needle = _normalize_slug(key)
        for a in self.adjustments:
            if a.key == key or _normalize_slug(a.key) == needle or _normalize_slug(a.name) == needle:
                return a
        return None
