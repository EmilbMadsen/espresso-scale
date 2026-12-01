"""MCP tools over the stored shots."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, metrics
from .db import ANNOTATION_COLUMNS, METRIC_COLUMNS, Database

INSTRUCTIONS = (
    "Espresso shots measured by a BOOKOO scale next to the user's La Marzocco machine, each "
    "matched (when possible) with the machine's own record of the same shot. Times are ISO 8601 "
    "in the user's local time. yield_g is the weight in the cup, net of the cup. "
    "first_drops_at is when 0.5 g had reached the cup; flow_duration_s runs from first drops "
    "to the end of the flow. main_flow_gps is the flow between 10 % and 90 % of the yield. "
    "machine.extraction_seconds is pump time measured by the machine; "
    "machine.pump_to_first_drops_s is the time from pump start to first drops; get_shot's "
    "timeline puts first drops, pump stop and flow end in seconds from pump start, with the "
    "grams that dripped after the pump stopped. starred marks the user's best shot of a coffee. "
    'dose_g, roaster, coffee, grind (the grinder setting as written, e.g. "8,3") and notes '
    "are only known when someone has set them with annotate_shot or in the web app."
)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ANNOTATE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
MATCH = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)


def local_iso(epoch_ms: int | None, tz: ZoneInfo) -> str | None:
    if epoch_ms is None:
        return None
    moment = datetime.fromtimestamp(epoch_ms / 1000, UTC).astimezone(tz)
    return moment.isoformat(timespec="seconds")


def present(row: Any, tz: ZoneInfo) -> dict[str, Any]:
    """One shot as the tools show it (without the curve)."""
    started = int(row["started_at_ms"])
    out: dict[str, Any] = {"id": row["id"], "started_at": local_iso(started, tz)}
    out.update({c: row[c] for c in METRIC_COLUMNS if c not in ("first_drops_ms", "flow_end_ms")})
    for name, column in (("first_drops_at", "first_drops_ms"), ("flow_end_at", "flow_end_ms")):
        out[name] = None if row[column] is None else local_iso(started + row[column], tz)
    out["ended_by_cup_lifted"] = bool(row["ended_by_step"])
    out.update({c: row[c] for c in ANNOTATION_COLUMNS})
    out["starred"] = row["starred_at_ms"] is not None
    dose, yld = row["dose_g"], row["yield_g"]
    out["ratio"] = round(yld / dose, 2) if dose and yld else None
    if row["machine_time_ms"] is None:
        out["machine"] = None
    else:
        raw = json.loads(row["machine_json"])
        out["machine"] = {
            "time": local_iso(row["machine_time_ms"], tz),
            "extraction_seconds": row["machine_extraction_s"],
            "pump_to_first_drops_s": row["pump_to_drops_s"],
            "target_temperature": raw.get("targetTemperature"),
            "dose_mode": raw.get("doseMode"),
        }
    return out


def timeline(row: Any) -> dict[str, float] | None:
    """The shot as the machine and the scale saw it together, in seconds from pump start.

    Only for a matched shot. pump_stop_s is the machine's pump time; flow_end_s is when the
    scale saw the flow end; after_pump_stop_g is what dripped into the cup after the pump
    stopped. The machine reports whole seconds, so the machine times are good to about 1 s.
    """
    seconds = row["machine_extraction_s"]
    if row["machine_time_ms"] is None or seconds is None or row["first_drops_ms"] is None:
        return None
    started = int(row["started_at_ms"])
    pump_start = int(row["machine_time_ms"]) - seconds * 1000
    out: dict[str, float] = {
        "first_drops_s": round((started + row["first_drops_ms"] - pump_start) / 1000, 2),
        "pump_stop_s": round(float(seconds), 2),
    }
    if row["flow_end_ms"] is not None:
        out["flow_end_s"] = round((started + row["flow_end_ms"] - pump_start) / 1000, 2)
    s = json.loads(row["samples_json"])
    stop_t = int(row["machine_time_ms"]) - started
    before = [w for t, w in zip(s["t_ms"], s["weight_g"], strict=True) if t <= stop_t]
    if before and row["yield_g"] is not None:
        at_stop = max(0.0, before[-1] - (row["baseline_g"] or 0.0))
        out["weight_at_pump_stop_g"] = round(at_stop, 1)
        out["after_pump_stop_g"] = round(max(0.0, row["yield_g"] - at_stop), 1)
    return out


def curve(row: Any, resolution_s: float) -> dict[str, list[float]]:
    """Net weight and flow over time, one point per resolution_s (t=0 is first drops)."""
    s = json.loads(row["samples_json"])
    t_ms: list[int] = s["t_ms"]
    weights: list[float] = s["weight_g"]
    own_flow = metrics.flow_curve(t_ms, weights)
    base = row["baseline_g"] or 0.0
    zero = row["first_drops_ms"] if row["first_drops_ms"] is not None else 0
    step = max(1, round(resolution_s * 1000))
    out: dict[str, list[float]] = {"t_s": [], "weight_g": [], "flow_gps": [], "scale_flow_gps": []}
    next_t = t_ms[0]
    for i, t in enumerate(t_ms):
        if t < next_t and i != len(t_ms) - 1:
            continue
        next_t = t + step
        out["t_s"].append(round((t - zero) / 1000, 2))
        out["weight_g"].append(round(weights[i] - base, 2))
        out["flow_gps"].append(round(own_flow[i], 2))
        out["scale_flow_gps"].append(s["flow_gps"][i])
    return out


def build_server(
    db: Database, tz: ZoneInfo, match_now: Callable[[], Awaitable[int]]
) -> MCPServer[None]:
    server: MCPServer[None] = MCPServer(
        name="espresso-scale", version=__version__, instructions=INSTRUCTIONS
    )

    def row_or_error(shot_id: int) -> Any:
        row = db.get(shot_id)
        if row is None:
            raise ToolError(f"No shot with id {shot_id}.")
        return row

    @server.tool(annotations=READ_ONLY)
    async def list_shots(
        limit: Annotated[int, Field(ge=1, le=100, description="How many shots.")] = 10,
        before_id: Annotated[
            int | None, Field(ge=1, description="Only shots older than this id (paging).")
        ] = None,
    ) -> dict[str, Any]:
        """Recent shots, newest first: yield, flow metrics, matched machine shot, annotations."""
        return {"shots": [present(r, tz) for r in db.recent(limit, before_id)]}

    @server.tool(annotations=READ_ONLY)
    async def get_shot(
        shot_id: int,
        resolution_s: Annotated[
            float, Field(ge=0.1, le=5.0, description="Seconds between curve points.")
        ] = 0.5,
    ) -> dict[str, Any]:
        """One shot with its weight and flow curves.

        curve.t_s is seconds from first drops (negative before). weight_g is net weight in the
        cup, flow_gps is flow computed from the weight over a 1 s window, scale_flow_gps is the
        (smoothed) flow the scale itself reported.
        """
        row = row_or_error(shot_id)
        return {**present(row, tz), "timeline": timeline(row), "curve": curve(row, resolution_s)}

    @server.tool(annotations=ANNOTATE)
    async def annotate_shot(
        shot_id: int,
        dose_g: Annotated[float | None, Field(gt=0, lt=100, description="Dry dose in g.")] = None,
        roaster: Annotated[
            str | None, Field(max_length=200, description="Who roasted it, e.g. La Cabra.")
        ] = None,
        coffee: Annotated[
            str | None, Field(max_length=200, description="The coffee's name, e.g. Bekele Honey.")
        ] = None,
        grind: Annotated[
            str | None,
            Field(max_length=40, description='Grinder setting as the user writes it, e.g. "8,3".'),
        ] = None,
        notes: Annotated[
            str | None, Field(max_length=2000, description="Taste and other notes, not the grind.")
        ] = None,
    ) -> dict[str, Any]:
        """Set dose, roaster, coffee, grind and/or notes on a shot. Only fields given change."""
        row_or_error(shot_id)
        given = {
            "dose_g": dose_g,
            "roaster": roaster,
            "coffee": coffee,
            "grind": grind,
            "notes": notes,
        }
        fields = {k: v for k, v in given.items() if v is not None}
        if not fields:
            raise ToolError("Give at least one of dose_g, roaster, coffee, grind, notes.")
        db.annotate(shot_id, fields)
        return present(row_or_error(shot_id), tz)

    @server.tool(annotations=MATCH)
    async def match_shots() -> dict[str, int]:
        """Match recent unmatched shots with the machine's shot history now.

        This also happens automatically 30 s after each shot and every 10 minutes.
        """
        return {"matched": await match_now()}

    return server
