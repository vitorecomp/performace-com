"""Time-series counter unwrapping, interpolation, and bucket aggregation helpers."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any

CPU_BUSY_MODES: tuple[str, ...] = ("user", "system", "softirq", "irq", "steal", "nice")
CPU_ALL_MODES: tuple[str, ...] = (
    "user",
    "system",
    "softirq",
    "irq",
    "iowait",
    "steal",
    "nice",
    "idle",
)


@dataclass(frozen=True)
class PreparedCpu:
    """Prepared CPU counter series keyed by mode with read-timestamp flag."""

    has_read_ts: bool
    modes: dict[str, tuple[list[float], list[float], list[float]]]


def counter_times(raw: dict[str, Any]) -> list[float] | None:
    """Prefer counter read timestamps (`read_ts`) over scrape timestamps (`ts`)."""
    read_ts = raw.get("read_ts")
    if read_ts:
        return read_ts
    return raw.get("ts")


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


def _has_reset_in_range(
    ts: list[float],
    raw_vals: list[float],
    b_start: float,
    b_end: float,
) -> bool:
    if len(ts) < 2:
        return False
    i0 = max(1, bisect_right(ts, b_start))
    i1 = min(len(ts) - 1, bisect_left(ts, b_end))
    for k in range(i0, i1 + 1):
        if raw_vals[k] < raw_vals[k - 1]:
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


def prepare_cpu_counters(cpu_seconds: dict[str, Any]) -> PreparedCpu:
    """Prepare unwrapped CPU mode counter series using read_ts when present."""
    has_read_ts = bool(cpu_seconds.get("read_ts"))
    ts_raw = counter_times(cpu_seconds) or []
    modes: dict[str, tuple[list[float], list[float], list[float]]] = {}
    for mode in CPU_ALL_MODES:
        if mode in cpu_seconds:
            ts, vals = prepare_series(ts_raw, cpu_seconds.get(mode))
            modes[mode] = (ts, vals, unwrap_counter(vals))
    return PreparedCpu(has_read_ts=has_read_ts, modes=modes)


def cpu_bucket_pct(
    prepared: PreparedCpu,
    vcpus: int,
    b_start: float,
    b_end: float,
    max_gap_s: float,
) -> tuple[dict[str, float | None], float | None]:
    """Compute whole-machine CPU percentages and all-modes CPU rate.

    Uses vcpus as denominator when read_ts is available and all-modes rate is
    within 3% of vcpus; otherwise falls back to self-normalizing over all modes
    (unless a counter reset occurred in this bucket).
    """
    if vcpus <= 0 or not prepared.modes:
        return {m: None for m in ("total", "user", "system", "softirq")}, None

    rates: dict[str, float | None] = {}
    reset_in_bucket = False
    for mode, (ts, raw_vals, unwrapped) in prepared.modes.items():
        rates[mode] = counter_rate_bucket(ts, unwrapped, b_start, b_end, max_gap_s)
        if _has_reset_in_range(ts, raw_vals, b_start, b_end):
            reset_in_bucket = True

    busy_present = [m for m in CPU_BUSY_MODES if m in prepared.modes]
    required_present = all(rates.get(m) is not None for m in ("user", "system", "softirq"))
    all_busy_present = all(rates.get(m) is not None for m in busy_present)

    all_modes_rate: float | None = None
    if "idle" in prepared.modes and all(rates.get(m) is not None for m in prepared.modes):
        all_modes_rate = sum(v for v in rates.values() if v is not None)

    denom = float(vcpus)
    if (
        all_modes_rate is not None
        and all_modes_rate > 0.0
        and not reset_in_bucket
        and (not prepared.has_read_ts or abs(all_modes_rate - vcpus) / vcpus > 0.03)
    ):
        denom = all_modes_rate

    if not required_present or not all_busy_present:
        total_pct = None
    else:
        total_rate = sum(rates[m] for m in busy_present if rates[m] is not None)
        total_pct = clamp_pct((total_rate / denom) * 100.0)

    def _mode_pct(mode: str) -> float | None:
        r = rates.get(mode)
        return clamp_pct((r / denom) * 100.0) if r is not None else None

    return {
        "total": total_pct,
        "user": _mode_pct("user"),
        "system": _mode_pct("system"),
        "softirq": _mode_pct("softirq"),
    }, all_modes_rate
