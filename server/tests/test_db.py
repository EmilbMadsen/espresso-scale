from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from espresso_scale.db import Database, split_grind_from_notes


@pytest.mark.parametrize(
    ("notes", "grind", "rest"),
    [
        ("Kværn 8,3", "8,3", None),
        (
            "Kværn 8,2. Ikke bitter, mere fylde end de andre shots",
            "8,2",
            "Ikke bitter, mere fylde end de andre shots",
        ),
        ("kværn: 7.5 - alt for langsom", "7.5", "alt for langsom"),
        ("Saftig. Kværn 8 næste gang", None, "Saftig. Kværn 8 næste gang"),
        (None, None, None),
    ],
)
def test_split_grind_from_notes(notes: str | None, grind: str | None, rest: str | None) -> None:
    assert split_grind_from_notes(notes) == (grind, rest)


def test_migrates_bean_and_grind_from_an_old_database(tmp_path: Path) -> None:
    path = tmp_path / "shots.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE shots (id INTEGER PRIMARY KEY, device TEXT NOT NULL, "
        "started_at_ms INTEGER NOT NULL, received_at_ms INTEGER NOT NULL, firmware TEXT, "
        "samples_json TEXT NOT NULL, device_json TEXT NOT NULL, "
        "ended_by_step INTEGER NOT NULL DEFAULT 0, baseline_g REAL, yield_g REAL, "
        "first_drops_ms INTEGER, flow_end_ms INTEGER, flow_duration_s REAL, mean_flow_gps REAL, "
        "main_flow_gps REAL, peak_flow_gps REAL, machine_time_ms INTEGER UNIQUE, "
        "machine_extraction_s REAL, machine_json TEXT, pump_to_drops_s REAL, dose_g REAL, "
        "bean TEXT, notes TEXT, UNIQUE (device, started_at_ms))"
    )
    rows = [
        (1, "Bekele Honey", "Kværn 8,2. Ikke bitter"),
        (2, "Bekele Honey", "Kværn 8,3"),
        (3, None, "Bare en note"),
        (4, None, None),
    ]
    for shot_id, bean, notes in rows:
        old.execute(
            "INSERT INTO shots (id, device, started_at_ms, received_at_ms, samples_json, "
            "device_json, bean, notes) VALUES (?, 'd', ?, 0, '{}', '{}', ?, ?)",
            (shot_id, shot_id, bean, notes),
        )
    old.commit()
    old.close()

    for _ in range(2):  # opening it again changes nothing
        db = Database(path)
        got = [
            (r["coffee"], r["roaster"], r["grind"], r["notes"])
            for r in (db.get(i) for i in range(1, 5))
            if r is not None
        ]
        assert got == [
            ("Bekele Honey", None, "8,2", "Ikke bitter"),
            ("Bekele Honey", None, "8,3", None),
            (None, None, None, "Bare en note"),
            (None, None, None, None),
        ]
        db.close()
