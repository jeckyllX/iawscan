#!/usr/bin/env python3
"""Allied Signal Airbag (1F) ECU emulator for protocol mining.

Replays the responses recorded from a real Allied Signal airbag module
(``sessions/allied1f-dump.json``) so a diagnostic tool can "connect" to a virtual
module and reveal the frames it sends. The usual setup points the tool at one end
of a ``socat`` pseudo-terminal pair while this emulator serves the other end; the
wire log then shows exactly what the tool transmitted.

The emulator transmits only bytes that the recorded module transmitted. It never
opens a vehicle bus, never writes to an ECU, and never modifies the dump.

Recorded behaviour (see ``findings-allied1f-map-*.md`` and ``iawscan/allied1f.py``):

  * 5-baud slow init          -> 6-byte ISO keyword (55 A7 86 01 15 98)
  * 00 FF 0A F5 (read ID)     -> 12-byte identification block
  * 03 FC <reg> <~reg> (read) -> <reg> <~reg> <val> <~val>
  * anything else             -> 05 FA

A Linux pseudo-terminal does not carry the 5-baud break, so the emulator cannot
observe the init. It emits the keyword on a timer instead (``--keyword-delay``),
and can repeat it (``--keyword-interval``) until the tool sends its first byte.
Requests are assumed to be the 4-byte complemented frames above; longer or
unknown frames are logged and answered with 05 FA so the tool keeps talking.

Wire log: ``<log>/emulator-<timestamp>/wire.jsonl``, one entry per event in the
iawscan session format. ``dir`` is seen from the tester's side: "tx" is
tester -> ECU, "rx" is ECU -> tester.

Usage:
  # built-in pseudo-terminal (no socat needed); the printed tester end is what
  # the tool opens:
  tools/allied1f_emu.py serve --pty --keyword-interval 1.0
  # or bind an existing pair:
  socat -d -d pty,raw,echo=0 pty,raw,echo=0
  tools/allied1f_emu.py serve --port /dev/pts/<ecu-end>
  tools/allied1f_emu.py selftest      # offline self-check, no hardware
"""

from __future__ import annotations

import argparse
import json
import os
import select
import sys
import termios
import time
import tty
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

import serial

# Allow running this file directly (python3 tools/allied1f_emu.py) by making the
# repository root importable before the iawscan package is imported.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from iawscan.allied1f import (  # noqa: E402
    CMD_CLEAR_ERRORS,
    CMD_READ_BYTE,
    CMD_READ_ID,
    decode_allied1f_id,
    decode_trw2_fault,
)
from iawscan.recorder import format_utc  # noqa: E402

DEFAULT_DUMP = _REPO_ROOT / "sessions" / "allied1f-dump.json"
DEFAULT_KEYWORD_DELAY_S = 2.2
READ_FRAME_LENGTH = 4
NAK = bytes((0x05, 0xFA))
READ_ID_FRAME = bytes((CMD_READ_ID, CMD_READ_ID ^ 0xFF, 0x0A, 0x0A ^ 0xFF))
# Clear-errors request (4-byte complemented frame).
CLEAR_ERRORS_FRAME = bytes(
    (CMD_CLEAR_ERRORS, CMD_CLEAR_ERRORS ^ 0xFF, 0x04, 0x04 ^ 0xFF)
)


