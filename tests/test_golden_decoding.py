"""Golden tests verifying every parameter and fault formula against IAW Scan 3."""

from __future__ import annotations

import math
import unittest
from pathlib import Path

from iawscan.ecus import ECUS

GOLDEN_PATH = Path(__file__).resolve().parent.parent / "reference" / "iaw-scan-3" / "IES_3.Tests" / "Golden" / "decode.golden.txt"

PATTERNS = {
    "zero": lambda _i: 0x00,
    "one": lambda _i: 0x01,
    "mid": lambda _i: 0x80,
    "0x55": lambda _i: 0x55,
    "0xAA": lambda _i: 0xAA,
    "full": lambda _i: 0xFF,
    "ascending": lambda i: i & 0xFF,
    "descending": lambda i: (255 - i) & 0xFF,
    "mixed": lambda i: (i * 7 + 3) & 0xFF,
}


class GoldenDecodingTests(unittest.TestCase):
    def test_golden_file_exists(self) -> None:
        self.assertTrue(GOLDEN_PATH.is_file(), f"Missing golden file at {GOLDEN_PATH}")

    def test_all_ecus_and_patterns_match_golden(self) -> None:
        lines = [line.rstrip("\r\n") for line in GOLDEN_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 2745)

        seen_ecus: set[str] = set()
        raw_by_pattern = {
            name: {i: fill(i) for i in range(255)}
            for name, fill in PATTERNS.items()
        }

        for line_no, line in enumerate(lines, start=1):
            ecu_id, pat_name, kind, idx_s, expected = line.split("|")
            seen_ecus.add(ecu_id)
            idx = int(idx_s)
            ecu = ECUS[ecu_id]
            raw = raw_by_pattern[pat_name]

            if kind == "data":
                val = ecu.parameters[idx].decoder(raw)
                self.assertIsNotNone(val, f"Line {line_no}: {line}")
                self.assertTrue(
                    math.isclose(val, float(expected), rel_tol=1e-9, abs_tol=1e-9),
                    f"Line {line_no} ({line}): got {val!r}, expected {expected!r}",
                )
            elif kind == "engine":
                fault = ecu.decode_engine_errors(raw, include_inactive=True)[idx]
                got = f"{fault.active},{fault.verified},{fault.stored},{fault.cause}"
                self.assertEqual(got, expected, f"Line {line_no} ({line})")
            elif kind == "immo":
                fault = ecu.decode_immo_errors(raw, include_inactive=True)[idx]
                got = f"{fault.active},{fault.verified},{fault.stored},{fault.cause}"
                self.assertEqual(got, expected, f"Line {line_no} ({line})")
            else:
                self.fail(f"Unknown golden record kind {kind!r} at line {line_no}")

        self.assertEqual(seen_ecus, set(ECUS.keys()))


if __name__ == "__main__":
    unittest.main()
