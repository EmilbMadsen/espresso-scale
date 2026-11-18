"""Shot metrics, computed on the server from the raw samples.

Everything here is recomputed from what the scale measured, so the definitions can change later
without touching the firmware. Times are milliseconds from the first sample (the pre-roll).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from statistics import median
from typing import Any

FIRST_DROPS_G = 0.5  # net weight that counts as "first drops"
END_FLOW_GPS = 0.15  # below this the pour is over
FLOW_WINDOW_MS = 1000  # window for our own flow (centred)


@dataclass(frozen=True)
class Metrics:
    baseline_g: float
    yield_g: float
    first_drops_ms: int | None
    flow_end_ms: int | None
    flow_duration_s: float | None
    mean_flow_gps: float | None
    main_flow_gps: float | None  # between 10 % and 90 % of the yield
    peak_flow_gps: float | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def flow_curve(t_ms: list[int], weight_g: list[float]) -> list[float]:
    """Own flow (g/s) at each sample: weight change over a centred FLOW_WINDOW_MS window."""
    half = FLOW_WINDOW_MS // 2
    n = len(t_ms)
    out: list[float] = []
    lo = hi = 0
    for i in range(n):
        while t_ms[lo] < t_ms[i] - half:
            lo += 1
        while hi + 1 < n and t_ms[hi + 1] <= t_ms[i] + half:
            hi += 1
        dt = t_ms[hi] - t_ms[lo]
        out.append(0.0 if dt < half else (weight_g[hi] - weight_g[lo]) * 1000.0 / dt)
    return out


def _time_at_net(t_ms: list[int], net: list[float], level: float) -> int | None:
    for t, w in zip(t_ms, net, strict=True):
        if w >= level:
            return t
    return None


def compute(
    t_ms: list[int],
    weight_g: list[float],
    *,
    ended_by_step: bool = False,
    flow_end_hint_ms: int | None = None,
) -> Metrics:
    # Baseline: the first second is pre-roll from before anything dripped.
    first_second = [w for t, w in zip(t_ms, weight_g, strict=True) if t - t_ms[0] <= 1000]
    baseline = median(first_second)
    net = [w - baseline for w in weight_g]
    flow = flow_curve(t_ms, weight_g)

    first_drops = _time_at_net(t_ms, net, FIRST_DROPS_G)

    # End of the pour: the device's estimate if it sent one, else the last sample with flow.
    flow_end: int | None = flow_end_hint_ms
    if flow_end is None and first_drops is not None:
        flowing = [t for t, f in zip(t_ms, flow, strict=True) if f >= END_FLOW_GPS]
        flow_end = flowing[-1] if flowing else None

    # Yield: settled weight at the end (or the last 300 ms when the cup was lifted mid-flow).
    window = 300 if ended_by_step else 1000
    tail = [w for t, w in zip(t_ms, net, strict=True) if t >= t_ms[-1] - window]
    yield_g = median(tail)

    duration_s = mean_flow = main_flow = peak = None
    if first_drops is not None and flow_end is not None and flow_end > first_drops:
        duration_s = (flow_end - first_drops) / 1000.0
        mean_flow = yield_g / duration_s
        peak = max(
            (f for t, f in zip(t_ms, flow, strict=True) if first_drops <= t <= flow_end),
            default=None,
        )
        t10 = _time_at_net(t_ms, net, 0.1 * yield_g)
        t90 = _time_at_net(t_ms, net, 0.9 * yield_g)
        if t10 is not None and t90 is not None and t90 > t10:
            main_flow = 0.8 * yield_g * 1000.0 / (t90 - t10)

    return Metrics(
        baseline_g=round(baseline, 2),
        yield_g=round(yield_g, 2),
        first_drops_ms=first_drops,
        flow_end_ms=flow_end,
        flow_duration_s=None if duration_s is None else round(duration_s, 2),
        mean_flow_gps=None if mean_flow is None else round(mean_flow, 2),
        main_flow_gps=None if main_flow is None else round(main_flow, 2),
        peak_flow_gps=None if peak is None else round(peak, 2),
    )