@dataclass(frozen=True)
class RecordedEcu:
    """Responses recorded from one real Allied Signal airbag module."""

    keyword: bytes
    id_block: bytes
    registers: bytes

    @classmethod
    def from_json(cls, path: str | os.PathLike[str]) -> "RecordedEcu":
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        registers = bytearray(256)
        for key, value in data["bytes"].items():
            index = int(key, 16)
            if not 0 <= index < 256:
                raise ValueError(f"register index out of range: {key!r}")
            registers[index] = int(value, 16) & 0xFF
        ecu = cls(
            keyword=bytes.fromhex(data["iso"]),
            id_block=bytes.fromhex(data["id"]),
            registers=bytes(registers),
        )
        if len(ecu.keyword) != 6:
            raise ValueError(f"expected a 6-byte ISO keyword, got {len(ecu.keyword)}")
        if len(ecu.id_block) != 12:
            raise ValueError(f"expected a 12-byte ID block, got {len(ecu.id_block)}")
        return ecu

    def summary_lines(self) -> list[str]:
        info = decode_allied1f_id(self.id_block)
        fault = self.registers[0x02]
        return [
            f"keyword   : {self.keyword.hex(' ').upper()}",
            f"id block  : {self.id_block.hex(' ').upper()}",
            f"part no.  : {info.fiat_part_number}   date {info.date}   serial {info.serial}",
            f"reg 0x02  : 0x{fault:02X}  ({decode_trw2_fault(fault)})",
        ]


@dataclass(frozen=True)
class Transmit:
    """Bytes to send back for one received byte: K-line echo plus any reply."""

    echo: bytes = b""
    reply: bytes = b""
    note: str = ""


class Allied1FEmulator:
    """Protocol-only Allied Signal (1F) ECU: feed it bytes, get bytes back.

    The class holds no I/O; :meth:`feed` maps each received byte to the bytes the
    module would transmit. It is deterministic, so it can be unit-tested without a
    serial port.
    """

    def __init__(
        self,
        ecu: RecordedEcu,
        *,
        echo: bool = True,
        nak_unknown: bool = True,
        lenient_reads: bool = False,
        ack_clear_errors: bool = False,
    ) -> None:
        self._ecu = ecu
        self.echo = echo
        self.nak_unknown = nak_unknown
        # Some tools complement the register byte differently. With this enabled a
        # read whose complement byte does not match is still answered, using the
        # address from the request, so the tool gets a valid reply instead of 05 FA.
        self.lenient_reads = lenient_reads
        # EXPERIMENTAL. The real ECU's answer to the clear-errors frame (04 FB 04 FB)
        # has never been observed, only the request. Turning this on echoes the
        # request back so the tool proceeds past the clear; it is a probe to reveal
        # any follow-up frames, not a claim about real module behaviour.
        self.ack_clear_errors = ack_clear_errors
        self._buffer = bytearray()
        self.frames: list[bytes] = []
        self.unknown_frames: list[bytes] = []
        self.clear_requests: list[bytes] = []

    @property
    def saw_traffic(self) -> bool:
        """True once the tool has sent at least one complete request frame."""
        return bool(self.frames) or bool(self.unknown_frames) or bool(self.clear_requests)

    def begin(self) -> bytes:
        """Return the ECU's answer to the 5-baud slow init: the ISO keyword."""
        return self._ecu.keyword

    def feed(self, byte: int) -> Transmit:
        """Handle one received byte and return the bytes to transmit."""
        buffer = self._buffer
        buffer.append(byte & 0xFF)
        reply = b""
        note = ""
        while len(buffer) >= READ_FRAME_LENGTH:
            frame = bytes(buffer[:READ_FRAME_LENGTH])
            del buffer[:READ_FRAME_LENGTH]
            reply += self._reply_for(frame)
            note = f"reply {frame.hex(' ').upper()}"
        echo = bytes((byte & 0xFF,)) if self.echo else b""
        return Transmit(echo=echo, reply=reply, note=note)

    def _reply_for(self, frame: bytes) -> bytes:
        if frame == READ_ID_FRAME:
            self.frames.append(frame)
            return self._ecu.id_block

        if frame[0] == CMD_READ_BYTE and frame[1] == (CMD_READ_BYTE ^ 0xFF):
            self.frames.append(frame)
            addr = frame[2]
            if frame[3] != (addr ^ 0xFF) and not self.lenient_reads:
                return NAK
            value = self._ecu.registers[addr]
            return bytes((addr, addr ^ 0xFF, value, value ^ 0xFF))

        if frame[0] == CMD_CLEAR_ERRORS and frame[1] == (CMD_CLEAR_ERRORS ^ 0xFF):
            self.clear_requests.append(frame)
            if self.ack_clear_errors:
                # Experimental: echo the request back so the tool continues. The
                # real acknowledgement has not been observed.
                return frame
            return NAK if self.nak_unknown else b""

        self.unknown_frames.append(frame)
        return NAK if self.nak_unknown else b""


