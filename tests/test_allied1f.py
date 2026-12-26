"""Offline unit and mock-serial tests for read-only Allied Signal Airbag (1F) support."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from iawscan.airbag import clear_airbag_faults
from iawscan.allied1f import (
    ALLIED1F_PROTOCOL_NAME,
    CLEAR_ERRORS_ACK,
    CLEAR_ERRORS_FRAME,
    CLEAR_ERRORS_REPLY_TIMEOUT_S,
    CMD_CLEAR_ERRORS,
    CMD_READ_BYTE,
    CMD_READ_ID,
    REG_AIRBAG_FAULT,
    REG_DEFECTIVE_INDEX_1,
    REG_KEY_ON_SINCE_FAILURE,
    REG_PRETENSIONER_FAULT,
    REG_TIME_ELAPSED_1,
    REG_WRITE_PROTECT,
    Allied1FClient,
    decode_allied1f_id,
    decode_trw2_fault,
    encode_complement_pair,
)
from iawscan.cli import main as cli_main
from iawscan.fiat9141 import Fiat9141Error

SAMPLE_KEYWORD = bytes((0x55, 0xA7, 0x86, 0x01, 0x15, 0x98))
SAMPLE_ID = bytes((0x01, 0x01, 0x98, 0x10, 0x20, 0x30, 0x40, 0x00, 0x46, 0x40, 0x83, 0x49))


class _FakeAllied1FSerial:
    """In-memory single-wire K-line stub for Allied Signal Airbag (1F)."""

    def __init__(self, memory: dict[int, int] | None = None, *, clear_reply: bytes | None = None) -> None:
        self.timeout = 0.05
        self._rx = bytearray(SAMPLE_KEYWORD)
        self._tx = bytearray()
        self._memory = memory or {}
        self._clear_reply = clear_reply
        self.sent_frames: list[bytes] = []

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
            self.sent_frames.append(frame)
            cmd, cmd_inv, arg, arg_inv = frame
            self._tx.clear()
            if cmd_inv == (cmd ^ 0xFF) and arg_inv == (arg ^ 0xFF):
                if cmd == CMD_READ_ID and arg == 0x0A:
                    self._rx.extend(SAMPLE_ID)
                elif cmd == CMD_READ_BYTE:
                    val = self._memory.get(arg, 0x00)
                    self._rx.extend((arg, arg ^ 0xFF, val, val ^ 0xFF))
                elif frame == CLEAR_ERRORS_FRAME and self._clear_reply is not None:
                    self._rx.extend(self._clear_reply)
        return len(data)


class Allied1FTests(unittest.TestCase):
    def test_encode_complement_pair_and_read_only_guardrail(self) -> None:
        self.assertEqual(encode_complement_pair(CMD_READ_ID, 0x0A), bytes((0x00, 0xFF, 0x0A, 0xF5)))
        self.assertEqual(encode_complement_pair(CMD_READ_BYTE, 0x10), bytes((0x03, 0xFC, 0x10, 0xEF)))
        for forbidden in (0x01, 0x02, 0x04, 0x05, 0x06, 0x1A, 0xFF):
            with self.assertRaises(ValueError):
                encode_complement_pair(forbidden, 0x00)

    def test_decode_allied1f_id(self) -> None:
        info = decode_allied1f_id(SAMPLE_ID)
        self.assertEqual(info.date, "01/01/1998")
        self.assertEqual(info.serial, "10203040")
        self.assertEqual(info.fiat_part_number, "46408349")
        with self.assertRaises(Fiat9141Error):
            decode_allied1f_id(b"\x01\x02")

    def test_client_connect_id_and_read_byte(self) -> None:
        wire: list[tuple[str, bytes, str]] = []
        ser = _FakeAllied1FSerial(memory={0x10: 0x01, 0x18: 0x46, 0xE1: 0xF8})
        with Allied1FClient(
            ser=ser,
            echo_kline=True,
            skip_break=True,
            keyword_delay_s=0.0,
            on_wire=lambda d, b, n: wire.append((d, b, n)),
        ) as client:
            kw = client.connect(0x80)
            self.assertEqual(kw, tuple(SAMPLE_KEYWORD))
            self.assertIsNotNone(client.ecu_id)
            assert client.ecu_id is not None
            self.assertEqual(client.ecu_id.fiat_part_number, "46408349")
            self.assertEqual(client.read_byte(0x10), 0x01)
            self.assertEqual(client.read_byte(0x18), 0x46)
            self.assertEqual(client.read_byte(0xE1), 0xF8)

        # Verify no ~K2 (0x79) keyword ACK was sent.
        tx_notes = [note for d, _, note in wire if d == "tx"]
        self.assertNotIn("iso_keyword_ack", tx_notes)
        self.assertEqual(ALLIED1F_PROTOCOL_NAME, "allied1f")

    def test_decode_trw2_fault_and_read_fault_report(self) -> None:
        self.assertEqual(decode_trw2_fault(0x00), "No error")
        self.assertEqual(decode_trw2_fault(0x04), "Driver side resistance out of tolerance")
        self.assertEqual(decode_trw2_fault(0xFF, allow_not_fitted=True), "No fault / not fitted")
        self.assertEqual(decode_trw2_fault(0x99), "Unknown fault code (0x99)")

        ser = _FakeAllied1FSerial(
            memory={
                REG_WRITE_PROTECT: 0x00,
                REG_AIRBAG_FAULT: 0x04,
                REG_DEFECTIVE_INDEX_1: 0x00,
                REG_KEY_ON_SINCE_FAILURE: 0x01,
                REG_TIME_ELAPSED_1: 0x08,
                REG_PRETENSIONER_FAULT: 0xFF,
            }
        )
        with Allied1FClient(
            ser=ser,
            echo_kline=True,
            skip_break=True,
            keyword_delay_s=0.0,
        ) as client:
            client.connect(0x80)
            report = client.read_fault_report()

        self.assertTrue(report.has_fault)
        self.assertEqual(report.airbag_fault_code, 0x04)
        self.assertEqual(report.airbag_fault_text, "Driver side resistance out of tolerance")
        self.assertEqual(report.pretensioner_fault_code, 0xFF)
        self.assertEqual(report.pretensioner_fault_text, "No fault / not fitted")
        self.assertEqual(report.key_on_since_failure, 1)
        self.assertEqual(report.time_elapsed_1, 0x08)
        self.assertEqual(report.write_protect, 0x00)
        as_dict = report.to_dict()
        self.assertEqual(as_dict["airbag_fault_code"], "0x04")
        self.assertEqual(as_dict["key_on_since_failure"], 1)
        self.assertTrue(as_dict["has_fault"])

    def test_clear_errors_requires_confirm_write_and_returns_raw_reply(self) -> None:
        self.assertEqual(CLEAR_ERRORS_FRAME, bytes((CMD_CLEAR_ERRORS, 0xFB, 0x04, 0xFB)))
        self.assertEqual(CLEAR_ERRORS_ACK, bytes((0x04, 0xFB, 0xFF, 0x00)))
        self.assertGreaterEqual(CLEAR_ERRORS_REPLY_TIMEOUT_S, 1.5)
        ser = _FakeAllied1FSerial(clear_reply=CLEAR_ERRORS_ACK)
        with Allied1FClient(
            ser=ser,
            echo_kline=True,
            skip_break=True,
            keyword_delay_s=0.0,
        ) as client:
            client.connect(0x80)
            with self.assertRaises(ValueError):
                client.clear_errors()
            self.assertNotIn(CLEAR_ERRORS_FRAME, ser.sent_frames)
            reply = client.clear_errors(confirm_write=True, reply_timeout_s=0.05, settle_s=0.0)
        self.assertEqual(reply, CLEAR_ERRORS_ACK)
        self.assertEqual(ser.sent_frames.count(CLEAR_ERRORS_FRAME), 1)

    def test_clear_airbag_faults_simulation_and_skip_when_clean(self) -> None:
        info, before, result = clear_airbag_faults(protocol="allied1f", simulate=True)
        self.assertEqual(info.protocol, ALLIED1F_PROTOCOL_NAME)
        self.assertEqual(before.airbag_fault_code, 0x04)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertTrue(result.cleared)
        self.assertEqual(result.tx_frame, CLEAR_ERRORS_FRAME)
        self.assertEqual(result.rx_reply, CLEAR_ERRORS_FRAME)
        self.assertEqual(result.after.airbag_fault_code, 0x00)

        _, clean_before, clean_result = clear_airbag_faults(
            protocol="allied1f",
            simulate=True,
            sim_initial_fault=0x00,
        )
        self.assertEqual(clean_before.airbag_fault_code, 0x00)
        self.assertIsNone(clean_result)

        with self.assertRaises(ValueError):
            clear_airbag_faults(protocol="fiat9141", simulate=True)
        with self.assertRaises(ValueError):
            clear_airbag_faults(protocol="allied1f", simulate=False, confirm_write=False)

    def test_cli_airbag_clear_sim_and_noninteractive_refusal(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["airbag", "clear", "--protocol", "allied1f", "--sim", "--yes", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["cleared"])
        self.assertEqual(data["tx_frame_hex"], "04 FB 04 FB")

        with patch("sys.stdin.isatty", return_value=False):
            refused = cli_main(["airbag", "clear", "--protocol", "allied1f"])
        self.assertEqual(refused, 2)


if __name__ == "__main__":
    unittest.main()
