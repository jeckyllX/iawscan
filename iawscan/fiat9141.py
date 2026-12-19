"""Read-only FIAT-9141 and KWP-71 block-exchange transport over a K-line USB cable.

Protocol framing, timing, checksum rules, and post-init ID exchange match the
reference implementation in libiceblock (Fiat9141 / KWP71 / VariableLengthBlockProtocol /
BlockExchangeProtocol), using pyserial for 5-baud slow init via break_condition.

Phase 1 safety boundary: this transport only permits passive/read-only tester
block titles (RequestID, ReadTroubleCodes, Empty ACK, Disconnect). Write, erase,
and actuator block titles are rejected at build and send time.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

import serial

from .protocol import IAWScanError, PortError, deassert_modem_lines

BLOCK_REQUEST_ID = 0x00
BLOCK_DISCONNECT = 0x06
BLOCK_READ_DTCS = 0x07
BLOCK_EMPTY_ACK = 0x09
BLOCK_NACK = 0x0A
BLOCK_NOT_SUPPORTED = 0x0B

READ_ONLY_TESTER_TITLES: frozenset[int] = frozenset(
    {
        BLOCK_REQUEST_ID,
        BLOCK_DISCONNECT,
        BLOCK_READ_DTCS,
        BLOCK_EMPTY_ACK,
    }
)

SYNC_BYTE = 0x55
DEFAULT_BIT_TIME_S = 0.200
DEFAULT_IDLE_SETTLE_S = 0.050


class Fiat9141Error(IAWScanError):
    """Base error for FIAT-9141 / KWP-71 block-exchange operations."""


class SlowInitTimeoutError(Fiat9141Error):
    """ECU did not respond with the ISO sync/keyword sequence after 5-baud init."""


class BlockChecksumError(Fiat9141Error):
    """Received block failed trailer/checksum validation."""


class BlockNackError(Fiat9141Error):
    """ECU rejected a command block with NACK (0x0A) or NotSupported (0x0B)."""

    def __init__(self, title: int, message: str = "") -> None:
        self.title = title
        label = "NotSupported" if title == BLOCK_NOT_SUPPORTED else "NACK"
        super().__init__(message or f"ECU replied with {label} (0x{title:02X}).")


@dataclass(frozen=True)
class BlockProtocolConfig:
    """Wire parameters for a variable-length ISO-9141 block-exchange protocol."""

    name: str
    default_baud: int
    init_databits: int
    init_parity: str
    iso_keyword_len: int
    iso_echo_index: int
    iso_echo_inverted: bool
    use_seq_num: bool
    echo_block_bytes: bool
    trailer: str
    max_payload: int
    reconnect_wait_s: float


FIAT9141_CONFIG = BlockProtocolConfig(
    name="fiat9141",
    default_baud=4800,
    init_databits=7,
    init_parity="O",
    iso_keyword_len=6,
    iso_echo_index=2,
    iso_echo_inverted=True,
    use_seq_num=False,
    echo_block_bytes=False,
    trailer="checksum8",
    max_payload=29,
    reconnect_wait_s=2.05,
)

KWP71_CONFIG = BlockProtocolConfig(
    name="kwp71",
    default_baud=4800,
    init_databits=8,
    init_parity="N",
    iso_keyword_len=3,
    iso_echo_index=2,
    iso_echo_inverted=True,
    use_seq_num=True,
    echo_block_bytes=True,
    trailer="fixed03",
    max_payload=252,
    reconnect_wait_s=0.26,
)

PROTOCOLS_BY_NAME: dict[str, BlockProtocolConfig] = {
    FIAT9141_CONFIG.name: FIAT9141_CONFIG,
    KWP71_CONFIG.name: KWP71_CONFIG,
}


@dataclass(frozen=True)
class ReceivedBlock:
    """Decoded variable-length block received from the ECU."""

    title: int
    payload: bytes
    seq: int | None
    raw: bytes


WireCallback = Callable[[str, bytes, str], None]


def encode_7o1(addr_7bit: int) -> int:
    """Encode a 7-bit ISO-9141 address with true odd parity in bit 7.

    Example: logical address 0x00 has zero 1-bits, so odd parity sets bit 7
    yielding wire byte 0x80.
    """
    if not 0 <= addr_7bit <= 0x7F:
        raise ValueError(f"7-bit ISO address out of range (0x00..0x7F): 0x{addr_7bit:02X}")
    ones = bin(addr_7bit).count("1")
    parity_bit = 0x80 if (ones % 2 == 0) else 0x00
    return addr_7bit | parity_bit


def checksum8(data: bytes) -> int:
    """Compute the 8-bit additive checksum used by FIAT-9141 blocks."""
    return sum(data) & 0xFF


def _validate_read_only_title(title: int) -> None:
    if title not in READ_ONLY_TESTER_TITLES:
        raise ValueError(
            f"Refusing non-read-only block title 0x{title:02X}. "
            "Only passive/read-only titles (0x00, 0x06, 0x07, 0x09) are permitted."
        )


def build_block(
    config: BlockProtocolConfig,
    title: int,
    payload: bytes = b"",
    seq: int = 0,
) -> bytes:
    """Serialize a tester command block for FIAT-9141 or KWP-71."""
    _validate_read_only_title(title)
    if len(payload) > config.max_payload:
        raise ValueError(
            f"Payload length {len(payload)} exceeds max {config.max_payload} for {config.name}."
        )

    seq_bytes = bytes((seq & 0xFF,)) if config.use_seq_num else b""
    trailer_len = 1
    length_byte = len(seq_bytes) + 1 + len(payload) + trailer_len
    if length_byte > 0xFF:
        raise ValueError(f"Encoded block length {length_byte} exceeds 255.")

    body = bytes((length_byte,)) + seq_bytes + bytes((title & 0xFF,)) + payload
    if config.trailer == "checksum8":
        trailer = bytes((checksum8(body),))
    elif config.trailer == "fixed03":
        trailer = b"\x03"
    else:
        raise ValueError(f"Unsupported block trailer type: {config.trailer!r}")
    return body + trailer


def parse_block(config: BlockProtocolConfig, raw: bytes) -> ReceivedBlock:
    """Validate and decode a complete variable-length block received from an ECU."""
    min_len = 4 if config.use_seq_num else 3
    if len(raw) < min_len:
        raise BlockChecksumError(f"Block too short ({len(raw)} bytes, minimum {min_len}).")

    declared_len = raw[0]
    expected_total = declared_len + 1
    if len(raw) != expected_total:
        raise BlockChecksumError(
            f"Block length mismatch: header declares {declared_len} following bytes "
            f"(total {expected_total}), got {len(raw)}."
        )

    trailer = raw[-1]
    if config.trailer == "checksum8":
        expected_cs = checksum8(raw[:-1])
        if trailer != expected_cs:
            raise BlockChecksumError(
                f"FIAT-9141 checksum mismatch: expected 0x{expected_cs:02X}, got 0x{trailer:02X}."
            )
    elif config.trailer == "fixed03":
        if trailer != 0x03:
            raise BlockChecksumError(
                f"KWP-71 trailer mismatch: expected 0x03, got 0x{trailer:02X}."
            )
    else:
        raise ValueError(f"Unsupported block trailer type: {config.trailer!r}")

    if config.use_seq_num:
        seq: int | None = raw[1]
        title = raw[2]
        payload = raw[3:-1]
    else:
        seq = None
        title = raw[1]
        payload = raw[2:-1]

    return ReceivedBlock(title=title, payload=payload, seq=seq, raw=bytes(raw))


def _sleep_until(deadline: float) -> None:
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.010))


def slow_init_5baud(
    ser: Any,
    wire_byte: int,
    bit_time_s: float = DEFAULT_BIT_TIME_S,
    idle_settle_s: float = DEFAULT_IDLE_SETTLE_S,
) -> None:
    """Bit-bang an 8-bit frame (start + 8 LSB-first bits + stop) at 5 baud using break_condition.

    On a K-line KKL adapter, break_condition=True drives TXD/K-line LOW (logic 0)
    and break_condition=False leaves TXD/K-line HIGH (logic 1 / idle).
    """
    if not 0 <= wire_byte <= 0xFF:
        raise ValueError(f"Slow-init wire byte out of range (0x00..0xFF): 0x{wire_byte:02X}")

    # 1 start bit (0), 8 LSB-first data bits, 1 stop bit (1).
    bits = [0] + [(wire_byte >> i) & 1 for i in range(8)] + [1]

    try:
        ser.break_condition = False
        if idle_settle_s > 0:
            _sleep_until(time.monotonic() + idle_settle_s)

        t0 = time.monotonic()
        for idx, bit in enumerate(bits):
            ser.break_condition = (bit == 0)
            _sleep_until(t0 + (idx + 1) * bit_time_s)
    finally:
        ser.break_condition = False

    reset_input = getattr(ser, "reset_input_buffer", None)
    if callable(reset_input):
        reset_input()


class BlockExchangeClient:
    """Read-only FIAT-9141 / KWP-71 block-exchange session client."""

    def __init__(
        self,
        port: str | None = None,
        config: BlockProtocolConfig = FIAT9141_CONFIG,
        baud: int | None = None,
        *,
        ser: Any | None = None,
        echo_kline: bool = True,
        bit_time_s: float = DEFAULT_BIT_TIME_S,
        idle_settle_s: float = DEFAULT_IDLE_SETTLE_S,
        skip_break: bool = False,
        inter_byte_delay_s: float = 0.002,
        on_wire: WireCallback | None = None,
    ) -> None:
        if port is None and ser is None:
            raise PortError("Either a serial port path or an open serial object must be provided.")
        self.port = port
        self.config = config
        self.baud = int(baud if baud is not None else config.default_baud)
        self._ser = ser
        self._owns_serial = ser is None
        self.echo_kline = echo_kline
        self.bit_time_s = bit_time_s
        self.idle_settle_s = idle_settle_s
        self.skip_break = skip_break
        self.inter_byte_delay_s = inter_byte_delay_s
        self._on_wire = on_wire

        self._last_seq: int = 0
        self.keyword: tuple[int, ...] = ()
        self.id_blocks: list[ReceivedBlock] = []
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def _trace(self, direction: str, data: bytes, note: str = "") -> None:
        if self._on_wire is not None:
            self._on_wire(direction, data, note)

    def _open_port(self) -> None:
        if self._ser is not None:
            return
        assert self.port is not None
        try:
            self._ser = serial.Serial(
                port=self.port,
                baudrate=self.baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.05,
                rtscts=False,
                dsrdtr=False,
            )
            deassert_modem_lines(self._ser)
            self._ser.reset_input_buffer()
            self._ser.reset_output_buffer()
        except serial.SerialException as exc:
            raise PortError(f"Could not open serial port {self.port}: {exc}") from exc

    def _read_exact(self, count: int, timeout_s: float) -> bytes:
        assert self._ser is not None
        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while len(buf) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._ser.timeout = min(remaining, 0.05)
            chunk = self._ser.read(count - len(buf))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def _write_byte(self, byte_val: int, echo_timeout_s: float = 0.25) -> None:
        assert self._ser is not None
        raw = bytes((byte_val & 0xFF,))
        self._ser.write(raw)
        flush = getattr(self._ser, "flush", None)
        if callable(flush):
            flush()
        if self.echo_kline:
            echo = self._read_exact(1, echo_timeout_s)
            if len(echo) != 1:
                raise Fiat9141Error(
                    f"Missing K-line loopback echo for transmitted byte 0x{byte_val:02X}."
                )
            if echo[0] != raw[0]:
                raise Fiat9141Error(
                    f"K-line loopback echo mismatch: sent 0x{raw[0]:02X}, read 0x{echo[0]:02X}."
                )

    def _wait_for_iso_keyword(self, timeout_s: float = 1.5) -> tuple[int, ...]:
        matched = bytearray()
        deadline = time.monotonic() + timeout_s
        while len(matched) < self.config.iso_keyword_len:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = self._read_exact(1, min(remaining, 0.05))
            if not chunk:
                continue
            b = chunk[0]
            if not matched:
                if b == SYNC_BYTE:
                    matched.append(b)
            else:
                matched.append(b)

        if len(matched) != self.config.iso_keyword_len:
            self._trace("rx", bytes(matched), "iso_keyword_timeout")
            raise SlowInitTimeoutError(
                f"Timed out waiting for {self.config.iso_keyword_len}-byte ISO keyword "
                f"sequence ({self.config.name} @ {self.baud} baud); received {bytes(matched).hex(' ').upper() or 'nothing'}."
            )

        self._trace("rx", bytes(matched), "iso_keyword")
        return tuple(matched)

    def send_block(self, title: int, payload: bytes = b"", ack_timeout_s: float = 0.5) -> bytes:
        """Send one read-only block to the ECU."""
        _validate_read_only_title(title)
        if self.config.use_seq_num:
            self._last_seq = (self._last_seq + 1) & 0xFF
        frame = build_block(self.config, title, payload, seq=self._last_seq)
        last_index = len(frame) - 1

        for idx, b in enumerate(frame):
            self._write_byte(b)
            if self.config.echo_block_bytes and idx < last_index:
                ack = self._read_exact(1, ack_timeout_s)
                expected = (~b) & 0xFF
                if len(ack) != 1 or ack[0] != expected:
                    got = f"0x{ack[0]:02X}" if ack else "timeout"
                    raise Fiat9141Error(
                        f"KWP-71 inverse ACK failed at byte {idx}: expected 0x{expected:02X}, got {got}."
                    )
            if self.inter_byte_delay_s > 0:
                time.sleep(self.inter_byte_delay_s)

        self._trace("tx", frame, f"block title=0x{title:02X}")
        return frame

    def recv_block(self, timeout_s: float = 1.0) -> ReceivedBlock:
        """Receive one variable-length block from the ECU."""
        block = self._recv_optional(timeout_s)
        if block is None:
            raise Fiat9141Error("Timed out waiting for block length byte from ECU.")
        return block

    def _recv_optional(self, timeout_s: float) -> ReceivedBlock | None:
        """Receive one block, returning None when no length byte arrives in time."""
        first = self._read_exact(1, timeout_s)
        if len(first) != 1:
            return None

        length_byte = first[0]
        if length_byte < (3 if self.config.use_seq_num else 2):
            raise BlockChecksumError(f"Invalid incoming block length byte: 0x{length_byte:02X}.")

        raw = bytearray(first)
        if self.config.echo_block_bytes:
            if self.inter_byte_delay_s > 0:
                time.sleep(self.inter_byte_delay_s)
            self._write_byte((~length_byte) & 0xFF)

        for idx in range(1, length_byte + 1):
            chunk = self._read_exact(1, timeout_s)
            if len(chunk) != 1:
                self._trace("rx", bytes(raw), "block_timeout")
                raise Fiat9141Error(
                    f"Timed out receiving block byte {idx}/{length_byte} from ECU."
                )
            b = chunk[0]
            raw.append(b)
            if self.config.echo_block_bytes and idx < length_byte:
                if self.inter_byte_delay_s > 0:
                    time.sleep(self.inter_byte_delay_s)
                self._write_byte((~b) & 0xFF)

        raw_bytes = bytes(raw)
        self._trace("rx", raw_bytes, "block")
        block = parse_block(self.config, raw_bytes)
        if block.seq is not None:
            self._last_seq = block.seq
        return block

    def connect(
        self,
        wire_byte: int,
        keyword_timeout_s: float = 1.5,
        block_timeout_s: float = 1.0,
        unsolicited_timeout_s: float = 0.5,
        request_timeout_s: float = 0.75,
    ) -> tuple[int, ...]:
        """Run 5-baud slow init, ISO keyword ACK, and the post-init ID exchange.

        Two ECU behaviours are supported after the keyword ACK:

        * Chatty units send unsolicited ID blocks and end the phase with an
          Empty ACK (libiceblock-style exchange).
        * Silent units - for example the Allied MY97 airbag family, whose
          tester-driven exchange is documented publicly (mOByDiC-2620, Fiat
          07279 frames) - send nothing until the tester drives the link with
          the Empty ACK keep-alive and explicit request blocks.
        """
        self._open_port()
        assert self._ser is not None
        self._connected = False
        self._last_seq = 0
        self.keyword = ()
        self.id_blocks = []

        self._trace("meta", bytes((wire_byte & 0xFF,)), f"slow_init protocol={self.config.name} baud={self.baud}")
        if not self.skip_break:
            slow_init_5baud(
                self._ser,
                wire_byte,
                bit_time_s=self.bit_time_s,
                idle_settle_s=self.idle_settle_s,
            )

        kw = self._wait_for_iso_keyword(timeout_s=keyword_timeout_s)
        self.keyword = kw

        if self.config.iso_echo_index >= 0:
            echo_byte = kw[self.config.iso_echo_index]
            if self.config.iso_echo_inverted:
                echo_byte = (~echo_byte) & 0xFF
            time.sleep(0.005)
            self._write_byte(echo_byte)
            self._trace("tx", bytes((echo_byte,)), "iso_keyword_ack")

        first = self._recv_optional(unsolicited_timeout_s)
        if first is None:
            # Silent unit: the tester must drive the exchange. Send the Empty
            # ACK keep-alive, collect any immediate replies, and fall back to
            # an explicit RequestID when the unit stays quiet. The keyword
            # exchange itself proved the unit is present, so the session is
            # connected even if it never volunteers an ID block.
            self._connected = True
            self.send_block(BLOCK_EMPTY_ACK)
            self._collect_id_replies(max_blocks=4, timeout_s=request_timeout_s)
            if not self.id_blocks:
                self.send_block(BLOCK_REQUEST_ID)
                self._collect_id_replies(max_blocks=4, timeout_s=request_timeout_s)
            return kw

        # Chatty unit: collect unsolicited ID blocks until the ECU sends Empty ACK (0x09).
        max_id_blocks = 32
        blk = first
        for _ in range(max_id_blocks):
            if blk.title == BLOCK_EMPTY_ACK:
                self._connected = True
                return kw
            if blk.title in (BLOCK_NACK, BLOCK_NOT_SUPPORTED):
                raise BlockNackError(blk.title)
            self.id_blocks.append(blk)
            self.send_block(BLOCK_EMPTY_ACK)
            blk = self.recv_block(timeout_s=block_timeout_s)

        raise Fiat9141Error("ECU sent too many post-init blocks without an Empty ACK (0x09).")

    def _collect_id_replies(self, *, max_blocks: int, timeout_s: float) -> bool:
        """Collect ECU reply blocks after a tester request, ACKing each one.

        Stops on an Empty ACK terminator or on timeout. Returns True when an
        Empty ACK was seen.
        """
        for _ in range(max_blocks):
            blk = self._recv_optional(timeout_s)
            if blk is None:
                return False
            if blk.title == BLOCK_EMPTY_ACK:
                return True
            if blk.title in (BLOCK_NACK, BLOCK_NOT_SUPPORTED):
                raise BlockNackError(blk.title)
            self.id_blocks.append(blk)
            self.send_block(BLOCK_EMPTY_ACK)
        return False

    def read_trouble_codes(self, block_timeout_s: float = 1.0) -> tuple[bytes, list[ReceivedBlock]]:
        """Send 0x07 ReadTroubleCodes and return concatenated payload and raw blocks."""
        if not self._connected:
            raise Fiat9141Error("Not connected to an ECU.")

        self.send_block(BLOCK_READ_DTCS)
        payload = bytearray()
        blocks: list[ReceivedBlock] = []
        max_reply_blocks = 64

        for _ in range(max_reply_blocks):
            blk = self._recv_optional(block_timeout_s)
            if blk is None:
                if blocks:
                    # Some units stop transmitting after the final data block
                    # instead of sending an Empty ACK terminator. Keep what was
                    # received rather than failing the read.
                    return bytes(payload), blocks
                raise Fiat9141Error(
                    f"ECU sent no reply to ReadTroubleCodes (0x07) within {block_timeout_s:.2f} s."
                )
            if blk.title == BLOCK_EMPTY_ACK:
                return bytes(payload), blocks
            if blk.title in (BLOCK_NACK, BLOCK_NOT_SUPPORTED):
                raise BlockNackError(blk.title)
            blocks.append(blk)
            payload.extend(blk.payload)
            self.send_block(BLOCK_EMPTY_ACK)

        raise Fiat9141Error("ECU sent too many trouble-code blocks without an Empty ACK (0x09).")

    def keepalive(self, block_timeout_s: float = 1.0) -> ReceivedBlock:
        """Send one Empty ACK (0x09) and read the ECU's reply block."""
        if not self._connected:
            raise Fiat9141Error("Not connected to an ECU.")
        self.send_block(BLOCK_EMPTY_ACK)
        return self.recv_block(timeout_s=block_timeout_s)

    def disconnect(self) -> None:
        """Send best-effort 0x06 Disconnect and close owned serial port."""
        if self._connected and self._ser is not None:
            try:
                self.send_block(BLOCK_DISCONNECT)
            except (IAWScanError, serial.SerialException, OSError):
                pass
        self._connected = False
        if self._owns_serial and self._ser is not None:
            try:
                self._ser.close()
            except OSError:
                pass
            self._ser = None

    def __enter__(self) -> "BlockExchangeClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.disconnect()
