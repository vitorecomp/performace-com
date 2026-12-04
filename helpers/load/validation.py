"""Strict contract 8.2 validator for load driver outputs (`summary.json`, `intervals.jsonl`).

Standard library only (Python 3.10+).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from helpers.common.errors import BenchError, ValidationError
from helpers.common.jsonio import read_json, read_jsonl

REQUIRED_ERROR_KEYS = ("timeout", "connect", "http_4xx", "http_5xx", "other")
REQUIRED_LATENCY_KEYS = ("p50", "p90", "p95", "p99", "p999", "max", "mean")
VALID_PHASES = frozenset({"warmup", "settle", "hold"})


class DriverValidationError(ValidationError):
    """Raised when driver output violates contract section 8.2."""


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _fail(msg: str) -> None:
    raise DriverValidationError(msg, hint="Check contract specs/PLATFORM.md section 8.2.")


def _check_errors_dict(errors: Any, ctx: str) -> int:
    if not isinstance(errors, dict):
        _fail(f"{ctx}.errors must be an object")
    total = 0
    for k in REQUIRED_ERROR_KEYS:
        if k not in errors:
            _fail(f"{ctx}.errors missing required key '{k}'")
        v = errors[k]
        if not _is_int(v) or v < 0:
            _fail(f"{ctx}.errors.{k} must be a non-negative integer")
        total += v
    return total


def _check_latency_dict(lat: Any, *, ok_count: int, ctx: str) -> None:
    if not isinstance(lat, dict):
        _fail(f"{ctx}.latency_ms must be an object")
    for k in REQUIRED_LATENCY_KEYS:
        if k not in lat:
            _fail(f"{ctx}.latency_ms missing required key '{k}'")

    if ok_count == 0:
        for k in REQUIRED_LATENCY_KEYS:
            if lat[k] is not None:
                _fail(f"{ctx}.latency_ms.{k} must be null when ok == 0 (got {lat[k]!r})")
        return

    vals: dict[str, float] = {}
    for k in REQUIRED_LATENCY_KEYS:
        v = lat[k]
        if not _is_num(v) or float(v) < 0.0:
            _fail(f"{ctx}.latency_ms.{k} must be a non-negative finite number when ok > 0")
        vals[k] = float(v)

    ordered = ("p50", "p90", "p95", "p99", "p999", "max")
    for a, b in zip(ordered, ordered[1:]):
        if vals[a] > vals[b] + 1e-6:
            _fail(f"{ctx}.latency_ms not monotonic: {a}={vals[a]} > {b}={vals[b]}")
    if vals["mean"] > vals["max"] + 1e-6:
        _fail(f"{ctx}.latency_ms.mean ({vals['mean']}) exceeds max ({vals['max']})")


def _validate_stage(st: Any, expected_stage: int) -> tuple[int, int, float, dict[str, int]]:
    ctx = f"summary.stages[{expected_stage - 1}]"
    if not isinstance(st, dict):
        _fail(f"{ctx} must be an object")
    for k in (
        "stage", "clients", "duration_s", "measured_s", "requests", "ok",
        "errors", "error_rate", "rps", "bytes_in", "latency_ms",
    ):
        if k not in st:
            _fail(f"{ctx} missing required key '{k}'")
    if not _is_int(st["stage"]) or st["stage"] != expected_stage:
        _fail(f"{ctx}.stage must be {expected_stage} (got {st['stage']!r})")
    if not _is_int(st["clients"]) or st["clients"] <= 0:
        _fail(f"{ctx}.clients must be a positive integer")
    if not _is_num(st["duration_s"]) or float(st["duration_s"]) <= 0:
        _fail(f"{ctx}.duration_s must be > 0")
    if not _is_num(st["measured_s"]) or not (
        0.0 < float(st["measured_s"]) <= float(st["duration_s"]) + 1e-6
    ):
        _fail(f"{ctx}.measured_s must be in (0, duration_s]")
    for ck in ("requests", "ok", "bytes_in"):
        if not _is_int(st[ck]) or st[ck] < 0:
            _fail(f"{ctx}.{ck} must be a non-negative integer")

    err_total = _check_errors_dict(st["errors"], ctx)
    if st["ok"] + err_total != st["requests"]:
        _fail(f"{ctx}: ok ({st['ok']}) + errors ({err_total}) != requests ({st['requests']})")
    exp_er = (err_total / st["requests"]) if st["requests"] > 0 else 0.0
    if not _is_num(st["error_rate"]) or abs(float(st["error_rate"]) - exp_er) > 1e-3:
        _fail(f"{ctx}.error_rate ({st['error_rate']}) inconsistent with errors/requests ({exp_er:.6f})")
    exp_rps = st["ok"] / float(st["measured_s"])
    if not _is_num(st["rps"]) or float(st["rps"]) < 0 or abs(float(st["rps"]) - exp_rps) > max(0.1, 1e-2 * exp_rps):
        _fail(f"{ctx}.rps ({st['rps']}) inconsistent with ok/measured_s ({exp_rps:.3f})")
    _check_latency_dict(st["latency_ms"], ok_count=st["ok"], ctx=ctx)
    if "think_time_ms_actual" in st and st["think_time_ms_actual"] is not None:
        if not _is_num(st["think_time_ms_actual"]) or float(st["think_time_ms_actual"]) < 0.0:
            _fail(f"{ctx}.think_time_ms_actual must be null or a non-negative finite number")
    return st["requests"], st["ok"], float(st["measured_s"]), {k: st["errors"][k] for k in REQUIRED_ERROR_KEYS}


def _validate_summary(summary: Any) -> dict[str, Any]:
    if not isinstance(summary, dict):
        _fail("summary.json root must be an object")
    for k in (
        "driver", "driver_version", "started_at", "finished_at",
        "load_started_ts", "config", "stages", "totals", "response_sample",
    ):
        if k not in summary:
            _fail(f"summary.json missing required key '{k}'")

    for sk in ("driver", "driver_version", "started_at", "finished_at"):
        if not isinstance(summary[sk], str) or not summary[sk].strip():
            _fail(f"summary.json.{sk} must be a non-empty string")
    if not _is_num(summary["load_started_ts"]) or float(summary["load_started_ts"]) <= 0:
        _fail("summary.json.load_started_ts must be a positive finite number")
    if not isinstance(summary["config"], dict):
        _fail("summary.json.config must be an object")
    if summary["driver"] == "ramp-http" and summary.get("load_model") != "closed-loop":
        _fail("summary.json for ramp-http must set load_model='closed-loop'")
    if "load_model" in summary and (
        not isinstance(summary["load_model"], str) or not summary["load_model"].strip()
    ):
        _fail("summary.json.load_model must be a non-empty string")

    stages = summary["stages"]
    if not isinstance(stages, list) or not stages:
        _fail("summary.json.stages must be a non-empty list")

    sum_req = sum_ok = 0
    sum_measured = 0.0
    sum_err = {k: 0 for k in REQUIRED_ERROR_KEYS}
    for idx, st in enumerate(stages, start=1):
        req, ok, measured, errs = _validate_stage(st, idx)
        sum_req += req
        sum_ok += ok
        sum_measured += measured
        for k in REQUIRED_ERROR_KEYS:
            sum_err[k] += errs[k]

    totals = summary["totals"]
    if not isinstance(totals, dict):
        _fail("summary.totals must be an object")
    for k in ("requests", "ok", "errors", "error_rate", "measured_s"):
        if k not in totals:
            _fail(f"summary.totals missing required key '{k}'")
    tot_err = _check_errors_dict(totals["errors"], "summary.totals")
    if totals["requests"] != sum_req or totals["ok"] != sum_ok:
        _fail("summary.totals counts do not match the sum of summary.stages")
    for k in REQUIRED_ERROR_KEYS:
        if totals["errors"][k] != sum_err[k]:
            _fail(f"summary.totals.errors.{k} does not match sum across stages")
    if not _is_num(totals["measured_s"]) or abs(float(totals["measured_s"]) - sum_measured) > 1e-2:
        _fail("summary.totals.measured_s does not match sum of stage measured_s")
    exp_tot_er = (tot_err / sum_req) if sum_req > 0 else 0.0
    if not _is_num(totals["error_rate"]) or abs(float(totals["error_rate"]) - exp_tot_er) > 1e-3:
        _fail("summary.totals.error_rate inconsistent with totals errors/requests")

    sample = summary["response_sample"]
    if sample is None:
        if sum_ok > 0:
            _fail("summary.response_sample must not be null when totals.ok > 0")
    else:
        if not isinstance(sample, dict):
            _fail("summary.response_sample must be an object or null")
        if not _is_int(sample.get("status")) or not (100 <= sample["status"] <= 599):
            _fail("summary.response_sample.status must be an HTTP status integer in 100..599")
        for bk in ("headers_bytes", "body_bytes"):
            if not _is_int(sample.get(bk)) or sample[bk] < 0:
                _fail(f"summary.response_sample.{bk} must be a non-negative integer")
    return summary


def validate_driver_output(out_dir: Path) -> None:
    """Validate `summary.json` and `intervals.jsonl` against contract section 8.2."""
    out_dir = Path(out_dir)
    summary_path = out_dir / "summary.json"
    intervals_path = out_dir / "intervals.jsonl"
    if not summary_path.is_file():
        _fail(f"Missing required driver output file: {summary_path}")
    if not intervals_path.is_file():
        _fail(f"Missing required driver output file: {intervals_path}")

    try:
        summary = _validate_summary(read_json(summary_path))
        intervals = read_jsonl(intervals_path)
    except DriverValidationError:
        raise
    except BenchError as exc:
        _fail(str(exc))
        return

    if not intervals:
        _fail("intervals.jsonl must contain at least one interval record")

    prev_end = -1.0
    hold_by_stage: dict[int, dict[str, Any]] = {}

    for idx, iv in enumerate(intervals):
        ctx = f"intervals[{idx}]"
        if not isinstance(iv, dict):
            _fail(f"{ctx} must be an object")
        for k in (
            "t_s", "t_end_s", "ts", "stage", "phase", "clients",
            "requests", "ok", "errors", "rps", "bytes_in", "latency_ms",
        ):
            if k not in iv:
                _fail(f"{ctx} missing required key '{k}'")
        if not _is_num(iv["t_s"]) or float(iv["t_s"]) < 0.0:
            _fail(f"{ctx}.t_s must be >= 0")
        if not _is_num(iv["t_end_s"]) or float(iv["t_end_s"]) <= float(iv["t_s"]):
            _fail(f"{ctx}.t_end_s must be > t_s")
        if prev_end >= 0.0 and float(iv["t_s"]) + 1e-6 < prev_end:
            _fail(f"{ctx}.t_s ({iv['t_s']}) overlaps previous t_end_s ({prev_end})")
        prev_end = float(iv["t_end_s"])
        if not _is_num(iv["ts"]) or float(iv["ts"]) <= 0.0:
            _fail(f"{ctx}.ts must be a positive unix timestamp")
        phase = iv["phase"]
        if phase not in VALID_PHASES:
            _fail(f"{ctx}.phase must be one of {sorted(VALID_PHASES)}")
        if not _is_int(iv["stage"]):
            _fail(f"{ctx}.stage must be an integer")
        if phase == "warmup" and iv["stage"] != 0:
            _fail(f"{ctx}.stage must be 0 when phase == 'warmup'")
        if phase in {"settle", "hold"} and iv["stage"] < 1:
            _fail(f"{ctx}.stage must be >= 1 when phase == '{phase}'")
        if not _is_int(iv["clients"]) or iv["clients"] <= 0:
            _fail(f"{ctx}.clients must be a positive integer")
        for ck in ("requests", "ok", "bytes_in"):
            if not _is_int(iv[ck]) or iv[ck] < 0:
                _fail(f"{ctx}.{ck} must be a non-negative integer")
        err_total = _check_errors_dict(iv["errors"], ctx)
        if iv["ok"] + err_total != iv["requests"]:
            _fail(f"{ctx}: ok + errors != requests")
        width_s = float(iv["t_end_s"]) - float(iv["t_s"])
        exp_rps = iv["ok"] / width_s
        if not _is_num(iv["rps"]) or float(iv["rps"]) < 0 or abs(float(iv["rps"]) - exp_rps) > max(0.1, 1e-2 * exp_rps):
            _fail(f"{ctx}.rps ({iv['rps']}) inconsistent with ok/(t_end_s-t_s) ({exp_rps:.3f})")
        _check_latency_dict(iv["latency_ms"], ok_count=iv["ok"], ctx=ctx)

        if phase == "hold":
            acc = hold_by_stage.setdefault(
                iv["stage"],
                {
                    "requests": 0,
                    "ok": 0,
                    "bytes_in": 0,
                    "measured_s": 0.0,
                    "errors": {k: 0 for k in REQUIRED_ERROR_KEYS},
                },
            )
            acc["requests"] += iv["requests"]
            acc["ok"] += iv["ok"]
            acc["bytes_in"] += iv["bytes_in"]
            acc["measured_s"] += width_s
            for k in REQUIRED_ERROR_KEYS:
                acc["errors"][k] += iv["errors"][k]

    for st in summary["stages"]:
        snum = st["stage"]
        if snum not in hold_by_stage:
            _fail(f"stage {snum} has no 'hold' intervals in intervals.jsonl")
        h = hold_by_stage[snum]
        if (
            h["requests"] != st["requests"]
            or h["ok"] != st["ok"]
            or h["bytes_in"] != st["bytes_in"]
            or h["errors"] != st["errors"]
        ):
            _fail(f"stage {snum} summary counts do not match the sum of its 'hold' intervals")
        if abs(h["measured_s"] - float(st["measured_s"])) > 0.05:
            _fail(
                f"stage {snum} measured_s ({st['measured_s']}) does not match sum of hold interval widths ({h['measured_s']:.3f})"
            )
