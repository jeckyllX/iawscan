"""Read-only Allied Signal Airbag (1F) protocol over 1200-baud K-line.

Observed framing on 1200 baud 8N1 (single-wire K-line with local echo):
- 5-baud slow init: wire byte 0x80 (logical 0x00 with 7O1 odd parity).
- ECU replies with a 6-byte ISO keyword (for example 55 A7 86 01 15 98).
- No keyword ACK (~K2) is sent.
- After ~17 ms, requests use complemented byte pairs: [cmd, ~cmd, arg, ~arg].
  - Read ID:   00 FF 0A F5 -> 12 bytes (BCD date, serial, Fiat drawing number).
  - Read byte: 03 FC <addr> <~addr> -> <addr> <~addr> <value> <~value>.

Only read-only commands (0x00 and 0x03) are allowed.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

from .fiat9141 import (
    Fiat9141Error,
    SlowInitTimeoutError,
    slow_init_5baud,
)
from .protocol import deassert_modem_lines

ALLIED1F_PROTOCOL_NAME = "allied1f"
ALLIED1F_DEFAULT_BAUD = 1200
ALLIED1F_DEFAULT_ADDR = 0x80
ALLIED1F_ID_LENGTH = 12
ALLIED1F_KEYWORD_DELAY_S = 0.017

CMD_READ_ID = 0x00
CMD_READ_BYTE = 0x03
READ_ONLY_CMDS = frozenset((CMD_READ_ID, CMD_READ_BYTE))

WireCallback = Callable[[str, bytes, str], None]


def encode_complement_pair(cmd: int, arg: int) -> bytes:
    """Encode two bytes as complemented pairs [cmd, ~cmd, arg, ~arg]."""
    if not (0 <= cmd <= 0xFF and 0 <= arg <= 0xFF):
        raise ValueError(f"Command/arg out of byte range: cmd={cmd!r}, arg={arg!r}")
    if cmd not in READ_ONLY_CMDS:
        raise ValueError(
            f"Refusing non-read-only Allied 1F command 0x{cmd:02X}. "
            f"Allowed: {sorted(f'0x{c:02X}' for c in READ_ONLY_CMDS)}"
        )
    return bytes((cmd, cmd ^ 0xFF, arg, arg ^ 0xFF))


def _bcd_byte(value: int) -> str:
    return f"{(value >> 4) & 0x0F}{value & 0x0F}"


@dataclass(frozen=True)
class Allied1FID:
    """Decoded 12-byte identification reply from 00 FF 0A F5."""

    raw: bytes
    date: str
    serial: str
    fiat_part_number: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_hex": self.raw.hex(" ").upper(),
            "date": self.date,
            "serial": self.serial,
            "fiat_part_number": self.fiat_part_number,
        }


def decode_allied1f_id(raw: bytes) -> Allied1FID:
    """Decode the 12-byte Allied Signal (1F) identification block."""
    if len(raw) != ALLIED1F_ID_LENGTH:
        raise Fiat9141Error(
            f"Expected {ALLIED1F_ID_LENGTH}-byte Allied 1F ID block, got {len(raw)} bytes."
        )
    day = _bcd_byte(raw[0])
    month = _bcd_byte(raw[1])
    yy = int(_bcd_byte(raw[2]))
    year = 1900 + yy if yy >= 80 else 2000 + yy
    serial = raw[3:7].hex().upper()
    part_digits = "".join(_bcd_byte(b) for b in raw[7:12]).lstrip("0") or "0"
    return Allied1FID(
        raw=bytes(raw),
        date=f"{day}/{month}/{year}",
        serial=serial,
        fiat_part_number=part_digits,
    )


class Allied1FClient:
    """Strictly read-only client for Allied Signal Airbag (1F) at 1200 baud."""

    def __init__(
        self,
        port: str | None = None,
        *,
        baud: int = ALLIED1F_DEFAULT_BAUD,
        ser: Any | None = None,
        echo_kline: bool = True,
        skip_break: bool = False,
        keyword_delay_s: float = ALLIED1F_KEYWORD_DELAY_S,
        on_wire: WireCallback | None = None,
    ) -> None:
        self.port = port
        self.baud = baud
        self._ser = ser
        self._owns_ser = ser is None
        self.echo_kline = echo_kline
        self.skip_break = skip_break
        self.keyword_delay_s = keyword_delay_s
        self._on_wire = on_wire
        self.keyword: tuple[int, ...] = ()
        self.ecu_id: Allied1FID | None = None

    def _trace(self, direction: str, data: bytes, note: str = "") -> None:
        if self._on_wire is not None:
            self._on_wire(direction, data, note)

    def _open_port(self) -> None:
        if self._ser is not None:
            return
        if not self.port:
            raise ValueError("Serial port must be specified when no serial object is injected.")
        import serial  # type: ignore

        ser = serial.Serial(
            port=self.port,
            baudrate=self.baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
        )
        deassert_modem_lines(ser)
        self._ser = ser

    def close(self) -> None:
        if self._owns_ser and self._ser is not None:
            try:
                self._ser.close()
            except OSError:
                pass
            self._ser = None

    def __enter__(self) -> "Allied1FClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _read_exact(self, count: int, timeout_s: float) -> bytes:
        assert self._ser is not None
        out = bytearray()
        deadline = time.monotonic() + timeout_s
        while len(out) < count and time.monotonic() < deadline:
            chunk = self._ser.read(count - len(out))
            if chunk:
                out.extend(chunk)
        return bytes(out)

    def _send_frame(self, frame: bytes, note: str = "") -> None:
        assert self._ser is not None
        for b in frame:
            self._ser.write(bytes((b,)))
            self._ser.flush()
            if self.echo_kline:
                self._read_exact(1, 0.2)
        self._trace("tx", frame, note)

    def connect(
        self,
        wire_byte: int = ALLIED1F_DEFAULT_ADDR,
        *,
        keyword_timeout_s: float = 2.5,
        id_timeout_s: float = 0.6,
    ) -> tuple[int, ...]:
        """Run 5-baud slow init at 1200 baud and read the 12-byte ID (no ~K2 ACK)."""
        self._open_port()
        assert self._ser is not None

        self._trace("meta", bytes((wire_byte,)), f"slow_init protocol={ALLIED1F_PROTOCOL_NAME} baud={self.baud}")
        if not self.skip_break:
            slow_init_5baud(self._ser, wire_byte)

        # Sync on 0x55 then read remaining 5 keyword bytes.
        buf = bytearray()
        deadline = time.monotonic() + keyword_timeout_s
        while len(buf) < 6 and time.monotonic() < deadline:
            b = self._ser.read(1)
            if b:
                if not buf and b[0] != 0x55:
                    continue
                buf.append(b[0])

        if len(buf) != 6:
            raise SlowInitTimeoutError(
                f"Allied 1F slow-init timed out after {len(buf)} keyword byte(s)."
            )
        if (sum(buf[:5]) & 0xFF) != buf[5]:
            raise Fiat9141Error(
                f"Allied 1F ISO keyword checksum mismatch: {bytes(buf).hex(' ').upper()}"
            )

        self.keyword = tuple(buf)
        self._trace("rx", bytes(buf), "iso_keyword")

        if self.keyword_delay_s > 0:
            time.sleep(self.keyword_delay_s)

        self.ecu_id = self.read_id(timeout_s=id_timeout_s)
        return self.keyword

    def read_id(self, *, timeout_s: float = 0.6) -> Allied1FID:
        """Send 00 FF 0A F5 and decode the 12-byte ECU identification block."""
        frame = encode_complement_pair(CMD_READ_ID, 0x0A)
        self._send_frame(frame, "allied1f_read_id")
        raw = self._read_exact(ALLIED1F_ID_LENGTH, timeout_s)
        self._trace("rx", raw, "allied1f_id")
        return decode_allied1f_id(raw)

    def read_byte(self, addr: int, *, timeout_s: float = 0.35) -> int:
        """Send 03 FC <addr> <~addr> and return the validated byte value."""
        if not 0 <= addr <= 0xFF:
            raise ValueError(f"Address out of range (0x00..0xFF): 0x{addr:02X}")
        frame = encode_complement_pair(CMD_READ_BYTE, addr)
        self._send_frame(frame, f"allied1f_read_byte addr=0x{addr:02X}")
        rx = self._read_exact(4, timeout_s)
        self._trace("rx", rx, f"allied1f_byte addr=0x{addr:02X}")
        if (
            len(rx) != 4
            or rx[0] != addr
            or rx[1] != (addr ^ 0xFF)
            or rx[3] != (rx[2] ^ 0xFF)
        ):
            raise Fiat9141Error(
                f"Invalid Allied 1F read_byte reply for 0x{addr:02X}: {rx.hex(' ').upper()}"
            )
        return rx[2]
