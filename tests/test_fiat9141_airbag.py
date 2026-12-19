"""Unit, Linux PTY, and CLI tests for read-only FIAT-9141 / KWP-71 Airbag diagnostics."""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import tempfile
import threading
import tty
import unittest
from unittest.mock import MagicMock, patch

from iawscan.airbag import (
    AirbagRecorder,
    build_probe_plan,
    decode_id_strings,
    group_dtc_bytes,
    read_airbag_faults,
    read_airbag_info,
)
from iawscan.cli import main as cli_main
from iawscan.fiat9141 import (
    BLOCK_DISCONNECT,
    BLOCK_EMPTY_ACK,
    BLOCK_NACK,
    BLOCK_NOT_SUPPORTED,
    BLOCK_READ_DTCS,
    BLOCK_REQUEST_ID,
    FIAT9141_CONFIG,
    KWP71_CONFIG,
    BlockChecksumError,
    BlockExchangeClient,
    BlockNackError,
    BlockProtocolConfig,
    build_block,
    checksum8,
    encode_7o1,
    parse_block,
    slow_init_5baud,
)


def _ecu_frame(
    config: BlockProtocolConfig,
    title: int,
    payload: bytes = b"",
    seq: int = 1,
) -> bytes:
    seq_bytes = bytes((seq & 0xFF,)) if config.use_seq_num else b""
    length_byte = len(seq_bytes) + 1 + len(payload) + 1
    body = bytes((length_byte,)) + seq_bytes + bytes((title & 0xFF,)) + payload
    trailer = bytes((checksum8(body),)) if config.trailer == "checksum8" else b"\x03"
    return body + trailer


class _RecordingSerial:
    def __init__(self, fail_on_call: int | None = None) -> None:
        self._break_condition = False
        self.history: list[bool] = []
        self.reset_calls = 0
        self._fail_on_call = fail_on_call

    @property
    def break_condition(self) -> bool:
        return self._break_condition

    @break_condition.setter
    def break_condition(self, value: bool) -> None:
        self._break_condition = bool(value)
        self.history.append(self._break_condition)
        if self._fail_on_call is not None and len(self.history) == self._fail_on_call:
            raise RuntimeError("injected break error")

    def reset_input_buffer(self) -> None:
        self.reset_calls += 1


