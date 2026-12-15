"""Python diagnostics library and CLI for Magneti/Weber-Marelli IAW ECUs."""

from __future__ import annotations

__version__ = "0.2.0"

from .ecus import ECUS, ECUProfile, get_ecu, list_ecus
from .models import (
    ActiveOutcome,
    ActiveResult,
    AdjustDef,
    CableCheckResult,
    CableCondition,
    ConnectionInfo,
    DiagnosticSummary,
    ErrorDef,
    Fault,
    FaultReport,
    LiveReport,
    ParameterDef,
    ParameterValue,
    PortInfo,
    QueryResult,
    TestDef,
    WritePrecheck,
)
from .protocol import (
    CableNotAnsweringError,
    CommunicationLostError,
    IAWScanError,
    KLineInterface,
    PortError,
    UnknownECUError,
    describe_ports,
    find_ports,
    test_cable,
)
from .recorder import SessionEventTypes, SessionRecorder
from .session import DiagnosticsSession, Simulator, connect

__all__ = [
    "__version__",
    "ActiveOutcome",
    "ActiveResult",
    "AdjustDef",
    "CableCheckResult",
    "CableCondition",
    "CableNotAnsweringError",
    "CommunicationLostError",
    "ConnectionInfo",
    "DiagnosticSummary",
    "DiagnosticsSession",
    "ECUS",
    "ECUProfile",
    "ErrorDef",
    "Fault",
    "FaultReport",
    "IAWScanError",
    "KLineInterface",
    "LiveReport",
    "ParameterDef",
    "ParameterValue",
    "PortError",
    "PortInfo",
    "QueryResult",
    "SessionEventTypes",
    "SessionRecorder",
    "Simulator",
    "TestDef",
    "UnknownECUError",
    "WritePrecheck",
    "connect",
    "describe_ports",
    "find_ports",
    "get_ecu",
    "list_ecus",
    "test_cable",
]
