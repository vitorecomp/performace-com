"""Time-series counter unwrapping, interpolation, and bucket aggregation helpers."""

from __future__ import annotations

from bisect import bisect_right
from typing import Any

CPU_ACTIVE_MODES: tuple[str, ...] = ("user", "system", "softirq", "irq", "steal", "nice")


def prepare_series(
    ts_list: list[float] | None,
    val_list: list[float | None] | None,
) -> tuple[list[float], list[float]]:
    """Filter non-null samples, sort by timestamp, and deduplicate timestamps."""
    if not ts_list or not val_list:
        return [], []
    pairs: dict[float, float] = {}
    for ts, val in zip(ts_list, val_list):
        if val is None:
            continue
        pairs[float(ts)] = float(val)
    if not pairs:
        return [], []
    sorted_ts = sorted(pairs)
    return sorted_ts, [pairs[t] for t in sorted_ts]


def unwrap_counter(vals: list[float]) -> list[float]:
    """Convert a monotonic-with-resets counter series into a cumulative series."""
    if not vals:
        return []
    acc = vals[0]
    out = [acc]
    for idx in range(1, len(vals)):
        if vals[idx] >= vals[idx - 1]:
            acc += vals[idx] - vals[idx - 1]
        else:
            acc += vals[idx]
        out.append(acc)
    return out


def has_gap_in_range(
    ts: list[float],
    b_start: float,
    b_end: float,
    max_gap_s: float,
) -> bool:
    """Return True if [b_start, b_end] falls outside ts or spans a gap > max_gap_s."""
    if len(ts) < 2 or b_start < ts[0] or b_end > ts[-1]:
        return True
    i0 = max(0, bisect_right(ts, b_start) - 1)
    i1 = min(len(ts) - 1, bisect_right(ts, b_end))
    for k in range(i0, i1):
        if ts[k + 1] - ts[k] > max_gap_s:
            return True
    return False


def interpolate_at(ts: list[float], vals: list[float], target: float) -> float | None:
    """Linearly interpolate vals(ts) at target within [ts[0], ts[-1]]."""
    if len(ts) < 2 or target < ts[0] or target > ts[-1]:
        return None
    idx = bisect_right(ts, target)
    if idx > 0 and ts[idx - 1] == target:
        return vals[idx - 1]
    if idx >= len(ts):
        return vals[-1]
    t0, t1 = ts[idx - 1], ts[idx]
    v0, v1 = vals[idx - 1], vals[idx]
    if t1 <= t0:
        return v0
    frac = (target - t0) / (t1 - t0)
    return v0 + frac * (v1 - v0)


def counter_rate_bucket(
    ts: list[float],
    unwrapped: list[float],
    b_start: float,
    b_end: float,
    max_gap_s: float,
) -> float | None:
    """Compute counter rate over [b_start, b_end] by interpolating at both edges."""
    dt = b_end - b_start
    if dt <= 0 or has_gap_in_range(ts, b_start, b_end, max_gap_s):
        return None
    v0 = interpolate_at(ts, unwrapped, b_start)
    v1 = interpolate_at(ts, unwrapped, b_end)
    if v0 is None or v1 is None:
        return None
    return max(0.0, (v1 - v0) / dt)


def gauge_bucket(
    ts: list[float],
    vals: list[float],
    b_start: float,
    b_end: float,
    max_gap_s: float,
) -> float | None:
    """Average gauge samples in [b_start, b_end], or interpolate midpoint if none."""
    if not ts:
        return None
    inside = [v for t, v in zip(ts, vals) if b_start <= t <= b_end]
    if inside:
        return sum(inside) / len(inside)
    if len(ts) < 2 or has_gap_in_range(ts, b_start, b_end, max_gap_s):
        return None
    return interpolate_at(ts, vals, 0.5 * (b_start + b_end))


def clamp_pct(val: float | None) -> float | None:
    if val is None:
        return None
    if val < 0.0:
        return 0.0
    if val > 100.0:
        return 100.0
    return val


def mean_non_null(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None]
    return (sum(clean) / len(clean)) if clean else None


def max_non_null(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None]
    return max(clean) if clean else None


def prepare_cpu_counters(
    cpu_seconds: dict[str, Any],
) -> dict[str, tuple[list[float], list[float]]]:
    """Prepare unwrapped active CPU mode counter series."""
    ts_raw = cpu_seconds.get("ts") or []
    prepared: dict[str, tuple[list[float], list[float]]] = {}
    for mode in CPU_ACTIVE_MODES:
        if mode in cpu_seconds:
            ts, vals = prepare_series(ts_raw, cpu_seconds.get(mode))
            prepared[mode] = (ts, unwrap_counter(vals))
    return prepared


def cpu_bucket_pct(
    prepared: dict[str, tuple[list[float], list[float]]],
    vcpus: int,
    b_start: float,
    b_end: float,
    max_gap_s: float,
) -> dict[str, float | None]:
    """Compute whole-machine CPU percentages (total excludes idle and iowait)."""
    if vcpus <= 0 or not prepared:
        return {m: None for m in ("total", "user", "system", "softirq")}

    rates = {
        mode: counter_rate_bucket(ts, unwrapped, b_start, b_end, max_gap_s)
        for mode, (ts, unwrapped) in prepared.items()
    }
    required_present = all(rates.get(m) is not None for m in ("user", "system", "softirq"))
    all_present = all(v is not None for v in rates.values())
    if not required_present or not all_present:
        total_pct = None
    else:
        total_rate = sum(v for v in rates.values() if v is not None)
        total_pct = clamp_pct((total_rate / vcpus) * 100.0)

    def _mode_pct(mode: str) -> float | None:
        r = rates.get(mode)
        return clamp_pct((r / vcpus) * 100.0) if r is not None else None

    return {
        "total": total_pct,
        "user": _mode_pct("user"),
        "system": _mode_pct("system"),
        "softirq": _mode_pct("softirq"),
    }