class _PTYBlockECU:
    """Fake FIAT-9141 or KWP-71 ECU running on the master end of a Linux PTY."""

    def __init__(
        self,
        config: BlockProtocolConfig,
        *,
        keyword: bytes,
        id_payloads: list[bytes],
        dtc_payloads: list[bytes],
        dtc_reply_title: int = 0xFC,
        nack_on_dtcs: int | None = None,
        silent: bool = False,
    ) -> None:
        self.config = config
        self.keyword = keyword
        self.id_payloads = list(id_payloads)
        self.dtc_payloads = list(dtc_payloads)
        self.dtc_reply_title = dtc_reply_title
        self.nack_on_dtcs = nack_on_dtcs
        self.silent = silent

        self.master_fd, self.slave_fd = os.openpty()
        tty.setraw(self.slave_fd)
        self.slave_name = os.ttyname(self.slave_fd)
        self.init_event = threading.Event()
        self.stop_event = threading.Event()
        self.disconnected = False
        self.error: Exception | None = None
        self._seq = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self.stop_event.set()
        self._thread.join(timeout=2.0)
        for fd in (self.master_fd, self.slave_fd):
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_byte(self, timeout_s: float = 1.5) -> int | None:
        rlist, _, _ = select.select([self.master_fd], [], [], timeout_s)
        if not rlist:
            return None
        data = os.read(self.master_fd, 1)
        if not data:
            return None
        # Single-wire K-line loopback echo back to tester.
        os.write(self.master_fd, data)
        return data[0]

    def _send_ecu_block(self, title: int, payload: bytes = b"") -> None:
        self._seq = (self._seq + 1) & 0xFF
        frame = _ecu_frame(self.config, title, payload, seq=self._seq)
        last_idx = len(frame) - 1
        for idx, b in enumerate(frame):
            os.write(self.master_fd, bytes((b,)))
            if self.config.echo_block_bytes and idx < last_idx:
                ack = self._read_byte(timeout_s=1.0)
                expected = (~b) & 0xFF
                if ack != expected:
                    raise AssertionError(
                        f"ECU expected inverse ACK 0x{expected:02X}, got {ack!r}"
                    )

    def _recv_tester_block(self) -> tuple[int, bytes]:
        first = self._read_byte(timeout_s=1.5)
        if first is None:
            raise TimeoutError("Timed out waiting for tester length byte")
        raw = bytearray((first,))
        if self.config.echo_block_bytes:
            os.write(self.master_fd, bytes(((~first) & 0xFF,)))
        for idx in range(1, first + 1):
            b = self._read_byte(timeout_s=1.0)
            if b is None:
                raise TimeoutError("Timed out waiting for tester block byte")
            raw.append(b)
            if self.config.echo_block_bytes and idx < first:
                os.write(self.master_fd, bytes(((~b) & 0xFF,)))
        blk = parse_block(self.config, bytes(raw))
        if blk.seq is not None:
            self._seq = blk.seq
        return blk.title, blk.payload

    def _run(self) -> None:
        try:
            # Wait until the client has opened the PTY and started slow-init.
            if not self.init_event.wait(timeout=2.0):
                raise TimeoutError("Timed out waiting for client slow-init trigger")
            os.write(self.master_fd, self.keyword)

            expected_ack = (~self.keyword[self.config.iso_echo_index]) & 0xFF
            ack = self._read_byte(timeout_s=1.5)
            if ack != expected_ack:
                raise AssertionError(f"Expected keyword ACK 0x{expected_ack:02X}, got {ack!r}")

            if self.silent:
                self._run_silent()
                return

            for payload in self.id_payloads:
                self._send_ecu_block(0xF6, payload)
                title, _ = self._recv_tester_block()
                if title != BLOCK_EMPTY_ACK:
                    raise AssertionError(f"Expected Empty ACK during ID phase, got 0x{title:02X}")

            self._send_ecu_block(BLOCK_EMPTY_ACK)

            while not self.stop_event.is_set():
                try:
                    title, _ = self._recv_tester_block()
                except TimeoutError:
                    continue
                if title == BLOCK_DISCONNECT:
                    self.disconnected = True
                    return
                if title == BLOCK_EMPTY_ACK:
                    self._send_ecu_block(BLOCK_EMPTY_ACK)
                elif title == BLOCK_READ_DTCS:
                    if self.nack_on_dtcs is not None:
                        self._send_ecu_block(self.nack_on_dtcs)
                        continue
                    for dtc_payload in self.dtc_payloads:
                        self._send_ecu_block(self.dtc_reply_title, dtc_payload)
                        ack_title, _ = self._recv_tester_block()
                        if ack_title != BLOCK_EMPTY_ACK:
                            raise AssertionError(
                                f"Expected Empty ACK during DTC phase, got 0x{ack_title:02X}"
                            )
                    self._send_ecu_block(BLOCK_EMPTY_ACK)
                else:
                    self._send_ecu_block(BLOCK_NOT_SUPPORTED)
        except Exception as exc:  # pragma: no cover - surfaced in test assertion
            self.error = exc

    def _run_silent(self) -> None:
        """Silent-unit behaviour: reply only to explicit tester requests.

        Mirrors the publicly documented MY97 airbag exchange: the ECU sends
        nothing on its own after the keyword ACK; it answers RequestID with
        InfoString blocks and ReadTroubleCodes with BinaryData blocks (an
        empty BinaryData block when no events are stored), and it never sends
        a trailing Empty ACK terminator.
        """
        while not self.stop_event.is_set():
            try:
                title, _payload = self._recv_tester_block()
            except TimeoutError:
                continue
            if title == BLOCK_DISCONNECT:
                self.disconnected = True
                return
            if title == BLOCK_EMPTY_ACK:
                continue
            if title == BLOCK_REQUEST_ID:
                for payload in self.id_payloads:
                    self._send_ecu_block(0xF6, payload)
                    ack_title, _ = self._recv_tester_block()
                    if ack_title != BLOCK_EMPTY_ACK:
                        raise AssertionError(
                            f"Expected Empty ACK after ID block, got 0x{ack_title:02X}"
                        )
                continue
            if title == BLOCK_READ_DTCS:
                if self.nack_on_dtcs is not None:
                    self._send_ecu_block(self.nack_on_dtcs)
                    continue
                payloads = self.dtc_payloads or [b""]
                for dtc_payload in payloads:
                    self._send_ecu_block(self.dtc_reply_title, dtc_payload)
                    ack_title, _ = self._recv_tester_block()
                    if ack_title != BLOCK_EMPTY_ACK:
                        raise AssertionError(
                            f"Expected Empty ACK after DTC block, got 0x{ack_title:02X}"
                        )
                continue


