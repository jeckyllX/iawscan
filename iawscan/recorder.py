"""Session recording to session.json, events.jsonl, and data.csv (IAW Scan 3 format)."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .ecus.base import ECUProfile, format_codric, format_iso
from .models import ConnectionInfo


class SessionEventTypes:
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    COMM_LOST = "comm_lost"
    COMM_RESTORED = "comm_restored"
    FAULTS_READ = "faults_read"
    FAULTS_CHANGED = "faults_changed"
    CLEAR_CODES = "clear_codes"
    ACTUATOR_TEST = "actuator_test"
    ADJUSTMENT = "adjustment"
    DATA_STARTED = "data_started"
    DATA_STOPPED = "data_stopped"


def format_utc(dt: datetime | None = None) -> str:
    now = dt or datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _column_header(name: str, unit: str) -> str:
    label = f"{name} [{unit}]" if unit else name
    return label.replace(";", ",")


def _unique_directory(root: Path, ecu_id: str, started: datetime) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    slug = "".join(ch if ch.isalnum() else "_" for ch in ecu_id)
    local_ts = started.astimezone().strftime("%Y%m%d-%H%M%S")
    base = f"{local_ts}-{slug}"
    candidate = root / base
    idx = 2
    while candidate.exists():
        candidate = root / f"{base}-{idx}"
        idx += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


class SessionRecorder:
    """Records one ECU session into its own directory: session.json, events.jsonl, data.csv."""

    HEADER_FILE = "session.json"
    EVENTS_FILE = "events.jsonl"
    DATA_FILE = "data.csv"

    def __init__(
        self,
        root: str | os.PathLike[str],
        ecu: ECUProfile,
        info: ConnectionInfo,
        ecu_type_display: str,
        car_model: str,
        app_version: str = "",
    ):
        self._lock = threading.Lock()
        self._started_utc = datetime.now(timezone.utc)
        self._t0 = time.monotonic()
        self._seq = 0
        self._rows = 0
        self._closed = False
        self.is_recording_data = False

        self.directory = _unique_directory(Path(root), ecu.id, self._started_utc)
        self.id = self.directory.name
        self._columns = [
            {"name": p.name, "unit": p.unit}
            for p in ecu.parameters
        ]
        self._header: dict[str, Any] = {
            "format_version": 1,
            "app_version": app_version,
            "ecu_id": ecu.id,
            "ecu_type": ecu_type_display,
            "vehicle": car_model,
            "iso_code": format_iso(info.iso),
            "rep_code": format_codric(info.codric),
            "simulation": info.simulation,
            "port": None if info.simulation else info.port,
            "started_utc": format_utc(self._started_utc),
            "ended_utc": None,
            "duration_seconds": None,
            "data_rows": None,
            "columns": self._columns,
        }
        self._write_header()
        self._events_fp = open(self.directory / self.EVENTS_FILE, "a", encoding="utf-8")
        self._data_fp = None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    @property
    def data_rows(self) -> int:
        with self._lock:
            return self._rows

    def _write_header(self) -> None:
        target = self.directory / self.HEADER_FILE
        tmp = self.directory / f"{self.HEADER_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._header, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)

    def event(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._closed:
                return
            self._seq += 1
            record: dict[str, Any] = {
                "seq": self._seq,
                "t": round(self.elapsed, 3),
                "utc": format_utc(),
                "type": event_type,
            }
            if data is not None:
                record["data"] = data
            self._events_fp.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._events_fp.flush()

    def start_data(self) -> None:
        with self._lock:
            if self._closed or self.is_recording_data:
                return
            if self._data_fp is None:
                data_path = self.directory / self.DATA_FILE
                is_new = not data_path.exists()
                self._data_fp = open(data_path, "a", encoding="utf-8")
                if is_new:
                    headers = [_column_header(c["name"], c["unit"]) for c in self._columns]
                    self._data_fp.write("t_s;utc;" + ";".join(headers) + "\n")
                    self._data_fp.flush()
            self.is_recording_data = True
        self.event(SessionEventTypes.DATA_STARTED)

    def stop_data(self) -> None:
        with self._lock:
            if self._closed or not self.is_recording_data:
                return
            self.is_recording_data = False
        self.event(SessionEventTypes.DATA_STOPPED)
        self.sync()

    def record_row(self, values: Sequence[float | None]) -> None:
        with self._lock:
            if self._closed or not self.is_recording_data or self._data_fp is None:
                return
            cells = [f"{self.elapsed:.3f}", format_utc()]
            for v in values:
                cells.append("" if v is None else repr(v) if isinstance(v, float) and not v.is_integer() else str(int(v) if isinstance(v, float) and v.is_integer() else v))
            self._data_fp.write(";".join(cells) + "\n")
            self._rows += 1

    def sync(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._events_fp.flush()
                os.fsync(self._events_fp.fileno())
                if self._data_fp is not None:
                    self._data_fp.flush()
                    os.fsync(self._data_fp.fileno())
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._events_fp.flush()
                os.fsync(self._events_fp.fileno())
                if self._data_fp is not None:
                    self._data_fp.flush()
                    os.fsync(self._data_fp.fileno())
            except OSError:
                pass
            self._closed = True
            self.is_recording_data = False
            try:
                if self._data_fp is not None:
                    self._data_fp.close()
                    self._data_fp = None
                self._events_fp.close()
                self._header["ended_utc"] = format_utc()
                self._header["duration_seconds"] = round(self.elapsed, 3)
                self._header["data_rows"] = self._rows
                self._write_header()
            except OSError:
                pass

    def __enter__(self) -> "SessionRecorder":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
