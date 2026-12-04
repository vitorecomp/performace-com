"""Convert k6 JSON output (`--out json=...`) into contract 8.2 driver outputs.

Standard library only (Python 3.10+). Maintains separate sparse HDR histograms
(1 us resolution up to 2047 us, 11-bit mantissa / >3 significant digits beyond)
for each interval bucket and for each stage's `hold` window so stage percentiles
are computed over all measured requests and never averaged from intervals.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from helpers.common.errors import BenchError
from helpers.common.jsonio import write_json, write_jsonl
from helpers.load.k6.histogram import SparseHdrHistogram

ERROR_KEYS = ("timeout", "connect", "http_4xx", "http_5xx", "other")
# k6 TCP/DNS/dial error codes (11xx/12xx per k6 docs) indicate connection failures.
_K6_CONNECT_ERROR_CODES = frozenset(
    {"1100", "1101", "1110", "1111", "1200", "1201", "1210", "1211", "1212", "1213", "1214", "1215", "1216"}
)
_K6_TIMEOUT_ERROR_CODES = frozenset({"1050"})


def _round_3(v: float) -> float:
    return round(float(v), 3)


def _round_6(v: float) -> float:
    return round(float(v), 6)


@dataclass
class _Accumulator:
    requests: int = 0
    ok: int = 0
    errors: dict[str, int] = field(default_factory=lambda: {k: 0 for k in ERROR_KEYS})
    bytes_in: int = 0
    hist: SparseHdrHistogram = field(default_factory=SparseHdrHistogram)

    def record_ok(self, latency_ms: float) -> None:
        self.requests += 1
        self.ok += 1
        self.hist.record_ms(latency_ms)

    def record_error(self, kind: str) -> None:
        self.requests += 1
        self.errors[kind] += 1


@dataclass(frozen=True)
class BucketSpec:
    t_s: float
    t_end_s: float
    stage: int
    phase: str
    clients: int


@dataclass(frozen=True)
class StageSpec:
    stage: int
    clients: int
    duration_s: float
    measured_s: float


def build_schedule(scenario: dict[str, Any]) -> tuple[list[BucketSpec], list[StageSpec], float]:
    """Build contiguous phase-aligned interval buckets matching ramp-http's schedule."""
    interval_s = float(scenario.get("interval_s", 2.0))
    settle_s = float(scenario.get("settle_s", 0.0))
    if interval_s <= 0.0:
        raise BenchError(f"interval_s must be > 0 (got {interval_s})")
    if settle_s < 0.0:
        raise BenchError(f"settle_s must be >= 0 (got {settle_s})")

    spans: list[tuple[int, str, int, float, float]] = []
    stage_specs: list[StageSpec] = []
    cursor = 0.0

    warmup = scenario.get("warmup")
    if isinstance(warmup, dict) and float(warmup.get("duration_s", 0.0)) > 0.0:
        w_dur = float(warmup["duration_s"])
        w_clients = int(warmup["clients"])
        spans.append((0, "warmup", w_clients, cursor, cursor + w_dur))
        cursor += w_dur

    stages = scenario.get("stages") or []
    if not stages:
        raise BenchError("Scenario must define at least one stage")

    for idx, st in enumerate(stages, start=1):
        clients = int(st["clients"])
        dur_s = float(st["duration_s"])
        if dur_s <= settle_s:
            raise BenchError(f"Stage {idx}: duration_s ({dur_s}) must exceed settle_s ({settle_s})")
        measured_s = _round_3(dur_s - settle_s)
        stage_specs.append(StageSpec(stage=idx, clients=clients, duration_s=_round_3(dur_s), measured_s=measured_s))
        if settle_s > 0.0:
            spans.append((idx, "settle", clients, cursor, cursor + settle_s))
            cursor += settle_s
        spans.append((idx, "hold", clients, cursor, cursor + (dur_s - settle_s)))
        cursor += dur_s - settle_s

    buckets: list[BucketSpec] = []
    for stage_num, phase, clients, start_s, end_s in spans:
        k = 0
        while True:
            b_start = start_s + k * interval_s
            if b_start >= end_s - 1e-6:
                break
            raw_end = min(start_s + (k + 1) * interval_s, end_s)
            is_last = (end_s - raw_end) < 1e-6
            b_end = end_s if is_last else raw_end
            buckets.append(
                BucketSpec(
                    t_s=_round_3(b_start),
                    t_end_s=_round_3(b_end),
                    stage=stage_num,
                    phase=phase,
                    clients=clients,
                )
            )
            if is_last:
                break
            k += 1

    return buckets, stage_specs, _round_3(cursor)