class Fiat9141UnitTests(unittest.TestCase):
    def test_encode_7o1_odd_parity(self) -> None:
        self.assertEqual(encode_7o1(0x00), 0x80)
        self.assertEqual(encode_7o1(0x01), 0x01)
        self.assertEqual(encode_7o1(0x03), 0x83)
        self.assertEqual(encode_7o1(0x10), 0x10)
        self.assertEqual(encode_7o1(0x7F), 0x7F)
        with self.assertRaises(ValueError):
            encode_7o1(-1)
        with self.assertRaises(ValueError):
            encode_7o1(0x80)

    def test_slow_init_5baud_bit_pattern(self) -> None:
        # Wire byte 0x80 = 0b10000000 -> bits LSB-first: seven 0s then one 1.
        # Frame bits: start(0) + 0,0,0,0,0,0,0,1 + stop(1).
        # break_condition=True means logic 0 (LOW); False means logic 1 (HIGH).
        ser = _RecordingSerial()
        slow_init_5baud(ser, 0x80, bit_time_s=0.002, idle_settle_s=0.0)
        # First entry is idle settle False, then 10 frame bits, then finally False.
        self.assertEqual(ser.history[0], False)
        frame_breaks = ser.history[1:11]
        self.assertEqual(
            frame_breaks,
            [True, True, True, True, True, True, True, True, False, False],
        )
        self.assertFalse(ser.break_condition)
        self.assertEqual(ser.reset_calls, 1)

        # Wire byte 0x00 -> start(0) + eight 0s + stop(1).
        ser0 = _RecordingSerial()
        slow_init_5baud(ser0, 0x00, bit_time_s=0.002, idle_settle_s=0.0)
        self.assertEqual(
            ser0.history[1:11],
            [True, True, True, True, True, True, True, True, True, False],
        )
        self.assertFalse(ser0.break_condition)

    def test_slow_init_clears_break_on_error(self) -> None:
        ser = _RecordingSerial(fail_on_call=3)
        with self.assertRaises(RuntimeError):
            slow_init_5baud(ser, 0x80, bit_time_s=0.001, idle_settle_s=0.0)
        self.assertFalse(ser.break_condition)

    def test_build_and_parse_fiat9141_and_kwp71_blocks(self) -> None:
        fiat_frame = build_block(FIAT9141_CONFIG, BLOCK_READ_DTCS)
        self.assertEqual(fiat_frame, bytes((0x02, 0x07, 0x09)))
        parsed = parse_block(FIAT9141_CONFIG, fiat_frame)
        self.assertEqual(parsed.title, BLOCK_READ_DTCS)
        self.assertEqual(parsed.payload, b"")
        self.assertIsNone(parsed.seq)

        with self.assertRaises(BlockChecksumError):
            parse_block(FIAT9141_CONFIG, bytes((0x02, 0x07, 0x00)))

        kwp_frame = build_block(KWP71_CONFIG, BLOCK_REQUEST_ID, seq=5)
        self.assertEqual(kwp_frame, bytes((0x03, 0x05, 0x00, 0x03)))
        parsed_kwp = parse_block(KWP71_CONFIG, kwp_frame)
        self.assertEqual(parsed_kwp.seq, 5)
        self.assertEqual(parsed_kwp.title, BLOCK_REQUEST_ID)

        with self.assertRaises(BlockChecksumError):
            parse_block(KWP71_CONFIG, bytes((0x03, 0x05, 0x00, 0xFF)))

    def test_read_only_guardrail_rejects_write_and_actuator_titles(self) -> None:
        forbidden = (
            0x02,  # WriteRAM
            0x04,  # ActivateActuator
            0x05,  # EraseTroubleCodes
            0x1A,  # WriteEEPROM
        )
        for title in forbidden:
            with self.subTest(title=hex(title)):
                with self.assertRaises(ValueError):
                    build_block(FIAT9141_CONFIG, title)
                with self.assertRaises(ValueError):
                    build_block(KWP71_CONFIG, title, seq=1)

    def test_group_dtc_bytes_and_decode_id_strings(self) -> None:
        self.assertEqual(group_dtc_bytes(b""), ())
        groups = group_dtc_bytes(bytes(range(1, 13)))
        self.assertEqual(len(groups), 3)
        self.assertEqual(len(groups[0].raw), 5)
        self.assertEqual(len(groups[1].raw), 5)
        self.assertEqual(len(groups[2].raw), 2)
        self.assertEqual(groups[0].hex, "01 02 03 04 05")

        decoded = decode_id_strings([b"46409123  \x00", b"\x00\x01", b"ALLIED  C166"])
        self.assertEqual(decoded, ("46409123", "ALLIED C166"))

    def test_build_probe_plan(self) -> None:
        auto_plan = build_probe_plan("auto")
        self.assertEqual(auto_plan[0], (FIAT9141_CONFIG, 4800, 0x80))
        self.assertEqual(auto_plan[1], (FIAT9141_CONFIG, 1200, 0x80))
        self.assertEqual(auto_plan[2], (FIAT9141_CONFIG, 4800, 0x00))

        explicit = build_probe_plan("fiat9141", baud=4800, addr=0x80)
        self.assertEqual(explicit, [(FIAT9141_CONFIG, 4800, 0x80)])

        with self.assertRaises(ValueError):
            build_probe_plan("unknown_proto")


