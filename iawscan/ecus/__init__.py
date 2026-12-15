"""Registry of supported Magneti/Weber-Marelli IAW ECU profiles."""

from __future__ import annotations

from .base import ECUProfile
from .code import FiatCode
from .iaw04k import IAW04K
from .iaw16f import IAW16F
from .iaw18f import IAW18F
from .iaw18fd import IAW18FD
from .iaw8f_68 import IAW8F68

ALL_ECU_PROFILES: tuple[ECUProfile, ...] = (
    IAW16F(),
    IAW18F(),
    IAW18FD(),
    IAW8F68(),
    IAW04K(),
    FiatCode(),
)

ECUS: dict[str, ECUProfile] = {profile.id: profile for profile in ALL_ECU_PROFILES}

# Detection priority mirrors IES2 / iaw-scan-3 auto-detect order.
_AUTO_DETECT_ORDER: tuple[ECUProfile, ...] = (
    ECUS["iaw18fd"],
    ECUS["iaw18f"],
    ECUS["iaw8f_68"],
    ECUS["iaw16f"],
    ECUS["iaw04k"],
)

_ALIASES: dict[str, str] = {
    "iaw18fd": "iaw18fd",
    "18fd": "iaw18fd",
    "iaw1g7": "iaw18fd",
    "1g7": "iaw18fd",
    "iaw18fd1g7": "iaw18fd",
    "iaw18f": "iaw18f",
    "18f": "iaw18f",
    "iaw8f": "iaw18f",
    "8f": "iaw18f",
    "iaw8f18f": "iaw18f",
    "iaw16f": "iaw16f",
    "16f": "iaw16f",
    "iaw6f": "iaw16f",
    "6f": "iaw16f",
    "iaw6f16f": "iaw16f",
    "iaw8f68": "iaw8f_68",
    "8f68": "iaw8f_68",
    "iaw04k": "iaw04k",
    "04k": "iaw04k",
    "iaw04kp8": "iaw04k",
    "p8": "iaw04k",
    "code": "code",
    "fiatcode": "code",
}


def get_ecu(name: str) -> ECUProfile:
    """Look up an ECU profile by id or common alias (e.g. '18fd', 'iaw-16f')."""
    normalized = "".join(ch for ch in name.lower() if ch.isalnum())
    ecu_id = _ALIASES.get(normalized)
    if ecu_id is None:
        supported = ", ".join(ECUS)
        raise ValueError(f"Unknown ECU {name!r}. Supported: auto, {supported}")
    return ECUS[ecu_id]


def list_ecus() -> tuple[ECUProfile, ...]:
    return ALL_ECU_PROFILES


def detect_ecu_from_iso(iso: str | None) -> ECUProfile | None:
    if not iso:
        return None
    for profile in _AUTO_DETECT_ORDER:
        if profile.check_iso(iso):
            return profile
    return None


def detect_ecu_from_codric(codric: str | None) -> ECUProfile | None:
    if not codric:
        return None
    for profile in _AUTO_DETECT_ORDER:
        if profile.check_codric(codric):
            return profile
    return None


__all__ = [
    "ALL_ECU_PROFILES",
    "ECUS",
    "ECUProfile",
    "FiatCode",
    "IAW04K",
    "IAW16F",
    "IAW18F",
    "IAW18FD",
    "IAW8F68",
    "detect_ecu_from_codric",
    "detect_ecu_from_iso",
    "get_ecu",
    "list_ecus",
]
