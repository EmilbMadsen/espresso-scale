"""SQLite storage. One row per shot; the raw curve is a JSON column next to the summary columns."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS shots (
    id                    INTEGER PRIMARY KEY,
    device                TEXT    NOT NULL,
    started_at_ms         INTEGER NOT NULL,   -- epoch ms of the first sample (pre-roll)
    received_at_ms        INTEGER NOT NULL,
    firmware              TEXT,
    samples_json          TEXT    NOT NULL,   -- {"t_ms", "weight_g", "flow_gps"} arrays
    device_json           TEXT    NOT NULL,   -- detector + scale info as sent
    ended_by_step         INTEGER NOT NULL DEFAULT 0,
    -- metrics (recomputable from samples_json)
    baseline_g            REAL,
    yield_g               REAL,
    first_drops_ms        INTEGER,
    flow_end_ms           INTEGER,
    flow_duration_s       REAL,
    mean_flow_gps         REAL,
    main_flow_gps         REAL,
    peak_flow_gps         REAL,
    -- the matching La Marzocco shot
    machine_time_ms       INTEGER UNIQUE,     -- the machine's shot time (end of extraction)
    machine_extraction_s  REAL,
    machine_json          TEXT,
    pump_to_drops_s       REAL,               -- pump start -> first drops on the scale
    -- annotations
    dose_g                REAL,
    bean                  TEXT,
    notes                 TEXT,
    UNIQUE (device, started_at_ms)
);
CREATE INDEX IF NOT EXISTS shots_started ON shots (started_at_ms);
"""

METRIC_COLUMNS = (
    "baseline_g",
    "yield_g",
    "first_drops_ms",
    "flow_end_ms",
    "flow_duration_s",
    "mean_flow_gps",
    "main_flow_gps",
    "peak_flow_gps",
)
ANNOTATION_COLUMNS = ("dose_g", "bean", "notes")


class Database:
    def __init__(self, path: Path | str) -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def insert_shot(self, row: dict[str, Any]) -> tuple[int, bool]:
        """Insert a shot; returns (id, created). A re-sent shot returns the existing id."""
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO shots ({cols}) VALUES ({marks}) "
                "ON CONFLICT (device, started_at_ms) DO NOTHING RETURNING id",
                tuple(row.values()),
            )
            created = cur.fetchone()
            if created is not None:
                return int(created["id"]), True
            existing = self._conn.execute(
                "SELECT id FROM shots WHERE device = ? AND started_at_ms = ?",
                (row["device"], row["started_at_ms"]),
            ).fetchone()
            return int(existing["id"]), False

    def get(self, shot_id: int) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(
                "SELECT * FROM shots WHERE id = ?", (shot_id,)
            ).fetchone()
            return row

    def recent(self, limit: int, before_id: int | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if before_id is None:
                return self._conn.execute(
                    "SELECT * FROM shots ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return self._conn.execute(
                "SELECT * FROM shots WHERE id < ? ORDER BY id DESC LIMIT ?", (before_id, limit)
            ).fetchall()

    def unmatched_since(self, since_ms: int) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM shots WHERE machine_time_ms IS NULL AND started_at_ms >= ? "
                "ORDER BY started_at_ms",
                (since_ms,),
            ).fetchall()

    def matched_machine_times(self) -> set[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT machine_time_ms FROM shots WHERE machine_time_ms IS NOT NULL"
            ).fetchall()
            return {int(r[0]) for r in rows}

    def set_match(
        self, shot_id: int, machine: dict[str, Any], pump_to_drops_s: float | None
    ) -> bool:
        with self._lock:
            try:
                cur = self._conn.execute(
                    "UPDATE shots SET machine_time_ms = ?, machine_extraction_s = ?, "
                    "machine_json = ?, pump_to_drops_s = ? "
                    "WHERE id = ? AND machine_time_ms IS NULL",
                    (
                        int(machine["time"]),
                        machine.get("extractionSeconds"),
                        json.dumps(machine),
                        pump_to_drops_s,
                        shot_id,
                    ),
                )
            except sqlite3.IntegrityError:  # that machine shot is already taken
                return False
            return cur.rowcount == 1

    def delete_unmatched(self, shot_id: int) -> bool:
        """Delete a shot unless it is matched with a machine shot. True if it was deleted.

        One statement, so a match landing at the same moment wins and nothing half-happens.
        """
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM shots WHERE id = ? AND machine_time_ms IS NULL", (shot_id,)
            )
            return cur.rowcount == 1

    def annotate(self, shot_id: int, fields: dict[str, Any]) -> bool:
        if not fields:
            return self.get(shot_id) is not None
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE shots SET {sets} WHERE id = ?", (*fields.values(), shot_id)
            )
            return cur.rowcount == 1
