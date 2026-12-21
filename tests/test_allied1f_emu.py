"""Offline tests for the Allied Signal Airbag (1F) emulator (tools/allied1f_emu.py)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

import serial

from iawscan.allied1f import CMD_CLEAR_ERRORS, CMD_READ_BYTE, Allied1FClient

from tools.allied1f_emu import (
    CLEAR_ERRORS_FRAME,
    NAK,
    READ_ID_FRAME,
    Allied1FEmulator,
    FdChannel,
    PtyPair,
    RecordedEcu,
    WireLogger,
    serve,
)

# Synthetic Allied Signal Airbag (1F) register dump for offline tests.
# Uses non-personal project hardware identifiers (ISO keyword and Fiat P/N)
# with a synthetic date (01/01/1998) and synthetic serial (10203040).
def _build_synthetic_dump() -> dict[str, object]:
    id_bytes = bytes((0x01, 0x01, 0x98, 0x10, 0x20, 0x30, 0x40, 0x00, 0x46, 0x40, 0x83, 0x49))
    regs = bytearray(256)
    regs[0x01] = 0x00  # write protect
    regs[0x02] = 0x04  # driver side resistance out of tolerance
    regs[0x03] = 0x00  # defective index 1
    regs[0x09] = 0x01  # time elapsed 1
    regs[0x0B] = 0xFF  # pretensioner fault (not fitted)
    regs[0x10:0x1C] = id_bytes
    regs[0x20:0x2C] = id_bytes
    return {
        "iso": "55 A7 86 01 15 98",
        "id": id_bytes.hex(" ").upper(),
        "count": 256,
        "bytes": {f"{i:02X}": f"{b:02X}" for i, b in enumerate(regs)},
    }


def _load_synthetic_ecu() -> RecordedEcu:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "synthetic-allied1f-dump.json"
        path.write_text(json.dumps(_build_synthetic_dump()), encoding="utf-8")
        return RecordedEcu.from_json(path)


def _feed_all(emulator: Allied1FEmulator, frame: bytes) -> bytes:
    return b"".join(emulator.feed(byte).reply for byte in frame)


def _read_frame(addr: int) -> bytes:
    return bytes((CMD_READ_BYTE, CMD_READ_BYTE ^ 0xFF, addr, addr ^ 0xFF))


class RecordedEcuTests(unittest.TestCase):
    def test_from_json(self) -> None:
        ecu = _load_synthetic_ecu()
        self.assertEqual(ecu.keyword, bytes.fromhex("55 A7 86 01 15 98"))
        self.assertEqual(len(ecu.id_block), 12)
        self.assertEqual(len(ecu.registers), 256)
        self.assertEqual(ecu.registers[0x02], 0x04)

    def test_summary_decodes_identity(self) -> None:
        lines = _load_synthetic_ecu().summary_lines()
        self.assertTrue(any("46408349" in line for line in lines))


class EmulatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ecu = _load_synthetic_ecu()
        self.emulator = Allied1FEmulator(self.ecu)

    def test_keyword(self) -> None:
        self.assertEqual(self.emulator.begin(), self.ecu.keyword)

    def test_identify_reply(self) -> None:
        self.assertEqual(_feed_all(self.emulator, READ_ID_FRAME), self.ecu.id_block)
        self.assertTrue(self.emulator.saw_traffic)

    def test_register_read_reply(self) -> None:
        value = self.ecu.registers[0x02]
        expected = bytes((0x02, 0xFD, value, value ^ 0xFF))
        self.assertEqual(_feed_all(self.emulator, _read_frame(0x02)), expected)

    def test_echo_can_be_disabled(self) -> None:
        self.assertEqual(self.emulator.feed(0x00).echo, b"\x00")
        quiet = Allied1FEmulator(self.ecu, echo=False)
        self.assertEqual(quiet.feed(0x00).echo, b"")

    def test_unknown_frame_is_nak(self) -> None:
        self.assertEqual(_feed_all(self.emulator, bytes((0x11, 0xEE, 0x22, 0xDD))), NAK)
        self.assertEqual(len(self.emulator.unknown_frames), 1)

        lax = Allied1FEmulator(self.ecu, nak_unknown=False)
        self.assertEqual(_feed_all(lax, bytes((0x11, 0xEE, 0x22, 0xDD))), b"")

    def test_bad_complement_is_nak(self) -> None:
        bad = bytes((CMD_READ_BYTE, CMD_READ_BYTE ^ 0xFF, 0x02, 0x00))
        self.assertEqual(_feed_all(self.emulator, bad), NAK)

    def test_lenient_reads_answer_a_bad_complement(self) -> None:
        # Some diagnostic tools request register 0x1D with complement 0xF2 (correct is 0xE2).
        frame = bytes((CMD_READ_BYTE, CMD_READ_BYTE ^ 0xFF, 0x1D, 0xF2))
        self.assertEqual(_feed_all(self.emulator, frame), NAK)

        lenient = Allied1FEmulator(self.ecu, lenient_reads=True)
        value = self.ecu.registers[0x1D]
        expected = bytes((0x1D, 0x1D ^ 0xFF, value, value ^ 0xFF))
        self.assertEqual(_feed_all(lenient, frame), expected)

    def test_clear_errors_is_recorded_and_naked_by_default(self) -> None:
        # 4-byte clear-errors request observed on the emulator.
        self.assertEqual(CLEAR_ERRORS_FRAME, bytes((CMD_CLEAR_ERRORS, 0xFB, 0x04, 0xFB)))
        self.assertEqual(_feed_all(self.emulator, CLEAR_ERRORS_FRAME), NAK)
        self.assertEqual(self.emulator.clear_requests, [CLEAR_ERRORS_FRAME])
        # It is a clear request, not an unknown frame.
        self.assertEqual(self.emulator.unknown_frames, [])

    def test_experimental_clear_ack_echoes_the_request(self) -> None:
        acking = Allied1FEmulator(self.ecu, ack_clear_errors=True)
        self.assertEqual(_feed_all(acking, CLEAR_ERRORS_FRAME), CLEAR_ERRORS_FRAME)
        self.assertEqual(acking.clear_requests, [CLEAR_ERRORS_FRAME])


class PtyPairTests(unittest.TestCase):
    def test_slave_is_raw_so_writes_do_not_echo_back(self) -> None:
        pair = PtyPair()
        try:
            channel = pair.channel()
            channel.write(b"\x55\xa7\x86")
            # Raw mode means no echo: a write towards the tool must not reappear
            # on the emulator side (this is what previously produced garbage).
            self.assertEqual(channel.read_byte(0.2), b"")
        finally:
            pair.close()


class EmulatorPtyTests(unittest.TestCase):
    def test_end_to_end_with_client(self) -> None:
        ecu = _load_synthetic_ecu()
        emulator = Allied1FEmulator(ecu)
        master_fd, slave_fd = os.openpty()
        # Open the client end first so the tty is in raw mode before the emulator
        # writes the keyword; otherwise the line discipline mangles the bytes.
        ser = serial.Serial(port=os.ttyname(slave_fd), baudrate=1200, timeout=0.05)
        channel = FdChannel(master_fd)

        with tempfile.TemporaryDirectory() as tmp:
            logger = WireLogger(Path(tmp))
            thread = threading.Thread(
                target=serve,
                kwargs={
                    "channel": channel,
                    "emulator": emulator,
                    "logger": logger,
                    "keyword_delay": 0.0,
                    "duration": 3.0,
                },
                daemon=True,
            )
            thread.start()
            try:
                with Allied1FClient(ser=ser, skip_break=True, keyword_delay_s=0.0) as client:
                    keyword = client.connect(0x80)
                    self.assertEqual(keyword, tuple(ecu.keyword))
                    self.assertIsNotNone(client.ecu_id)
                    assert client.ecu_id is not None
                    self.assertEqual(client.ecu_id.fiat_part_number, "46408349")
                    self.assertEqual(client.read_byte(0x02), 0x04)
            finally:
                thread.join(timeout=5.0)
                logger.close()
                ser.close()

            self.assertTrue(logger.path.exists())
            self.assertGreater(logger.path.stat().st_size, 0)

        os.close(slave_fd)
        os.close(master_fd)


class _FakeChannel:
    def __init__(self, data: bytes = b"", *, always: bool = False) -> None:
        self.writes: list[bytes] = []
        self._data = bytearray(data)
        self._always = always

    def read_byte(self, timeout: float) -> bytes:
        if self._always:
            return b"\x11"
        if self._data:
            byte = bytes((self._data[0],))
            del self._data[0]
            return byte
        time.sleep(0.02)
        return b""

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    def discard_pending(self) -> None:
        pass


class KeywordEmissionTests(unittest.TestCase):
    def test_keyword_repeats_while_the_link_is_quiet(self) -> None:
        ecu = _load_synthetic_ecu()
        channel = _FakeChannel()
        serve(
            channel,
            Allied1FEmulator(ecu),
            None,
            keyword_delay=0.0,
            keyword_interval=0.2,
            duration=0.75,
        )
        keywords = [w for w in channel.writes if w == ecu.keyword]
        self.assertGreaterEqual(len(keywords), 2)

    def test_keyword_is_not_injected_while_the_tool_transmits(self) -> None:
        ecu = _load_synthetic_ecu()
        channel = _FakeChannel(always=True)
        serve(
            channel,
            Allied1FEmulator(ecu),
            None,
            keyword_delay=0.0,
            keyword_interval=0.1,
            duration=0.4,
        )
        # The link is never quiet for a full interval, so no keyword is injected
        # into the tool's stream.
        keywords = [w for w in channel.writes if w == ecu.keyword]
        self.assertEqual(len(keywords), 0)


if __name__ == "__main__":
    unittest.main()