class Fiat9141PTYTests(unittest.TestCase):
    def test_fiat9141_pty_info_and_faults_and_recording(self) -> None:
        ecu = _PTYBlockECU(
            FIAT9141_CONFIG,
            keyword=bytes((0x55, 0x8F, 0xC6, 0x01, 0x02, 0x03)),
            id_payloads=[b"46409123  ", b"ALLIED C166"],
            dtc_payloads=[
                bytes((0x01, 0x0F, 0x44, 0x00, 0x01)),
                bytes((0x02, 0x09, 0x20, 0x00, 0x03)),
            ],
        )
        ecu.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                with AirbagRecorder(
                    tmpdir,
                    protocol_request="fiat9141",
                    simulation=False,
                    port=ecu.slave_name,
                ) as recorder:
                    def _on_wire(direction: str, data: bytes, note: str) -> None:
                        recorder.record_wire(direction, data, note)
                        if direction == "meta" and note.startswith("slow_init"):
                            ecu.init_event.set()

                    with BlockExchangeClient(
                        port=ecu.slave_name,
                        config=FIAT9141_CONFIG,
                        baud=4800,
                        echo_kline=True,
                        skip_break=True,
                        inter_byte_delay_s=0.0,
                        on_wire=_on_wire,
                    ) as client:
                        kw = client.connect(0x80)
                        self.assertEqual(kw, (0x55, 0x8F, 0xC6, 0x01, 0x02, 0x03))
                        self.assertEqual(decode_id_strings(client.id_blocks), ("46409123", "ALLIED C166"))

                        # Confirm write/erase opcode is rejected even on an active session.
                        with self.assertRaises(ValueError):
                            client.send_block(0x05)

                        payload, blocks = client.read_trouble_codes()
                        self.assertEqual(len(blocks), 2)
                        groups = group_dtc_bytes(payload)
                        self.assertEqual(len(groups), 2)
                        self.assertEqual(groups[0].hex, "01 0F 44 00 01")
                        self.assertEqual(groups[1].hex, "02 09 20 00 03")
                        recorder.set_result({"groups": [g.to_dict() for g in groups]})

                session_json = json.loads((recorder.directory / "session.json").read_text("utf-8"))
                self.assertEqual(session_json["mode"], "airbag_read_only")
                self.assertEqual(len(session_json["result"]["groups"]), 2)
                wire_lines = (recorder.directory / "wire.jsonl").read_text("utf-8").strip().splitlines()
                self.assertGreaterEqual(len(wire_lines), 6)
        finally:
            ecu.close()

        self.assertIsNone(ecu.error)
        self.assertTrue(ecu.disconnected)

    def test_kwp71_pty_sequence_and_inverse_ack(self) -> None:
        ecu = _PTYBlockECU(
            KWP71_CONFIG,
            keyword=bytes((0x55, 0x01, 0x8A)),
            id_payloads=[b"MY97 KWP71"],
            dtc_payloads=[bytes((0x11, 0x22, 0x33, 0x44, 0x55))],
        )
        ecu.start()
        try:
            def _trigger(direction: str, _data: bytes, note: str) -> None:
                if direction == "meta" and note.startswith("slow_init"):
                    ecu.init_event.set()

            with BlockExchangeClient(
                port=ecu.slave_name,
                config=KWP71_CONFIG,
                baud=4800,
                echo_kline=True,
                skip_break=True,
                inter_byte_delay_s=0.0,
                on_wire=_trigger,
            ) as client:
                kw = client.connect(0x80)
                self.assertEqual(kw, (0x55, 0x01, 0x8A))
                self.assertEqual(decode_id_strings(client.id_blocks), ("MY97 KWP71",))
                payload, blocks = client.read_trouble_codes()
                self.assertEqual(len(blocks), 1)
                self.assertEqual(payload, bytes((0x11, 0x22, 0x33, 0x44, 0x55)))
        finally:
            ecu.close()

        self.assertIsNone(ecu.error)
        self.assertTrue(ecu.disconnected)

    def test_fiat9141_pty_nack_raises_block_nack_error(self) -> None:
        ecu = _PTYBlockECU(
            FIAT9141_CONFIG,
            keyword=bytes((0x55, 0x8F, 0xC6, 0x01, 0x02, 0x03)),
            id_payloads=[b"46409123"],
            dtc_payloads=[],
            nack_on_dtcs=BLOCK_NACK,
        )
        ecu.start()
        try:
            def _trigger_nack(direction: str, _data: bytes, note: str) -> None:
                if direction == "meta" and note.startswith("slow_init"):
                    ecu.init_event.set()

            with BlockExchangeClient(
                port=ecu.slave_name,
                config=FIAT9141_CONFIG,
                baud=4800,
                echo_kline=True,
                skip_break=True,
                inter_byte_delay_s=0.0,
                on_wire=_trigger_nack,
            ) as client:
                client.connect(0x80)
                with self.assertRaises(BlockNackError) as ctx:
                    client.read_trouble_codes()
                self.assertEqual(ctx.exception.title, BLOCK_NACK)
        finally:
            ecu.close()

        self.assertIsNone(ecu.error)


