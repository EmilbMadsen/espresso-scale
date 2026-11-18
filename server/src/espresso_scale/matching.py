"""Pair scale shots with the machine's shots from La Marzocco's cloud.

The machine reports each shot's time (end of extraction) and pump time (extractionSeconds). The
scale sees the flow stop a little after the pump stops, so a scale shot belongs to the machine
shot whose end is closest to the scale's flow end, within a window.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .db import Database

_LOGGER = logging.getLogger(__name__)

# scale flow end minus machine end, in ms: allowed range and the typical value
MIN_OFFSET_MS = -10_000
MAX_OFFSET_MS = 20_000
TYPICAL_OFFSET_MS = 2_000
# La Marzocco keeps only the latest 15 shots, so older scale shots can't be matched anymore
MATCH_HORIZON_MS = 24 * 3600 * 1000

MachineFetcher = Callable[[], Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class Match:
    shot_id: int
    machine: dict[str, Any]
    pump_to_drops_s: float | None


def scale_flow_end_ms(shot: Any) -> int | None:
    end = shot["flow_end_ms"]
    return None if end is None else int(shot["started_at_ms"]) + int(end)


def find_matches(
    scale_shots: list[Any], machine_shots: list[dict[str, Any]], taken: set[int]
) -> list[Match]:
    """Greedy one-to-one matching on the smallest distance from the typical offset."""
    candidates: list[tuple[int, Any, dict[str, Any]]] = []
    for shot in scale_shots:
        end = scale_flow_end_ms(shot)
        if end is None:
            continue
        for m in machine_shots:
            m_time = m.get("time")
            if not isinstance(m_time, int) or m_time in taken:
                continue
            offset = end - m_time
            if MIN_OFFSET_MS <= offset <= MAX_OFFSET_MS:
                candidates.append((abs(offset - TYPICAL_OFFSET_MS), shot, m))

    matches: list[Match] = []
    used_shots: set[int] = set()
    used_machine: set[int] = set(taken)
    for _, shot, m in sorted(candidates, key=lambda c: c[0]):
        if shot["id"] in used_shots or m["time"] in used_machine:
            continue
        used_shots.add(shot["id"])
        used_machine.add(m["time"])
        matches.append(Match(shot["id"], m, _pump_to_drops(shot, m)))
    return matches


def _pump_to_drops(shot: Any, machine: dict[str, Any]) -> float | None:
    seconds = machine.get("extractionSeconds")
    if shot["first_drops_ms"] is None or not isinstance(seconds, int | float):
        return None
    pump_start_ms = float(machine["time"]) - float(seconds) * 1000
    drops_ms = int(shot["started_at_ms"]) + int(shot["first_drops_ms"])
    return round((drops_ms - pump_start_ms) / 1000, 2)


async def run_matching(db: Database, fetch_machine_shots: MachineFetcher) -> int:
    """Match all recent unmatched scale shots. Returns how many were matched."""
    now_ms = int(time.time() * 1000)
    pending = db.unmatched_since(now_ms - MATCH_HORIZON_MS)
    if not pending:
        return 0
    machine_shots = await fetch_machine_shots()
    matched = 0
    for m in find_matches(pending, machine_shots, db.matched_machine_times()):
        if db.set_match(m.shot_id, m.machine, m.pump_to_drops_s):
            matched += 1
    _LOGGER.info("matched %d of %d pending shots", matched, len(pending))
    return matched


class LaMarzoccoFetcher:
    """Fetch the machine's last shots with lamarzocco-mcp's client (same credentials file)."""

    def __init__(self) -> None:
        from lamarzocco_mcp.client import LaMarzoccoService

        self._service = LaMarzoccoService()

    async def __call__(self) -> list[dict[str, Any]]:
        serial = await self._service.resolve_serial(None)
        raw = await self._service.fetch(lambda c: c.get_thing_last_coffee(serial, days=1))
        output = raw.get("output", raw) if isinstance(raw, dict) else {}
        shots = output.get("lastCoffees", []) if isinstance(output, dict) else []
        return [s for s in shots if isinstance(s, dict)]

    async def close(self) -> None:
        await self._service.close()
