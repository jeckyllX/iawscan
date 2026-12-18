"""K-line protocol primitives for pre-EOBD Magneti Marelli / Weber-Marelli IAW ECUs.

Timings, baud rates, and byte sequences match the IAW Scan 2/3 implementation
(IES_3.Core / IES_3.Session).

Supported hardware: a dumb USB VAG-COM KKL 409.1 K-line cable plus a Fiat
3-pin -> OBD-II adapter with 12 V battery clips. An ELM327 cannot speak this
protocol.
"""

from __future__ import annotations

import errno
import glob
import os
import re
import threading
import time
from typing import Iterable

import serial

from .models import CableCheckResult, CableCondition, PortInfo, QueryResult

INIT_BAUD = 1200
COMM_BAUD = 7680
READ_TIMEOUT_MS = 300
ACTIVE_TIMEOUT_MS = 500
ISO_SYNC_TIMEOUT_S = 10.0
PASV_DELAY_S = 0.004
COMPAT_DELAY_S = 0.020

WAKEUP_BYTES = (0x0F, 0xAA, 0xCC)
CABLE_WAKE_BYTES = bytes((0x55, 0x2A, 0x33))
CABLE_DIAG_BYTES = bytes((0x55, 0x2A, 0x33, 0x4C, 0x0F, 0x70))
ISO_REQUESTS = tuple(range(0x2A, 0x30))
CODRIC_REQUESTS = tuple(range(0x17, 0x21))

_USB_CHIP_BY_VID_PID: dict[tuple[int, int], str] = {
    (0x1A86, 0x7523): "CH340",
    (0x1A86, 0x5523): "CH340",
    (0x0403, 0x6001): "FTDI",
    (0x0403, 0x6010): "FTDI",
    (0x0403, 0x6011): "FTDI",
    (0x0403, 0x6014): "FTDI",
    (0x0403, 0x6015): "FTDI",
    (0x10C4, 0xEA60): "CP210x",
    (0x10C4, 0xEA70): "CP210x",
    (0x067B, 0x2303): "PL2303",
    (0x067B, 0x23A3): "PL2303",
}

_CHIP_BY_LINUX_DRIVER: dict[str, str] = {
    "ch341": "CH340",
    "ftdi_sio": "FTDI",
    "cp210x": "CP210x",
    "pl2303": "PL2303",
}

_VID_PID_RE = re.compile(r"VID[:_]([0-9A-Fa-f]{4}).*PID[:_]([0-9A-Fa-f]{4})")


class IAWScanError(Exception):
    """Base error for this package."""


class PortError(IAWScanError):
    """The serial port could not be opened or configured."""


class CableNotAnsweringError(IAWScanError):
    """USB works, but the K-line side of the cable does not echo."""


class CommunicationLostError(IAWScanError):
    """The ECU stopped answering during a request sequence."""


class UnknownECUError(IAWScanError):
    """Auto-detection could not identify a supported ECU."""


def identify_usb_chip(
    vid: int | None = None,
    pid: int | None = None,
    driver: str | None = None,
    hwid: str = "",
) -> str:
    """Identify the USB-to-serial chip from VID/PID, Linux driver name, or HWID string."""
    if vid is not None and pid is not None:
        chip = _USB_CHIP_BY_VID_PID.get((vid, pid))
        if chip:
            return chip
    if driver:
        chip = _CHIP_BY_LINUX_DRIVER.get(driver)
        if chip:
            return chip
    if hwid:
        match = _VID_PID_RE.search(hwid)
        if match:
            chip = _USB_CHIP_BY_VID_PID.get((int(match.group(1), 16), int(match.group(2), 16)))
            if chip:
                return chip
    return ""


def _linux_driver_for_device(device: str, sys_class_tty: str = "/sys/class/tty") -> str:
    tty_name = os.path.basename(os.path.realpath(device))
    driver_link = os.path.join(sys_class_tty, tty_name, "device", "driver")
    try:
        target = os.path.realpath(driver_link)
    except OSError:
        return ""
    if not os.path.exists(driver_link):
        return ""
    return os.path.basename(target)


