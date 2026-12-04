"""O(1)-memory sparse HDR histogram in microseconds (>3 significant digits).

Standard library only (Python 3.10+).
"""

from __future__ import annotations

import math


def _round_3(v: float) -> float:
    return round(float(v), 3)


def _quantize_us(us: int) -> int:
    """Quantize microseconds with 1 us precision up to 2047 us and >3 sigfigs above."""
    if us < 2048:
        return us
    shift = us.bit_length() - 11
    return (us >> shift) << shift


class SparseHdrHistogram:
    """Bounded-memory sparse HDR histogram supporting exact cross-bucket merges."""

    def __init__(self) -> None:
        self._counts: dict[int, int] = {}
        self.count: int = 0
        self._sum_us: int = 0
        self._max_us: int = 0

    def record_ms(self, latency_ms: float) -> None:
        if not math.isfinite(latency_ms) or latency_ms < 0.0:
            return
        us = int(round(latency_ms * 1000.0))
        q = _quantize_us(us)
        self._counts[q] = self._counts.get(q, 0) + 1
        self.count += 1
        self._sum_us += us
        if us > self._max_us:
            self._max_us = us

    def merge_from(self, other: SparseHdrHistogram) -> None:
        if other.count == 0:
            return
        for k, v in other._counts.items():
            self._counts[k] = self._counts.get(k, 0) + v
        self.count += other.count
        self._sum_us += other._sum_us
        if other._max_us > self._max_us:
            self._max_us = other._max_us

    def to_latency_ms(self) -> dict[str, float | None]:
        if self.count == 0:
            return {k: None for k in ("p50", "p90", "p95", "p99", "p999", "max", "mean")}
        items = sorted(self._counts.items())
        targets = (
            ("p50", 0.50),
            ("p90", 0.90),
            ("p95", 0.95),
            ("p99", 0.99),
            ("p999", 0.999),
        )
        out: dict[str, float | None] = {}
        cum = 0
        idx = 0
        n = len(items)
        for name, q in targets:
            rank = max(1, math.ceil(q * self.count))
            while idx < n and cum + items[idx][1] < rank:
                cum += items[idx][1]
                idx += 1
            val_us = items[min(idx, n - 1)][0]
            out[name] = _round_3(min(val_us, self._max_us) / 1000.0)
        out["max"] = _round_3(self._max_us / 1000.0)
        out["mean"] = _round_3((self._sum_us / self.count) / 1000.0)
        return out
