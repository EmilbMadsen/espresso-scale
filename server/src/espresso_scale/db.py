"""SQLite storage. One row per shot; the raw curve is a JSON column next to the summary columns."""

from __future__ import annotations

import json
import re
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
    roaster               TEXT,
    coffee                TEXT,
    grind                 TEXT,               -- grinder setting as written, e.g. "8,3"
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
ANNOTATION_COLUMNS = ("dose_g", "roaster", "coffee", "grind", "notes")

SCHEMA_VERSION = 1
# Before version 1 the grind setting was written first in the notes: "Kværn 8,3. Sour".
_GRIND_IN_NOTES = re.compile(r"^\s*kværn(?:ing)?\s*:?\s*(\d+(?:[.,]\d+)?)\s*[.,;:-]?\s*", re.I)


def split_grind_from_notes(notes: str | None) -> tuple[str | None, str | None]:
    """("Kværn 8,2. Ikke bitter") -> ("8,2", "Ikke bitter"); notes without it are unchanged."""
    if not notes:
        return None, notes
    found = _GRIND_IN_NOTES.match(notes)
    if found is None:
        return None, notes
    rest = notes[found.end() :].strip()
    return found.group(1), rest or None


class Database:
    def __init__(self, path: Path | str) -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Bring an older shots.db up to SCHEMA_VERSION. A new database is already there."""
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(shots)")}
        self._conn.execute("BEGIN")
        for name in ("roaster", "coffee", "grind"):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE shots ADD COLUMN {name} TEXT")
        if "bean" in cols:  # one free-text field became roaster + coffee: keep it as the coffee
            self._conn.execute(
                "UPDATE shots SET coffee = bean WHERE coffee IS NULL AND bean IS NOT NULL"
            )
        for row in self._conn.execute(
            "SELECT id, notes FROM shots WHERE grind IS NULL AND notes IS NOT NULL"
        ).fetchall():
            grind, notes = split_grind_from_notes(row["notes"])
            if grind is not None:
                self._conn.execute(
                    "UPDATE shots SET grind = ?, notes = ? WHERE id = ?", (grind, notes, row["id"])
                )
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.execute("COMMIT")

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

    def annotation_hints(self, before_ms: int) -> dict[str, Any]:
        """What the notes form offers as "som sidst" for a shot started at before_ms.

        previous: the latest roaster, coffee and dose set on an earlier shot (each on its own).
        grind_by_coffee: the latest grind per coffee on earlier shots.
        roaster_by_coffee, roasters, coffees: for suggestions while typing (all shots).
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT started_at_ms, roaster, coffee, grind, dose_g FROM shots "
                "WHERE roaster IS NOT NULL OR coffee IS NOT NULL OR grind IS NOT NULL "
                "OR dose_g IS NOT NULL ORDER BY started_at_ms DESC LIMIT 2000"
            ).fetchall()
        previous: dict[str, Any] = {"roaster": None, "coffee": None, "dose_g": None}
        grind_by_coffee: dict[str, str] = {}
        roaster_by_coffee: dict[str, str] = {}
        roasters: list[str] = []
        coffees: list[str] = []
        for r in rows:  # newest first
            coffee, roaster = r["coffee"], r["roaster"]
            if coffee and roaster:
                roaster_by_coffee.setdefault(coffee, roaster)
            if roaster and roaster not in roasters:
                roasters.append(roaster)
            if coffee and coffee not in coffees:
                coffees.append(coffee)
            if r["started_at_ms"] >= before_ms:
                continue
            for name in previous:
                if previous[name] is None:
                    previous[name] = r[name]
            if coffee and r["grind"]:
                grind_by_coffee.setdefault(coffee, r["grind"])
        return {
            "previous": previous,
            "grind_by_coffee": grind_by_coffee,
            "roaster_by_coffee": roaster_by_coffee,
            "roasters": roasters,
            "coffees": coffees,
        }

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
