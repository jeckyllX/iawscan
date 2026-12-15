"""Core data models and enums for iawscan."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable


class CableCondition(str, Enum):
    WORKING = "working"
    NO_ECHO = "no_echo"
    GARBLED = "garbled"
    PORT_FAILED = "port_failed"


class ActiveOutcome(str, Enum):
    DEMO = "demo"
    PASSED = "passed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    INIT_FAILED = "init_failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class CableCheckResult:
    condition: CableCondition
    detail: str | None = None


@dataclass(frozen=True)
class QueryResult:
    ok: bool
    echo: int | None
    response: int | None


@dataclass(frozen=True)
class PortInfo:
    device: str
    by_id: str = ""
    chip: str = ""
    description: str = ""
    hwid: str = ""
    is_usb_adapter: bool = False


@dataclass(frozen=True)
class ConnectionInfo:
    port: str
    ecu_id: str
    ecu_name: str
    ecu_long_name: str
    iso: str | None
    codric: str | None
    has_immo: bool
    iso_from_sync: bool
    simulation: bool = False
    iso_only_at_ignition_on_missed: bool = False

    @property
    def identified(self) -> bool:
        return self.iso is not None or self.codric is not None


@dataclass(frozen=True)
class ParameterDef:
    key: str
    name: str
    unit: str
    requests: tuple[int, ...]
    decoder: Callable[[dict[int, int]], float | None]
    precision: int = 0
    boolean: bool = False


@dataclass(frozen=True)
class ParameterValue:
    key: str
    name: str
    unit: str
    value: float | None
    text: str


@dataclass(frozen=True)
class LiveReport:
    values: tuple[ParameterValue, ...]
    raw: dict[int, int]
    missing: tuple[int, ...]


@dataclass(frozen=True)
class ErrorDef:
    name: str
    r_active: int
    r_verified: int
    r_stored: int
    bit: int
    r_active_ext: int = 0
    r_verified_ext: int = 0
    r_stored_ext: int = 0
    bit_ext: int = 0
    high_ext: str = ""
    low_ext: str = ""


@dataclass(frozen=True)
class Fault:
    name: str
    active: bool
    verified: bool
    stored: bool
    cause: str = ""


@dataclass(frozen=True)
class FaultReport:
    engine: tuple[Fault, ...]
    immo: tuple[Fault, ...]
    raw: dict[int, int]
    missing: tuple[int, ...] = ()
    immo_raw: dict[int, int] | None = None
    immo_missing: tuple[int, ...] = ()


@dataclass(frozen=True)
class TestDef:
    key: str
    name: str
    request_set: tuple[int, ...]
    timeout_s: int
    engine_running: bool = False
    dangerous: bool = False
    warning: str = ""


@dataclass(frozen=True)
class AdjustDef:
    key: str
    name: str
    kind: str  # "toggle", "onebyte", "code"
    pre_set: tuple[int, ...]
    post_set: tuple[int, ...] = ()
    status_byte: int = 0x00
    status_mask: int = 0x00
    dangerous: bool = False
    warning: str = ""


@dataclass(frozen=True)
class ActiveResult:
    outcome: ActiveOutcome
    detail: str
    raw_result: int | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in (ActiveOutcome.PASSED, ActiveOutcome.DEMO)


@dataclass(frozen=True)
class DiagnosticSummary:
    info: ConnectionInfo
    car_model: str
    ecu_type_display: str
    faults: FaultReport
    live: LiveReport
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class WritePrecheck:
    engine_running: bool | None
    battery_v: float | None
    identified: bool = True
    detected_ecu_id: str | None = None
    warnings: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return len(self.blockers) == 0
