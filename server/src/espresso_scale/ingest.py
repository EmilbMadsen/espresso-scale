"""Validating and storing a shot uploaded by the AtomS3 bridge."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, model_validator

from . import metrics
from .db import Database

MAX_BODY_BYTES = 1_000_000
MAX_SAMPLES = 10_000
EARLIEST_SHOT_MS = 1_704_067_200_000  # 2024-01-01


class Samples(BaseModel):
    t_ms: list[int]
    weight_g: list[float]
    flow_gps: list[float]

    @model_validator(mode="after")
    def _consistent(self) -> Samples:
        n = len(self.t_ms)
        if not 10 <= n <= MAX_SAMPLES:
            raise ValueError(f"need 10..{MAX_SAMPLES} samples, got {n}")
        if len(self.weight_g) != n or len(self.flow_gps) != n:
            raise ValueError("t_ms, weight_g and flow_gps must have the same length")
        if self.t_ms[0] < 0 or any(b < a for a, b in zip(self.t_ms, self.t_ms[1:], strict=False)):
            raise ValueError("t_ms must be non-negative and non-decreasing")
        return self


class DetectorInfo(BaseModel):
    flow_start_ms: int | None = None
    flow_end_ms: int | None = None
    baseline_g: float | None = None
    yield_g: float | None = None
    ended_by_step: bool = False


class ShotUpload(BaseModel):
    device: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    fw: str | None = Field(default=None, max_length=32)
    started_at_ms: int
    detector: DetectorInfo = Field(default_factory=DetectorInfo)
    scale: dict[str, Any] = Field(default_factory=dict)  # battery_pct, rssi (BLE, dBm)
    bridge: dict[str, Any] = Field(default_factory=dict)  # wifi_rssi, uptime_s, free_heap, ...
    samples: Samples

    @model_validator(mode="after")
    def _plausible_time(self) -> ShotUpload:
        now_ms = int(time.time() * 1000)
        if not EARLIEST_SHOT_MS <= self.started_at_ms <= now_ms + 3600_000:
            raise ValueError("started_at_ms is not a plausible epoch time in ms")
        return self


def health_summary(upload: ShotUpload) -> str:
    """The bridge's health for the log: "battery 80 %, scale -61 dBm, Wi-Fi -55 dBm"."""

    def number(source: dict[str, Any], key: str) -> int | None:
        value = source.get(key)
        # 0 means "not known" (not connected) in what the firmware sends.
        if isinstance(value, bool) or not isinstance(value, int | float) or value == 0:
            return None
        return round(value)

    parts = []
    for label, value, suffix in (
        ("battery", number(upload.scale, "battery_pct"), " %"),
        ("scale", number(upload.scale, "rssi"), " dBm"),
        ("Wi-Fi", number(upload.bridge, "wifi_rssi"), " dBm"),
        ("up", number(upload.bridge, "uptime_s"), " s"),
    ):
        if value is not None:
            parts.append(f"{label} {value}{suffix}")
    return ", ".join(parts) or "no health data"


@dataclass(frozen=True)
class Stored:
    shot_id: int
    created: bool
    yield_g: float


def store_upload(db: Database, upload: ShotUpload) -> Stored:
    s = upload.samples
    m = metrics.compute(
        s.t_ms,
        s.weight_g,
        ended_by_step=upload.detector.ended_by_step,
        flow_end_hint_ms=upload.detector.flow_end_ms,
    )
    row = {
        "device": upload.device,
        "started_at_ms": upload.started_at_ms,
        "received_at_ms": int(time.time() * 1000),
        "firmware": upload.fw,
        "samples_json": s.model_dump_json(),
        "device_json": json.dumps(
            {
                "detector": upload.detector.model_dump(),
                "scale": upload.scale,
                "bridge": upload.bridge,
            }
        ),
        "ended_by_step": int(upload.detector.ended_by_step),
        **m.as_dict(),
    }
    shot_id, created = db.insert_shot(row)
    return Stored(shot_id, created, m.yield_g)