def _parse_rfc3339_ts(raw: str) -> float:
    """Parse k6 RFC3339 timestamps (including nanosecond precision) to Unix float seconds."""
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Python 3.10 datetime.fromisoformat supports up to 6 fractional digits; truncate nanos.
    dot = s.find(".")
    if dot != -1:
        tz_pos = max(s.find("+", dot), s.find("-", dot))
        if tz_pos == -1:
            tz_pos = len(s)
        frac = s[dot + 1 : tz_pos]
        if len(frac) > 6:
            s = s[: dot + 1] + frac[:6] + s[tz_pos:]
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _format_utc_iso(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def classify_k6_request(tags: dict[str, Any]) -> tuple[str, int | None]:
    """Classify a k6 HTTP sample into ('ok' | error_key, parsed_status_or_None)."""
    raw_status = str(tags.get("status", "")).strip()
    status: int | None = None
    if raw_status.isdigit():
        val = int(raw_status)
        if 100 <= val <= 599:
            status = val

    err_code = str(tags.get("error_code", "")).strip()
    err_msg = str(tags.get("error", "")).strip().lower()

    if status is not None:
        if 200 <= status <= 299 and not err_msg and not err_code:
            return "ok", status
        if 400 <= status <= 499:
            return "http_4xx", status
        if 500 <= status <= 599:
            return "http_5xx", status
        return "other", status

    if err_code in _K6_CONNECT_ERROR_CODES or any(
        tok in err_msg for tok in ("connection refused", "dial tcp", "no route to host", "connect:")
    ):
        return "connect", None
    if err_code in _K6_TIMEOUT_ERROR_CODES or "timeout" in err_msg or "deadline exceeded" in err_msg:
        return "timeout", None
    return "other", None


def _find_bucket_index(buckets: list[BucketSpec], rel_t: float) -> int:
    if rel_t <= 0.0:
        return 0
    lo, hi = 0, len(buckets) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if rel_t < buckets[mid].t_end_s:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _iter_k6_points(raw_jsonl_path: Path) -> Iterable[tuple[str, float, float, dict[str, Any]]]:
    with raw_jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != "Point":
                continue
            metric = obj.get("metric")
            if metric not in ("http_req_duration", "data_received", "vus", "http_reqs"):
                continue
            data = obj.get("data")
            if not isinstance(data, dict):
                continue
            time_str = data.get("time")
            val = data.get("value")
            if not isinstance(time_str, str) or not isinstance(val, (int, float)):
                continue
            try:
                ts = _parse_rfc3339_ts(time_str)
            except ValueError:
                continue
            tags = data.get("tags") if isinstance(data.get("tags"), dict) else {}
            yield str(metric), ts, float(val), tags


def convert_k6_output(
    raw_jsonl_path: Path,
    *,
    scenario: dict[str, Any],
    config_record: dict[str, Any],
    out_dir: Path,
    driver_version: str,
    started_ts: float,
    finished_ts: float,
) -> dict[str, Any]:
    """Turn raw k6 `--out json` output into contract 8.2 `intervals.jsonl` and `summary.json`."""
    buckets, stage_specs, _ = build_schedule(scenario)

    # First pass: find the earliest k6 event timestamp so bucket t_s=0.0 anchors
    # to k6's actual scenario clock rather than container startup overhead.
    min_ts: float | None = None
    has_duration_points = False
    for metric, ts, _, _ in _iter_k6_points(raw_jsonl_path):
        if min_ts is None or ts < min_ts:
            min_ts = ts
        if metric == "http_req_duration":
            has_duration_points = True

    load_started_ts = _round_3(min_ts if min_ts is not None else started_ts)

    bucket_accs = [_Accumulator() for _ in buckets]
    stage_accs = {st.stage: _Accumulator() for st in stage_specs}
    first_http_status: int | None = None
    first_bytes_received: int | None = None

    req_metric = "http_req_duration" if has_duration_points else "http_reqs"

    for metric, ts, val, tags in _iter_k6_points(raw_jsonl_path):
        b_idx = _find_bucket_index(buckets, ts - load_started_ts)
        b_spec = buckets[b_idx]
        b_acc = bucket_accs[b_idx]
        s_acc = stage_accs[b_spec.stage] if b_spec.phase == "hold" else None

        if metric == req_metric:
            outcome, status = classify_k6_request(tags)
            if status is not None and first_http_status is None:
                first_http_status = status
            if outcome == "ok":
                lat_ms = val if metric == "http_req_duration" else 0.0
                b_acc.record_ok(lat_ms)
                if s_acc is not None:
                    s_acc.record_ok(lat_ms)
            else:
                b_acc.record_error(outcome)
                if s_acc is not None:
                    s_acc.record_error(outcome)
        elif metric == "data_received":
            delta = max(0, int(round(val)))
            if delta > 0 and first_bytes_received is None:
                first_bytes_received = delta
            b_acc.bytes_in += delta
            if s_acc is not None:
                s_acc.bytes_in += delta

    intervals_out: list[dict[str, Any]] = []
    for spec, acc in zip(buckets, bucket_accs):
        width_s = spec.t_end_s - spec.t_s
        rps = _round_3(acc.ok / width_s) if width_s > 0.0 else 0.0
        intervals_out.append(
            {
                "t_s": spec.t_s,
                "t_end_s": spec.t_end_s,
                "ts": _round_3(load_started_ts + spec.t_s),
                "stage": spec.stage,
                "phase": spec.phase,
                "clients": spec.clients,
                "requests": acc.requests,
                "ok": acc.ok,
                "errors": dict(acc.errors),
                "rps": rps,
                "bytes_in": acc.bytes_in,
                "latency_ms": acc.hist.to_latency_ms(),
            }
        )

    stages_out: list[dict[str, Any]] = []
    tot_req = tot_ok = 0
    tot_measured = 0.0
    tot_errors = {k: 0 for k in ERROR_KEYS}

    for st in stage_specs:
        acc = stage_accs[st.stage]
        err_total = sum(acc.errors.values())
        er = _round_6(err_total / acc.requests) if acc.requests > 0 else 0.0
        rps = _round_3(acc.ok / st.measured_s) if st.measured_s > 0.0 else 0.0
        tot_req += acc.requests
        tot_ok += acc.ok
        tot_measured += st.measured_s
        for k in ERROR_KEYS:
            tot_errors[k] += acc.errors[k]
        stages_out.append(
            {
                "stage": st.stage,
                "clients": st.clients,
                "duration_s": st.duration_s,
                "measured_s": st.measured_s,
                "requests": acc.requests,
                "ok": acc.ok,
                "errors": dict(acc.errors),
                "error_rate": er,
                "rps": rps,
                "bytes_in": acc.bytes_in,
                "latency_ms": acc.hist.to_latency_ms(),
            }
        )

    tot_err_count = sum(tot_errors.values())
    tot_er = _round_6(tot_err_count / tot_req) if tot_req > 0 else 0.0

    # k6 JSON output reports total wire bytes via `data_received` rather than splitting
    # headers vs body; record headers_bytes=0 and body_bytes=first_bytes_received (or 0).
    response_sample: dict[str, int] | None = None
    if first_http_status is not None:
        response_sample = {
            "status": first_http_status,
            "headers_bytes": 0,
            "body_bytes": first_bytes_received or 0,
        }

    summary = {
        "driver": "k6",
        "driver_version": driver_version,
        "load_model": "closed-loop",
        "started_at": _format_utc_iso(load_started_ts),
        "finished_at": _format_utc_iso(max(finished_ts, load_started_ts)),
        "load_started_ts": load_started_ts,
        "config": config_record,
        "stages": stages_out,
        "totals": {
            "requests": tot_req,
            "ok": tot_ok,
            "errors": tot_errors,
            "error_rate": tot_er,
            "measured_s": _round_3(tot_measured),
        },
        "response_sample": response_sample,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(out_dir / "intervals.jsonl", intervals_out)
    write_json(out_dir / "summary.json", summary)
    return summary