class Channel(Protocol):
    """Byte channel the serve loop reads from and writes to."""

    def read_byte(self, timeout: float) -> bytes: ...

    def write(self, data: bytes) -> None: ...

    def discard_pending(self) -> None:
        """Drop bytes already queued towards the tester."""
        ...


class SerialChannel:
    """Channel backed by a pyserial port."""

    def __init__(self, port: str, baud: int) -> None:
        self._ser = serial.Serial(port=port, baudrate=baud, timeout=0.05)

    def read_byte(self, timeout: float) -> bytes:
        self._ser.timeout = timeout
        return self._ser.read(1)

    def write(self, data: bytes) -> None:
        self._ser.write(data)
        self._ser.flush()

    def discard_pending(self) -> None:
        return

    def close(self) -> None:
        self._ser.close()


class FdChannel:
    """Channel backed by the raw master fd of a pseudo-terminal.

    ``tester_fd`` is the slave end the tool opens. It is only used to discard
    stale keyword bytes queued towards the tester, so a repeated keyword cannot
    pile up in the tool's input buffer.
    """

    def __init__(self, fd: int, tester_fd: int | None = None) -> None:
        self._fd = fd
        self._tester_fd = tester_fd

    def read_byte(self, timeout: float) -> bytes:
        ready, _, _ = select.select([self._fd], [], [], timeout)
        if not ready:
            return b""
        return os.read(self._fd, 1)

    def write(self, data: bytes) -> None:
        os.write(self._fd, data)

    def discard_pending(self) -> None:
        if self._tester_fd is not None:
            termios.tcflush(self._tester_fd, termios.TCIFLUSH)

    def close(self) -> None:
        pass


class PtyPair:
    """A pseudo-terminal pair: the emulator keeps the master, the tool opens the slave."""

    def __init__(self) -> None:
        self.master_fd, self.slave_fd = os.openpty()
        # Raw mode turns off echo and line editing; without it the slave echoes
        # the emulator's own writes back and the emulator reads its own keyword.
        tty.setraw(self.slave_fd)
        self.slave_path = os.ttyname(self.slave_fd)

    def channel(self) -> FdChannel:
        return FdChannel(self.master_fd, self.slave_fd)

    def close(self) -> None:
        for fd in (self.slave_fd, self.master_fd):
            try:
                os.close(fd)
            except OSError:
                pass


