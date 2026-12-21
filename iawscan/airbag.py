"""Read-only Airbag ECU session, auto-probing, wire recording, and simulation.

Targets late-1990s Fiat/Lancia/Alfa SRS units speaking FIAT-9141 or KWP-71
(for example AlliedSignal MY97 / C166 or TRW2 units over a KKL cable and
3-pin adapter). Phase 1 is strictly read-only: identification and trouble-code
reads only, with raw hex preserved alongside 5-byte FIAT-9141 DTC groups.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Sequence

from .allied1f import (
    ALLIED1F_DEFAULT_ADDR,
    ALLIED1F_DEFAULT_BAUD,
    ALLIED1F_PROTOCOL_NAME,
    CLEAR_ERRORS_FRAME,
    CMD_CLEAR_ERRORS,
    CMD_READ_BYTE,
    CMD_READ_ID,
    REG_AIRBAG_FAULT,
    REG_PRETENSIONER_FAULT,
    Allied1FClient,
    Allied1FClearResult,
    Allied1FFaultReport,
)
from .fiat9141 import (
    BLOCK_DISCONNECT,
    BLOCK_EMPTY_ACK,
    BLOCK_READ_DTCS,
    FIAT9141_CONFIG,
    KWP71_CONFIG,
    PROTOCOLS_BY_NAME,
    BlockExchangeClient,
    BlockProtocolConfig,
    Fiat9141Error,
    ReceivedBlock,
    SlowInitTimeoutError,
    checksum8,
    parse_block,
)
from .protocol import resolve_port
from .recorder import _unique_directory, format_utc

# Standard FIAT-9141 fault records are 5 bytes per stored code (libiceblock KWP71.cpp).
FIAT9141_DTC_GROUP_SIZE = 5

DEFAULT_AUTO_PROBES: tuple[tuple[BlockProtocolConfig, int, int], ...] = (
    (FIAT9141_CONFIG, 4800, 0x80),
    (FIAT9141_CONFIG, 1200, 0x80),
    (FIAT9141_CONFIG, 4800, 0x00),
    (KWP71_CONFIG, 4800, 0x80),
    (KWP71_CONFIG, 4800, 0x00),
    (KWP71_CONFIG, 9600, 0x80),
    (KWP71_CONFIG, 9600, 0x00),
)

AttemptCallback = Callable[[str, int, int, int, int], None]


@dataclass(frozen=True)
class AirbagDTCGroup:
    """One raw fault record group returned by 0x07 ReadTroubleCodes."""

    index: int
    raw: bytes

    @property
    def hex(self) -> str:
        return self.raw.hex(" ").upper()

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "length": len(self.raw),
            "raw_hex": self.hex,
            "bytes": [f"0x{b:02X}" for b in self.raw],
        }


@dataclass(frozen=True)
class AirbagConnectionInfo:
    """Captured handshake and identification blocks from an Airbag ECU."""

    protocol: str
    baud: int
    wire_byte: int
    keyword: tuple[int, ...]
    id_strings: tuple[str, ...]
    raw_id_blocks: tuple[bytes, ...]
    simulation: bool = False
    port: str | None = None
    session_dir: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "baud": self.baud,
            "wire_byte": f"0x{self.wire_byte:02X}",
            "keyword": [f"0x{b:02X}" for b in self.keyword],
            "id_strings": list(self.id_strings),
            "raw_id_blocks": [b.hex(" ").upper() for b in self.raw_id_blocks],
            "simulation": self.simulation,
            "port": None if self.simulation else self.port,
            "session_dir": self.session_dir,
        }


@dataclass(frozen=True)
class AirbagFaultReport:
    """Read-only Airbag ECU identification and raw trouble-code payload."""

    info: AirbagConnectionInfo
    raw_payload: bytes
    groups: tuple[AirbagDTCGroup, ...]
    raw_blocks: tuple[bytes, ...]
    decoded_faults: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "info": self.info.to_dict(),
            "fault_count_estimate": len(self.groups),
            "raw_payload_hex": self.raw_payload.hex(" ").upper(),
            "groups": [g.to_dict() for g in self.groups],
            "raw_blocks": [b.hex(" ").upper() for b in self.raw_blocks],
        }
        if self.decoded_faults is not None:
            out["decoded_faults"] = self.decoded_faults
        return out


def decode_id_strings(blocks: Sequence[ReceivedBlock | bytes]) -> tuple[str, ...]:
    """Decode printable ASCII text from post-init ECU ID payloads."""
    strings: list[str] = []
    for item in blocks:
        payload = item.payload if isinstance(item, ReceivedBlock) else bytes(item)
        if not payload:
            continue
        cleaned = "".join(chr(b) if 0x20 <= b <= 0x7E else " " for b in payload)
        collapsed = " ".join(cleaned.split())
        if collapsed:
            strings.append(collapsed)
    return tuple(strings)


def group_dtc_bytes(
    payload: bytes,
    group_size: int = FIAT9141_DTC_GROUP_SIZE,
) -> tuple[AirbagDTCGroup, ...]:
    """Split raw trouble-code bytes into fixed-size groups without dropping remainder bytes."""
    if group_size <= 0:
        raise ValueError("group_size must be positive.")
    if not payload:
        return ()
    groups: list[AirbagDTCGroup] = []
    for idx, start in enumerate(range(0, len(payload), group_size), start=1):
        groups.append(AirbagDTCGroup(index=idx, raw=payload[start : start + group_size]))
    return tuple(groups)


class AirbagRecorder:
    """Records read-only Airbag probe attempts and raw wire frames to session.json + wire.jsonl."""

    HEADER_FILE = "session.json"
    WIRE_FILE = "wire.jsonl"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        protocol_request: str,
        simulation: bool,
        port: str | None,
    ) -> None:
        self._started_utc = datetime.now(timezone.utc)
        self._t0 = time.monotonic()
        self._seq = 0
        self._closed = False
        self.directory = _unique_directory(Path(root), "airbag_ro", self._started_utc)
        self._header: dict[str, Any] = {
            "format_version": 1,
            "mode": "airbag_read_only",
            "protocol_request": protocol_request,
            "simulation": simulation,
            "port": None if simulation else port,
            "started_utc": format_utc(self._started_utc),
            "ended_utc": None,
            "duration_seconds": None,
            "result": None,
        }
        self._write_header()
        self._wire_fp = open(self.directory / self.WIRE_FILE, "a", encoding="utf-8")

    def _write_header(self) -> None:
        target = self.directory / self.HEADER_FILE
        tmp = self.directory / f"{self.HEADER_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._header, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)

    def record_wire(self, direction: str, data: bytes, note: str = "") -> None:
        if self._closed:
            return
        self._seq += 1
        entry: dict[str, Any] = {
            "seq": self._seq,
            "t": round(time.monotonic() - self._t0, 3),
            "utc": format_utc(),
            "dir": direction,
            "hex": data.hex(" ").upper(),
        }
        if note:
            entry["note"] = note
        self._wire_fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._wire_fp.flush()

    def set_result(self, result: dict[str, Any]) -> None:
        self._header["result"] = result
        self._write_header()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._wire_fp.flush()
            os.fsync(self._wire_fp.fileno())
            self._wire_fp.close()
            self._header["ended_utc"] = format_utc()
            self._header["duration_seconds"] = round(time.monotonic() - self._t0, 3)
            self._write_header()
        except OSError:
            pass

    def __enter__(self) -> "AirbagRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _build_ecu_frame(
    config: BlockProtocolConfig,
    title: int,
    payload: bytes = b"",
    seq: int = 1,
) -> bytes:
    """Helper to construct an ECU->tester FIAT-9141/KWP-71 frame for offline simulation."""
    seq_bytes = bytes((seq & 0xFF,)) if config.use_seq_num else b""
    length_byte = len(seq_bytes) + 1 + len(payload) + 1
    body = bytes((length_byte,)) + seq_bytes + bytes((title & 0xFF,)) + payload
    trailer = bytes((checksum8(body),)) if config.trailer == "checksum8" else b"\x03"
    return body + trailer


class _SimulatedBlockSerial:
    """In-memory serial stub emulating a single-wire K-line FIAT-9141 or KWP-71 Airbag ECU."""

    def __init__(self, config: BlockProtocolConfig = FIAT9141_CONFIG) -> None:
        self.config = config
        self.timeout: float = 0.05
        self._break_condition = False
        self._rx = bytearray()
        self._tx_buf = bytearray()
        self._tx_expected_len: int | None = None
        self._out_frame: bytes = b""
        self._out_idx: int = 0
        self._seq: int = 0
        self._stage = "keyword"
        self._id_specs = [
            (0xF6, b"46409123  "),
            (0xF6, b"ALLIED C166 SIM"),
            (BLOCK_EMPTY_ACK, b""),
        ]
        # Simulated 5-byte FIAT-9141 fault record.
        self._dtc_specs = [
            (0xFC, bytes((0x01, 0x0F, 0x44, 0x00, 0x01))),
            (BLOCK_EMPTY_ACK, b""),
        ]
        self._keyword = bytes((0x55, 0x8F, 0xC6, 0x01, 0x02, 0x03))[: config.iso_keyword_len]

    @property
    def break_condition(self) -> bool:
        return self._break_condition

    @break_condition.setter
    def break_condition(self, value: bool) -> None:
        self._break_condition = bool(value)

    def _queue_ecu_frame(self, title: int, payload: bytes = b"") -> None:
        self._seq = (self._seq + 1) & 0xFF
        frame = _build_ecu_frame(self.config, title, payload, seq=self._seq)
        if self.config.echo_block_bytes:
            self._out_frame = frame
            self._out_idx = 1
            self._rx.append(frame[0])
        else:
            self._rx.extend(frame)

    def reset_input_buffer(self) -> None:
        self._rx.clear()
        self._tx_buf.clear()
        self._tx_expected_len = None
        self._out_frame = b""
        self._out_idx = 0
        self._seq = 0
        self._stage = "keyword"
        self._rx.extend(self._keyword)

    def reset_output_buffer(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        if not self._rx:
            return b""
        n = min(size, len(self._rx))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def write(self, data: bytes) -> int:
        # Echo transmitted bytes on the simulated single-wire K-line.
        self._rx.extend(data)
        if self._stage == "keyword":
            expected_ack = (~self._keyword[self.config.iso_echo_index]) & 0xFF
            if data and data[-1] == expected_ack:
                self._stage = "id"
                title, payload = self._id_specs.pop(0)
                self._queue_ecu_frame(title, payload)
            return len(data)

        # If we are streaming a KWP-71 ECU->tester block byte-by-byte, consume inverse ACK.
        if self._out_frame:
            for b in data:
                expected = (~self._out_frame[self._out_idx - 1]) & 0xFF
                if b == expected:
                    self._rx.append(self._out_frame[self._out_idx])
                    self._out_idx += 1
                    if self._out_idx >= len(self._out_frame):
                        self._out_frame = b""
                        self._out_idx = 0
            return len(data)

        for b in data:
            self._tx_buf.append(b)
            if self._tx_expected_len is None:
                self._tx_expected_len = b + 1
            if self.config.echo_block_bytes and len(self._tx_buf) < self._tx_expected_len:
                self._rx.append((~b) & 0xFF)

            if self._tx_expected_len is not None and len(self._tx_buf) == self._tx_expected_len:
                raw = bytes(self._tx_buf)
                self._tx_buf.clear()
                self._tx_expected_len = None
                block = parse_block(self.config, raw)
                if block.seq is not None:
                    self._seq = block.seq
                if self._stage == "id":
                    if block.title == BLOCK_EMPTY_ACK and self._id_specs:
                        title, payload = self._id_specs.pop(0)
                        self._queue_ecu_frame(title, payload)
                        if not self._id_specs:
                            self._stage = "ready"
                elif self._stage == "ready":
                    if block.title == BLOCK_READ_DTCS:
                        self._stage = "dtcs"
                        title, payload = self._dtc_specs.pop(0)
                        self._queue_ecu_frame(title, payload)
                    elif block.title == BLOCK_EMPTY_ACK:
                        self._queue_ecu_frame(BLOCK_EMPTY_ACK)
                    elif block.title == BLOCK_DISCONNECT:
                        self._stage = "closed"
                elif self._stage == "dtcs":
                    if block.title == BLOCK_EMPTY_ACK and self._dtc_specs:
                        title, payload = self._dtc_specs.pop(0)
                        self._queue_ecu_frame(title, payload)
                        if not self._dtc_specs:
                            self._stage = "ready"
        return len(data)


def build_probe_plan(
    protocol: str = "auto",
    baud: int | None = None,
    addr: int | None = None,
) -> list[tuple[BlockProtocolConfig, int, int]]:
    """Build the ordered list of (config, baud, wire_byte) attempts to try."""
    if addr is not None and not 0 <= addr <= 0xFF:
        raise ValueError(f"Slow-init wire byte out of range (0x00..0xFF): 0x{addr:02X}")
    if baud is not None and baud <= 0:
        raise ValueError(f"Baud rate must be positive, got {baud}.")

    proto_key = protocol.strip().lower()
    if proto_key == "auto":
        candidates: list[tuple[BlockProtocolConfig, int, int]] = []
        seen: set[tuple[str, int, int]] = set()
        for cfg, default_b, default_a in DEFAULT_AUTO_PROBES:
            use_b = baud if baud is not None else default_b
            use_a = addr if addr is not None else default_a
            key = (cfg.name, use_b, use_a)
            if key not in seen:
                seen.add(key)
                candidates.append((cfg, use_b, use_a))
        return candidates

    if proto_key == ALLIED1F_PROTOCOL_NAME:
        return []

    if proto_key not in PROTOCOLS_BY_NAME:
        valid = ", ".join(["auto", ALLIED1F_PROTOCOL_NAME, *sorted(PROTOCOLS_BY_NAME)])
        raise ValueError(f"Unknown Airbag protocol {protocol!r}. Valid options: {valid}.")

    cfg = PROTOCOLS_BY_NAME[proto_key]
    use_b = baud if baud is not None else cfg.default_baud
    addrs = (addr,) if addr is not None else (0x80, 0x00)
    return [(cfg, use_b, a) for a in addrs]


def _run_read_only_airbag(
    *,
    read_faults: bool,
    port: str | None = None,
    protocol: str = "auto",
    baud: int | None = None,
    addr: int | None = None,
    simulate: bool = False,
    record_dir: str | os.PathLike[str] | None = None,
    on_attempt: AttemptCallback | None = None,
    wait_between_probes: bool = True,
) -> tuple[AirbagConnectionInfo, AirbagFaultReport | None]:
    plan = build_probe_plan(protocol=protocol, baud=baud, addr=addr)
    proto_key = protocol.strip().lower()
    resolved_port = None if simulate else resolve_port(port)

    recorder: AirbagRecorder | None = None
    if record_dir is not None:
        recorder = AirbagRecorder(
            record_dir,
            protocol_request=protocol,
            simulation=simulate,
            port=resolved_port,
        )

    errors: list[str] = []
    try:
        # When explicitly requested (or in auto mode on real hardware), try
        # Allied Signal Airbag (1F) / TRW2 read-only handshake (1200 baud, no ~K2 ACK).
        if not simulate and (proto_key == ALLIED1F_PROTOCOL_NAME or proto_key == "auto"):
            use_baud = baud if baud is not None else ALLIED1F_DEFAULT_BAUD
            use_addr = addr if addr is not None else ALLIED1F_DEFAULT_ADDR
            if on_attempt is not None:
                on_attempt(ALLIED1F_PROTOCOL_NAME, use_baud, use_addr, 1, 1 + len(plan))
            allied = Allied1FClient(
                port=resolved_port,
                baud=use_baud,
                on_wire=recorder.record_wire if recorder is not None else None,
            )
            try:
                keyword = allied.connect(use_addr)
                assert allied.ecu_id is not None
                info = AirbagConnectionInfo(
                    protocol=ALLIED1F_PROTOCOL_NAME,
                    baud=use_baud,
                    wire_byte=use_addr,
                    keyword=keyword,
                    id_strings=(
                        f"P/N {allied.ecu_id.fiat_part_number}",
                        f"Serial {allied.ecu_id.serial}",
                        f"Date {allied.ecu_id.date}",
                    ),
                    raw_id_blocks=(allied.ecu_id.raw,),
                    simulation=False,
                    port=resolved_port,
                    session_dir=str(recorder.directory) if recorder is not None else None,
                )
                fault_report: AirbagFaultReport | None = None
                if read_faults:
                    allied_faults = allied.read_fault_report()
                    raw_regs = bytes((
                        allied_faults.write_protect,
                        allied_faults.airbag_fault_code,
                        allied_faults.defective_index_1,
                        allied_faults.time_elapsed_1,
                        allied_faults.pretensioner_fault_code,
                    ))
                    groups: list[AirbagDTCGroup] = []
                    if allied_faults.airbag_fault_code != 0x00:
                        groups.append(
                            AirbagDTCGroup(index=1, raw=bytes((0x02, allied_faults.airbag_fault_code)))
                        )
                    if allied_faults.pretensioner_fault_code not in (0x00, 0xFF):
                        groups.append(
                            AirbagDTCGroup(
                                index=len(groups) + 1,
                                raw=bytes((0x0B, allied_faults.pretensioner_fault_code)),
                            )
                        )
                    fault_report = AirbagFaultReport(
                        info=info,
                        raw_payload=raw_regs,
                        groups=tuple(groups),
                        raw_blocks=(raw_regs,),
                        decoded_faults=allied_faults.to_dict(),
                    )
                if recorder is not None:
                    recorder.set_result(
                        fault_report.to_dict() if fault_report is not None else info.to_dict()
                    )
                return info, fault_report
            except Fiat9141Error as exc:
                errors.append(f"{ALLIED1F_PROTOCOL_NAME}@{use_baud} addr=0x{use_addr:02X}: {exc}")
                if proto_key == ALLIED1F_PROTOCOL_NAME:
                    raise SlowInitTimeoutError(
                        f"Allied Signal Airbag (1F) did not respond ({exc})."
                    ) from exc
                if wait_between_probes and plan:
                    time.sleep(2.5)
            finally:
                allied.close()

        attempts = [plan[0]] if simulate else plan
        total = len(attempts)

        for idx, (cfg, use_baud, wire_byte) in enumerate(attempts, start=1):
            if on_attempt is not None:
                on_attempt(cfg.name, use_baud, wire_byte, idx, total)

            sim_ser = _SimulatedBlockSerial(cfg) if simulate else None
            if sim_ser is not None:
                sim_ser.reset_input_buffer()

            client = BlockExchangeClient(
                port=resolved_port,
                config=cfg,
                baud=use_baud,
                ser=sim_ser,
                echo_kline=True,
                skip_break=simulate,
                inter_byte_delay_s=0.0 if simulate else 0.002,
                on_wire=recorder.record_wire if recorder is not None else None,
            )
            try:
                try:
                    keyword = client.connect(wire_byte)
                except Fiat9141Error as exc:
                    errors.append(f"{cfg.name}@{use_baud} addr=0x{wire_byte:02X}: {exc}")
                    if wait_between_probes and idx < total:
                        time.sleep(cfg.reconnect_wait_s)
                    continue

                info = AirbagConnectionInfo(
                    protocol=cfg.name,
                    baud=use_baud,
                    wire_byte=wire_byte,
                    keyword=keyword,
                    id_strings=decode_id_strings(client.id_blocks),
                    raw_id_blocks=tuple(blk.raw for blk in client.id_blocks),
                    simulation=simulate,
                    port=resolved_port,
                    session_dir=str(recorder.directory) if recorder is not None else None,
                )
                fault_report: AirbagFaultReport | None = None
                if read_faults:
                    payload, blocks = client.read_trouble_codes()
                    fault_report = AirbagFaultReport(
                        info=info,
                        raw_payload=payload,
                        groups=group_dtc_bytes(payload),
                        raw_blocks=tuple(blk.raw for blk in blocks),
                    )
                if recorder is not None:
                    recorder.set_result(
                        fault_report.to_dict() if fault_report is not None else info.to_dict()
                    )
                return info, fault_report
            finally:
                client.disconnect()

        detail = "; ".join(errors) if errors else "no probes executed"
        raise SlowInitTimeoutError(
            "Airbag ECU did not respond to any slow-init probe "
            f"({detail}). Verify ignition is ON (MAR), adapter clips have 12 V, "
            "and the 3-pin adapter is plugged into the cabin Airbag connector."
        )
    finally:
        if recorder is not None:
            recorder.close()


def read_airbag_info(
    *,
    port: str | None = None,
    protocol: str = "auto",
    baud: int | None = None,
    addr: int | None = None,
    simulate: bool = False,
    record_dir: str | os.PathLike[str] | None = None,
    on_attempt: AttemptCallback | None = None,
    wait_between_probes: bool = True,
) -> AirbagConnectionInfo:
    """Connect read-only to an Airbag ECU and return handshake and ID blocks."""
    info, _ = _run_read_only_airbag(
        read_faults=False,
        port=port,
        protocol=protocol,
        baud=baud,
        addr=addr,
        simulate=simulate,
        record_dir=record_dir,
        on_attempt=on_attempt,
        wait_between_probes=wait_between_probes,
    )
    return info


class _SimulatedAllied1FSerial:
    """In-memory single-wire K-line stub for Allied Signal Airbag (1F) simulation."""

    _KEYWORD = bytes((0x55, 0xA7, 0x86, 0x01, 0x15, 0x98))
    _ID_BLOCK = bytes((0x02, 0x03, 0x98, 0x10, 0x20, 0x30, 0x40, 0x00, 0x46, 0x40, 0x83, 0x49))

    def __init__(self, initial_fault: int = 0x04) -> None:
        self.timeout: float = 0.05
        self._rx = bytearray(self._KEYWORD)
        self._tx = bytearray()
        self._memory: dict[int, int] = {
            0x01: 0x00,
            REG_AIRBAG_FAULT: initial_fault & 0xFF,
            0x03: 0x00,
            0x09: 0x01,
            REG_PRETENSIONER_FAULT: 0xFF,
        }

    def reset_input_buffer(self) -> None:
        pass

    def reset_output_buffer(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        if not self._rx:
            return b""
        n = min(size, len(self._rx))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def write(self, data: bytes) -> int:
        # Echo local K-line bytes.
        self._rx.extend(data)
        self._tx.extend(data)
        if len(self._tx) == 4:
            frame = bytes(self._tx)
            self._tx.clear()
            cmd, cmd_inv, arg, arg_inv = frame
            if cmd_inv == (cmd ^ 0xFF) and arg_inv == (arg ^ 0xFF):
                if cmd == CMD_READ_ID and arg == 0x0A:
                    self._rx.extend(self._ID_BLOCK)
                elif cmd == CMD_READ_BYTE:
                    val = self._memory.get(arg, 0x00)
                    self._rx.extend((arg, arg ^ 0xFF, val, val ^ 0xFF))
                elif frame == CLEAR_ERRORS_FRAME:
                    self._memory[REG_AIRBAG_FAULT] = 0x00
                    self._rx.extend(frame)
        return len(data)


def clear_airbag_faults(
    *,
    port: str | None = None,
    protocol: str = ALLIED1F_PROTOCOL_NAME,
    baud: int | None = None,
    addr: int | None = None,
    simulate: bool = False,
    force: bool = False,
    confirm_write: bool = False,
    settle_s: float = 0.4,
    record_dir: str | os.PathLike[str] | None = None,
    on_attempt: AttemptCallback | None = None,
    confirm_fn: Callable[[AirbagConnectionInfo, Allied1FFaultReport], bool] | None = None,
    sim_initial_fault: int = 0x04,
) -> tuple[AirbagConnectionInfo, Allied1FFaultReport, Allied1FClearResult | None]:
    """Connect to Allied Signal Airbag (1F), read faults, and optionally send 04 FB 04 FB.

    Returns ``(info, before_report, clear_result)``. ``clear_result`` is ``None`` when
    no clear frame was sent (no stored fault without ``force``, or cancelled by ``confirm_fn``).
    """
    proto_key = protocol.strip().lower()
    if proto_key != ALLIED1F_PROTOCOL_NAME:
        raise ValueError(
            f"Airbag clear is currently implemented only for {ALLIED1F_PROTOCOL_NAME!r}, "
            f"got {protocol!r}."
        )
    if not simulate and not confirm_write and confirm_fn is None:
        raise ValueError(
            "Refusing to clear real Airbag ECU without confirm_write=True or confirm_fn."
        )

    use_baud = baud if baud is not None else ALLIED1F_DEFAULT_BAUD
    use_addr = addr if addr is not None else ALLIED1F_DEFAULT_ADDR
    resolved_port = None if simulate else resolve_port(port)

    recorder: AirbagRecorder | None = None
    if record_dir is not None:
        recorder = AirbagRecorder(
            record_dir,
            protocol_request=f"{proto_key}:clear",
            simulation=simulate,
            port=resolved_port,
        )

    try:
        if on_attempt is not None:
            on_attempt(ALLIED1F_PROTOCOL_NAME, use_baud, use_addr, 1, 1)

        sim_ser = _SimulatedAllied1FSerial(initial_fault=sim_initial_fault) if simulate else None
        allied = Allied1FClient(
            port=resolved_port,
            baud=use_baud,
            ser=sim_ser,
            skip_break=simulate,
            keyword_delay_s=0.0 if simulate else 0.017,
            on_wire=recorder.record_wire if recorder is not None else None,
        )
        try:
            keyword = allied.connect(use_addr)
            assert allied.ecu_id is not None
            info = AirbagConnectionInfo(
                protocol=ALLIED1F_PROTOCOL_NAME,
                baud=use_baud,
                wire_byte=use_addr,
                keyword=keyword,
                id_strings=(
                    f"P/N {allied.ecu_id.fiat_part_number}",
                    f"Serial {allied.ecu_id.serial}",
                    f"Date {allied.ecu_id.date}",
                ),
                raw_id_blocks=(allied.ecu_id.raw,),
                simulation=simulate,
                port=resolved_port,
                session_dir=str(recorder.directory) if recorder is not None else None,
            )
            before = allied.read_fault_report()

            if before.airbag_fault_code == 0x00 and not force:
                if recorder is not None:
                    recorder.set_result({"outcome": "nothing_to_clear", "before": before.to_dict()})
                return info, before, None

            if not simulate and not confirm_write:
                assert confirm_fn is not None
                if not confirm_fn(info, before):
                    if recorder is not None:
                        recorder.set_result({"outcome": "cancelled", "before": before.to_dict()})
                    return info, before, None

            reply = allied.clear_errors(
                confirm_write=True,
                settle_s=0.0 if simulate else settle_s,
            )
            after = allied.read_fault_report()
            result = Allied1FClearResult(
                tx_frame=CLEAR_ERRORS_FRAME,
                rx_reply=reply,
                before=before,
                after=after,
            )
            if recorder is not None:
                recorder.set_result(result.to_dict())
            return info, before, result
        finally:
            allied.close()
    finally:
        if recorder is not None:
            recorder.close()


def read_airbag_faults(
    *,
    port: str | None = None,
    protocol: str = "auto",
    baud: int | None = None,
    addr: int | None = None,
    simulate: bool = False,
    record_dir: str | os.PathLike[str] | None = None,
    on_attempt: AttemptCallback | None = None,
    wait_between_probes: bool = True,
) -> AirbagFaultReport:
    """Connect read-only to an Airbag ECU and read stored trouble-code bytes (0x07)."""
    _, report = _run_read_only_airbag(
        read_faults=True,
        port=port,
        protocol=protocol,
        baud=baud,
        addr=addr,
        simulate=simulate,
        record_dir=record_dir,
        on_attempt=on_attempt,
        wait_between_probes=wait_between_probes,
    )
    assert report is not None
    return report