def _port_sort_key(device: str, is_usb: bool) -> tuple[int, int, int, str]:
    usb_rank = 0 if is_usb else 1
    if "ttyUSB" in device:
        kind_rank = 0
    elif "ttyACM" in device:
        kind_rank = 1
    else:
        kind_rank = 2
    return (usb_rank, kind_rank, len(device), device)


def find_ports() -> list[str]:
    """Return candidate USB serial ports, preferring stable /dev/serial/by-id paths."""
    found: list[str] = []
    seen: set[str] = set()

    for path in sorted(glob.glob("/dev/serial/by-id/*")):
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            found.append(path)

    for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*"):
        for path in sorted(glob.glob(pattern)):
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                found.append(path)

    return found


def describe_ports(sys_class_tty: str = "/sys/class/tty") -> list[PortInfo]:
    """Return detailed port info sorted with USB K-line adapters first."""
    by_id: dict[str, str] = {}
    for link in sorted(glob.glob("/dev/serial/by-id/*")):
        by_id[os.path.realpath(link)] = link

    candidates = {os.path.realpath(path) for path in find_ports()}
    rows: list[PortInfo] = []
    seen_devices: set[str] = set()

    try:
        from serial.tools import list_ports

        for info in list_ports.comports():
            real = os.path.realpath(info.device)
            hwid = info.hwid or ""
            is_usb = (
                real in candidates
                or info.device.startswith(("/dev/ttyUSB", "/dev/ttyACM"))
                or hwid.startswith("USB")
            )
            if not is_usb:
                continue
            driver = _linux_driver_for_device(info.device, sys_class_tty)
            chip = identify_usb_chip(info.vid, info.pid, driver, hwid)
            desc = info.description or chip or "USB serial port"
            if chip and chip.lower() not in desc.lower():
                desc = f"{desc} ({chip})"
            rows.append(
                PortInfo(
                    device=info.device,
                    by_id=by_id.get(real, ""),
                    chip=chip,
                    description=desc,
                    hwid=hwid,
                    is_usb_adapter=True,
                )
            )
            seen_devices.add(real)
    except Exception:
        pass

    for path in find_ports():
        real = os.path.realpath(path)
        if real in seen_devices:
            continue
        driver = _linux_driver_for_device(real, sys_class_tty)
        chip = identify_usb_chip(driver=driver)
        rows.append(
            PortInfo(
                device=real if real.startswith("/dev/") else path,
                by_id=by_id.get(real, ""),
                chip=chip,
                description=chip or "USB serial port",
                hwid="",
                is_usb_adapter=True,
            )
        )
        seen_devices.add(real)

    rows.sort(key=lambda r: _port_sort_key(r.device, r.is_usb_adapter))
    return rows


def resolve_port(requested: str | None = None) -> str:
    """Return the requested serial port, or auto-detect a single USB serial port."""
    if requested:
        return requested
    ports = find_ports()
    if not ports:
        raise PortError(
            "No USB serial cable found. Plug in the KKL cable and check it appears, "
            "or pass --port explicitly."
        )
    if len(ports) == 1:
        return ports[0]
    listing = "\n  ".join(ports)
    raise PortError("Multiple serial ports found:\n  " + listing + "\nChoose one with --port.")


def deassert_modem_lines(ser: serial.Serial) -> None:
    """Deassert DTR and RTS so KKL cables do not drive the L-line active.

    Pseudo-terminals reject modem-control ioctls; ignore EINVAL and ENOTTY.
    """
    for attr in ("dtr", "rts"):
        try:
            setattr(ser, attr, False)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTTY):
                raise