class WireLogger:
    """Appends wire events to ``wire.jsonl`` in the iawscan session format."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.path = directory / "wire.jsonl"
        self._fp = open(self.path, "a", encoding="utf-8")
        self._seq = 0
        self._t0 = time.monotonic()

    def log(self, direction: str, data: bytes, note: str = "") -> None:
        if not data:
            return
        self._seq += 1
        record = {
            "seq": self._seq,
            "t": round(time.monotonic() - self._t0, 3),
            "utc": format_utc(),
            "dir": direction,
            "hex": data.hex(" ").upper(),
            "note": note,
        }
        self._fp.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fp.flush()

    def close(self) -> None:
        try:
            self._fp.close()
        except OSError:
            pass


def serve(
    channel: Channel,
    emulator: Allied1FEmulator,
    logger: WireLogger | None = None,
    *,
    keyword_delay: float = DEFAULT_KEYWORD_DELAY_S,
    keyword_interval: float = 0.0,
    duration: float = 0.0,
    on_status: Callable[[Allied1FEmulator], None] | None = None,
) -> Allied1FEmulator:
    """Run the emulator loop until ``duration`` elapses or the user interrupts.

    ``keyword_delay`` < 0 disables the keyword entirely. When ``keyword_interval``
    is positive the keyword is re-sent every interval while the link is quiet, so
    the tool can pick it up after its own initialisation flush.
    """
    start = time.monotonic()
    deadline = None if duration <= 0 else start + duration
    interval = keyword_interval if keyword_interval > 0 else None
    next_keyword = start + keyword_delay if keyword_delay >= 0 else None
    last_activity = start

    try:
        while True:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break

            # Keep the keyword available until the tool drives the link: emit it
            # whenever the link has been quiet for one interval. While the tool is
            # exchanging frames the link is busy, so nothing is injected into the
            # middle of a read.
            if next_keyword is not None and now >= next_keyword:
                quiet = interval is None or (now - last_activity) >= interval
                if quiet:
                    keyword = emulator.begin()
                    channel.discard_pending()
                    channel.write(keyword)
                    if logger is not None:
                        logger.log("rx", keyword, "iso_keyword")
                    next_keyword = now + interval if interval else None

            chunk = channel.read_byte(0.05)
            if not chunk:
                continue

            last_activity = time.monotonic()
            transmit = emulator.feed(chunk[0])
            if logger is not None:
                logger.log("tx", chunk, "byte")
            if transmit.echo:
                channel.write(transmit.echo)
                if logger is not None:
                    logger.log("rx", transmit.echo, "echo")
            if transmit.reply:
                channel.write(transmit.reply)
                if logger is not None:
                    logger.log("rx", transmit.reply, transmit.note or "reply")
    except KeyboardInterrupt:
        pass

    if callable(on_status):
        on_status(emulator)
    return emulator


def _print_start_banner(ecu: RecordedEcu, log_dir: Path, port: str, keyword_delay: float) -> None:
    print("Allied Signal Airbag (1F) emulator")
    for line in ecu.summary_lines():
        print(f"  {line}")
    print(f"  tester end: {port}")
    print(f"  wire log  : {log_dir / 'wire.jsonl'}")
    if keyword_delay < 0:
        print("  keyword   : disabled (--keyword-delay is negative)")
    print("Waiting for the tool. Press Ctrl+C to stop.")


def _print_summary(emulator: Allied1FEmulator) -> None:
    print()
    print(f"frames served : {len(emulator.frames)}")
    print(f"unknown frames: {len(emulator.unknown_frames)}")
    for frame in emulator.unknown_frames[:20]:
        print(f"  0x{frame.hex(' ').upper()}")


def cmd_serve(args: argparse.Namespace) -> int:
    if not args.pty and not args.port:
        print("either --port or --pty is required", file=sys.stderr)
        return 2

    ecu = RecordedEcu.from_json(args.dump)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_dir = Path(args.log) / f"emulator-{stamp}"

    pair: PtyPair | None = None
    if args.pty:
        pair = PtyPair()
        channel: Channel = pair.channel()
        tester_end = pair.slave_path
    else:
        try:
            channel = SerialChannel(args.port, args.baud)
        except serial.SerialException as exc:
            print(f"cannot open {args.port}: {exc}", file=sys.stderr)
            return 1
        tester_end = args.port

    logger = WireLogger(log_dir)
    emulator = Allied1FEmulator(
        ecu,
        echo=not args.no_echo,
        nak_unknown=not args.no_nak,
        lenient_reads=args.lenient_reads,
        ack_clear_errors=args.ack_clear,
    )
    _print_start_banner(ecu, log_dir, tester_end, args.keyword_delay)

    try:
        serve(
            channel,
            emulator,
            logger,
            keyword_delay=args.keyword_delay,
            keyword_interval=args.keyword_interval,
            duration=args.duration,
            on_status=_print_summary,
        )
    finally:
        logger.close()
        channel.close()
        if pair is not None:
            pair.close()
    return 0


def selftest(dump: str | os.PathLike[str] = DEFAULT_DUMP) -> int:
    """Verify the emulator against the recorded dump without any hardware."""
    ecu = RecordedEcu.from_json(dump)
    emulator = Allied1FEmulator(ecu)
    checks: list[tuple[str, bool]] = []

    checks.append(("keyword", emulator.begin() == ecu.keyword))

    id_reply = b"".join(emulator.feed(b).reply for b in READ_ID_FRAME)
    checks.append(("read id", id_reply == ecu.id_block))
    checks.append(
        ("id decodes", decode_allied1f_id(id_reply).fiat_part_number == "46408349")
    )

    addr = 0x02
    read_frame = bytes((CMD_READ_BYTE, CMD_READ_BYTE ^ 0xFF, addr, addr ^ 0xFF))
    read_reply = b"".join(emulator.feed(b).reply for b in read_frame)
    value = ecu.registers[addr]
    checks.append(("read reg 0x02", read_reply == bytes((addr, addr ^ 0xFF, value, value ^ 0xFF))))

    echo = emulator.feed(0x00).echo
    checks.append(("echo", echo == b"\x00"))

    unknown = b"".join(emulator.feed(b).reply for b in (0x11, 0xEE, 0x22, 0xDD))
    checks.append(("unknown -> 05 FA", unknown == NAK))

    clear = b"".join(emulator.feed(b).reply for b in CLEAR_ERRORS_FRAME)
    checks.append(("clear -> 05 FA", clear == NAK))

    acking = Allied1FEmulator(ecu, ack_clear_errors=True)
    ack = b"".join(acking.feed(b).reply for b in CLEAR_ERRORS_FRAME)
    checks.append(("clear ack echoes request", ack == CLEAR_ERRORS_FRAME))

    for name, ok in checks:
        print(f"  {'OK  ' if ok else 'FAIL'} {name}")
    return 0 if all(ok for _, ok in checks) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="serve the recorded ECU on a serial port")
    p_serve.add_argument("--port", help="serial device (e.g. one end of a socat PTY)")
    p_serve.add_argument(
        "--pty",
        action="store_true",
        help="create a pseudo-terminal pair instead of using --port; "
        "the printed tester end is what the tool should open",
    )
    p_serve.add_argument("--dump", default=str(DEFAULT_DUMP), help="recorded response JSON")
    p_serve.add_argument("--log", default=str(_REPO_ROOT / "sessions"), help="log root directory")
    p_serve.add_argument("--baud", type=int, default=1200, help="port baud rate (unused on a PTY)")
    p_serve.add_argument(
        "--keyword-delay",
        type=float,
        default=DEFAULT_KEYWORD_DELAY_S,
        metavar="SECONDS",
        help="delay before the first ISO keyword; negative disables it",
    )
    p_serve.add_argument(
        "--keyword-interval",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="repeat the keyword every N seconds while the link is quiet (0 = send once)",
    )
    p_serve.add_argument(
        "--duration",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="stop after N seconds (0 = run until Ctrl+C)",
    )
    p_serve.add_argument("--no-echo", action="store_true", help="do not echo received bytes")
    p_serve.add_argument("--no-nak", action="store_true", help="do not answer unknown frames with 05 FA")
    p_serve.add_argument(
        "--lenient-reads",
        action="store_true",
        help="answer register reads even when the complement byte does not match",
    )
    p_serve.add_argument(
        "--ack-clear",
        action="store_true",
        help="EXPERIMENTAL: echo the clear-errors frame (04 FB 04 FB) back so the tool "
        "continues past it. The real ECU acknowledgement is unverified.",
    )

    p_self = sub.add_parser("selftest", help="verify the emulator against the dump")
    p_self.add_argument("--dump", default=str(DEFAULT_DUMP))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "selftest":
        return selftest(args.dump)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