class Fiat9141SilentECUTests(unittest.TestCase):
    """Silent units that never send unsolicited blocks (Allied MY97 style)."""

    def test_fiat9141_pty_silent_ecu_request_id_and_faults(self) -> None:
        ecu = _PTYBlockECU(
            FIAT9141_CONFIG,
            keyword=bytes((0x55, 0xA7, 0x86, 0x01, 0x15, 0x98)),
            id_payloads=[b"ALLIED MY97"],
            dtc_payloads=[bytes((0x0B, 0x47, 0x00, 0x3A, 0xDC))],
            silent=True,
        )
        ecu.start()
        try:
            def _trigger(direction: str, _data: bytes, note: str) -> None:
                if direction == "meta" and note.startswith("slow_init"):
                    ecu.init_event.set()

            with BlockExchangeClient(
                port=ecu.slave_name,
                config=FIAT9141_CONFIG,
                baud=1200,
                echo_kline=True,
                skip_break=True,
                inter_byte_delay_s=0.0,
                on_wire=_trigger,
            ) as client:
                kw = client.connect(0x80)
                self.assertEqual(kw, (0x55, 0xA7, 0x86, 0x01, 0x15, 0x98))
                self.assertTrue(client.is_connected)
                self.assertEqual(decode_id_strings(client.id_blocks), ("ALLIED MY97",))

                payload, blocks = client.read_trouble_codes()
                self.assertEqual(len(blocks), 1)
                self.assertEqual(blocks[0].title, 0xFC)
                groups = group_dtc_bytes(payload)
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0].hex, "0B 47 00 3A DC")
        finally:
            ecu.close()

        self.assertIsNone(ecu.error)
        self.assertTrue(ecu.disconnected)

    def test_fiat9141_pty_silent_ecu_no_faults(self) -> None:
        ecu = _PTYBlockECU(
            FIAT9141_CONFIG,
            keyword=bytes((0x55, 0xA7, 0x86, 0x01, 0x15, 0x98)),
            id_payloads=[],
            dtc_payloads=[],
            silent=True,
        )
        ecu.start()
        try:
            def _trigger(direction: str, _data: bytes, note: str) -> None:
                if direction == "meta" and note.startswith("slow_init"):
                    ecu.init_event.set()

            with BlockExchangeClient(
                port=ecu.slave_name,
                config=FIAT9141_CONFIG,
                baud=1200,
                echo_kline=True,
                skip_break=True,
                inter_byte_delay_s=0.0,
                on_wire=_trigger,
            ) as client:
                client.connect(0x80)
                payload, blocks = client.read_trouble_codes()
                # No events stored: the unit replies with an empty BinaryData block.
                self.assertEqual(payload, b"")
                self.assertEqual(len(blocks), 1)
                self.assertEqual(blocks[0].title, 0xFC)
                self.assertEqual(group_dtc_bytes(payload), ())
        finally:
            ecu.close()

        self.assertIsNone(ecu.error)
        self.assertTrue(ecu.disconnected)