class KLineInterface:
    """Thin wrapper around pyserial for the KKL cable's serial port."""

    def __init__(self, port: str):
        self.port = port
        self.ser: serial.Serial | None = None

    def open(self) -> None:
        if self.ser is not None and self.ser.is_open:
            return
        try:
            self.ser = serial.Serial(
                port=self.port,
                baudrate=COMM_BAUD,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=READ_TIMEOUT_MS / 1000.0,
                write_timeout=1.0,
                xonxoff=False,
                rtscts=False,
                dsrdtr=False,
            )
            # Match IAW Scan serial settings: DTR and RTS off.
            deassert_modem_lines(self.ser)
        except serial.SerialException as exc:
            raise PortError(_port_error_message(self.port, exc)) from exc

    def close(self) -> None:
        if self.ser is not None:
            try:
                self.ser.close()
            finally:
                self.ser = None

    def __enter__(self) -> "KLineInterface":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def _port(self) -> serial.Serial:
        if self.ser is None or not self.ser.is_open:
            raise PortError("Serial port is not open")
        return self.ser

    @property
    def is_open(self) -> bool:
        return self.ser is not None and self.ser.is_open

    @property
    def baudrate(self) -> int:
        return int(self._port.baudrate)

    @baudrate.setter
    def baudrate(self, value: int) -> None:
        self._port.baudrate = value

    @property
    def in_waiting(self) -> int:
        return int(self._port.in_waiting)

    def set_timeout_ms(self, timeout_ms: int) -> None:
        self._port.timeout = timeout_ms / 1000.0

    def discard_input(self) -> None:
        self._port.reset_input_buffer()

    def write_byte(self, value: int) -> None:
        self._port.write(bytes((value & 0xFF,)))

    def read_byte(self) -> int:
        data = self._port.read(1)
        if len(data) != 1:
            raise TimeoutError("timed out waiting for a byte")
        return data[0]

    def query(self, request: int, timeout_ms: int | None = None) -> QueryResult:
        """Send one byte and read the K-line echo followed by the ECU reply."""
        if timeout_ms is not None:
            self.set_timeout_ms(timeout_ms)
        self.discard_input()
        try:
            self.write_byte(request)
        except (serial.SerialException, OSError):
            return QueryResult(False, None, None)

        echo: int | None = None
        try:
            echo = self.read_byte()
        except (TimeoutError, serial.SerialException, OSError):
            return QueryResult(False, None, None)

        try:
            response = self.read_byte()
        except (TimeoutError, serial.SerialException, OSError):
            return QueryResult(False, echo, None)

        return QueryResult(True, echo, response)

    def exchange(self, data: bytes, timeout_ms: int = READ_TIMEOUT_MS) -> CableCondition:
        """Send bytes one at a time and check that the K-line echoes each one."""
        self.set_timeout_ms(timeout_ms)
        echoed = 0
        wrong = 0

        for value in data:
            self.discard_input()
            try:
                self.write_byte(value)
                got = self.read_byte()
            except (TimeoutError, serial.SerialException, OSError):
                got = None

            if got is None:
                pass
            elif got == value:
                echoed += 1
            else:
                wrong += 1
            time.sleep(0.020)

        if echoed == len(data):
            return CableCondition.WORKING
        if echoed == 0 and wrong == 0:
            return CableCondition.NO_ECHO
        return CableCondition.GARBLED


def _port_error_message(port: str, exc: Exception) -> str:
    text = str(exc)
    if "Permission denied" in text or getattr(exc, "errno", None) == 13:
        return (
            f"Cannot open {port}: permission denied. "
            "Add your user to the dialout group and log out and back in:\n"
            '  sudo usermod -aG dialout "$USER"'
        )
    if "No such file" in text or getattr(exc, "errno", None) == 2:
        return f"Cannot open {port}: device does not exist. Is the KKL cable plugged in?"
    return f"Cannot open {port}: {text}"


def test_cable(port: str) -> CableCheckResult:
    """Test the cable with no car needed (12 V clips on the adapter are required)."""
    try:
        with KLineInterface(port) as iface:
            iface.baudrate = INIT_BAUD
            condition = iface.exchange(CABLE_WAKE_BYTES)
            if condition != CableCondition.WORKING:
                return CableCheckResult(condition)
            iface.baudrate = COMM_BAUD
            return CableCheckResult(iface.exchange(CABLE_DIAG_BYTES))
    except PortError as exc:
        return CableCheckResult(CableCondition.PORT_FAILED, str(exc))