class AirbagSimAndCLITests(unittest.TestCase):
    def test_read_airbag_info_and_faults_simulation(self) -> None:
        info = read_airbag_info(simulate=True)
        self.assertTrue(info.simulation)
        self.assertEqual(info.protocol, "fiat9141")
        self.assertIn("46409123", info.id_strings)

        report_kwp = read_airbag_faults(protocol="kwp71", simulate=True)
        self.assertEqual(report_kwp.info.protocol, "kwp71")
        self.assertEqual(len(report_kwp.groups), 1)

    def test_cli_airbag_info_and_faults_json_and_record(self) -> None:
        out_info = io.StringIO()
        with contextlib.redirect_stdout(out_info):
            rc = cli_main(["airbag", "info", "--sim", "--json"])
        self.assertEqual(rc, 0)
        parsed_info = json.loads(out_info.getvalue())
        self.assertEqual(parsed_info["protocol"], "fiat9141")
        self.assertEqual(parsed_info["wire_byte"], "0x80")
        self.assertTrue(parsed_info["simulation"])

        with tempfile.TemporaryDirectory() as tmpdir:
            out_faults = io.StringIO()
            with contextlib.redirect_stdout(out_faults):
                rc = cli_main(["airbag", "faults", "--sim", "--record", tmpdir, "--json"])
            self.assertEqual(rc, 0)
            parsed_faults = json.loads(out_faults.getvalue())
            self.assertEqual(parsed_faults["fault_count_estimate"], 1)
            self.assertEqual(parsed_faults["groups"][0]["raw_hex"], "01 0F 44 00 01")
            self.assertIsNotNone(parsed_faults["info"]["session_dir"])

            dirs = list(os.scandir(tmpdir))
            self.assertEqual(len(dirs), 1)
            session_dir = dirs[0].path
            self.assertEqual(parsed_faults["info"]["session_dir"], session_dir)
            self.assertTrue(os.path.exists(os.path.join(session_dir, "session.json")))
            self.assertTrue(os.path.exists(os.path.join(session_dir, "wire.jsonl")))

            out_text_rec = io.StringIO()
            with contextlib.redirect_stdout(out_text_rec):
                rc = cli_main(["airbag", "info", "--sim", "--record", tmpdir])
            self.assertEqual(rc, 0)
            self.assertIn("Recording to:", out_text_rec.getvalue())

    def test_open_port_deasserts_dtr_and_rts(self) -> None:
        fake_ser = MagicMock()
        fake_ser.dtr = True
        fake_ser.rts = True
        with patch("iawscan.fiat9141.serial.Serial", return_value=fake_ser):
            client = BlockExchangeClient(port="/dev/ttyUSB0", config=FIAT9141_CONFIG)
            client._open_port()
        self.assertFalse(fake_ser.dtr)
        self.assertFalse(fake_ser.rts)

    def test_auto_probe_continues_after_checksum_error(self) -> None:
        attempts: list[tuple[str, int, int]] = []

        def _fake_connect(self: BlockExchangeClient, wire_byte: int, **_kw) -> tuple[int, ...]:
            attempts.append((self.config.name, self.baud, wire_byte))
            if len(attempts) == 1:
                raise BlockChecksumError("wrong protocol framing on first probe")
            self._connected = True
            return (0x55, 0x8F, 0xC6, 0x01, 0x02, 0x03)[: self.config.iso_keyword_len]

        with patch("iawscan.airbag.resolve_port", return_value="/dev/ttyUSB0"), patch.object(
            BlockExchangeClient, "connect", _fake_connect
        ), patch.object(BlockExchangeClient, "disconnect", return_value=None):
            info = read_airbag_info(protocol="auto", wait_between_probes=False)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(info.protocol, "fiat9141")
        self.assertEqual(info.baud, 1200)
        self.assertEqual(info.wire_byte, 0x80)

        out_text = io.StringIO()
        with contextlib.redirect_stdout(out_text):
            rc = cli_main(["airbag", "faults", "--sim"])
        self.assertEqual(rc, 0)
        self.assertIn("FIAT9141 @ 4800 baud", out_text.getvalue())
        self.assertIn("01 0F 44 00 01", out_text.getvalue())


if __name__ == "__main__":
    unittest.main()