def wait_for_iso_sync(
    iface: KLineInterface,
    wait_s: float = ISO_SYNC_TIMEOUT_S,
    stop_event: threading.Event | None = None,
) -> str | None:
    """Listen at 1200 baud for the unsolicited six-byte ISO code at ignition-on."""
    if wait_s <= 0:
        return None

    iface.set_timeout_ms(1200)
    iface.baudrate = INIT_BAUD
    deadline = time.monotonic() + wait_s
    iso = bytearray()
    sync = False

    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        if iface.in_waiting:
            b = iface._port.read(1)
            if not b:
                continue
            if b[0] == 0x55:
                sync = True
                iso.append(0x55)
                break
        else:
            time.sleep(0.015)

    if not sync:
        return None

    for _ in range(5):
        if stop_event is not None and stop_event.is_set():
            return None
        try:
            iso.append(iface.read_byte())
        except (TimeoutError, serial.SerialException, OSError):
            return None
    return bytes(iso).hex().upper()


def init_pasv_diag_default(iface: KLineInterface) -> None:
    """Send the 1200-baud wake-up sequence (0F AA CC) and switch to 7680 baud."""
    iface.baudrate = INIT_BAUD
    iface.write_byte(0x0F)
    time.sleep(0.110)
    iface.write_byte(0xAA)
    time.sleep(0.110)
    iface.write_byte(0xCC)
    time.sleep(0.150)
    iface.discard_input()
    iface.baudrate = COMM_BAUD


def read_iso_default(iface: KLineInterface) -> str | None:
    """Read the six-byte ISO code via requests 0x2A..0x2F."""
    out = bytearray()
    for index, request in enumerate(ISO_REQUESTS):
        time.sleep(0.005)
        result = iface.query(request)
        if not result.ok or result.response is None:
            return None
        if index == 0 and result.response != 0x55:
            # Same fallback as IAW Scan: a non-0x55 sync byte is probably IAW-16F.
            return "55D085??????"
        out.append(result.response)
    return bytes(out).hex().upper()


def read_codric_default(iface: KLineInterface) -> str | None:
    """Read the ten-byte CODRIC / spare-part code via requests 0x17..0x20."""
    chars: list[str] = []
    for request in CODRIC_REQUESTS:
        time.sleep(0.005)
        result = iface.query(request)
        if not result.ok or result.response is None:
            return None
        chars.append(chr(result.response))
    return "".join(chars)


def check_code(iface: KLineInterface) -> bool:
    """Return True if the ECU answers the FIAT CODE presence query (0x71)."""
    return iface.query(0x71).ok


def init_active_diag(iface: KLineInterface) -> bool:
    """Enter Active Diagnostic Mode (0xAA)."""
    if not iface.is_open:
        return False
    return iface.query(0xAA).ok


def exit_active_diag(iface: KLineInterface) -> bool:
    """Exit Active Diagnostic Mode (0xFF)."""
    if not iface.is_open:
        return False
    result = iface.query(0xFF)
    return result.ok and result.response == 0xFF


def poll_requests(
    iface: KLineInterface,
    requests: Iterable[int],
    delay_s: float = PASV_DELAY_S,
) -> tuple[dict[int, int], list[int]]:
    """Query each request byte in order, mirroring the passive-polling loop."""
    raw: dict[int, int] = {}
    missing: list[int] = []
    consecutive_failures = 0

    for request in requests:
        result: QueryResult = iface.query(request)
        if result.ok and result.response is not None:
            raw[request] = result.response
            consecutive_failures = 0
        else:
            missing.append(request)
            consecutive_failures += 1
            if consecutive_failures > 1:
                raise CommunicationLostError(
                    "No answer from the ECU for two consecutive requests. "
                    "Check ignition, battery voltage, and the diagnostic connection."
                )
        time.sleep(delay_s)

    return raw, missing
