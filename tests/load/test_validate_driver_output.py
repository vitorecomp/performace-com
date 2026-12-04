"""Unit tests for contract 8.2 driver output validation."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from helpers.common.jsonio import write_json, write_jsonl
from helpers.load.drivers import DriverValidationError, validate_driver_output


def _valid_outputs() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    zero_err = {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
    lat = {
        "p50": 0.41,
        "p90": 0.80,
        "p95": 1.02,
        "p99": 2.20,
        "p999": 5.10,
        "max": 9.93,
        "mean": 0.52,
    }
    intervals = [
        {
            "t_s": 0.0,
            "t_end_s": 1.0,
            "ts": 1764818100.0,
            "stage": 0,
            "phase": "warmup",
            "clients": 8,
            "requests": 500,
            "ok": 500,
            "errors": dict(zero_err),
            "rps": 500.0,
            "bytes_in": 65000,
            "latency_ms": dict(lat),
        },
        {
            "t_s": 1.0,
            "t_end_s": 2.0,
            "ts": 1764818101.0,
            "stage": 1,
            "phase": "settle",
            "clients": 16,
            "requests": 900,
            "ok": 900,
            "errors": dict(zero_err),
            "rps": 900.0,
            "bytes_in": 117000,
            "latency_ms": dict(lat),
        },
        {
            "t_s": 2.0,
            "t_end_s": 3.0,
            "ts": 1764818102.0,
            "stage": 1,
            "phase": "hold",
            "clients": 16,
            "requests": 1000,
            "ok": 999,
            "errors": {**zero_err, "timeout": 1},
            "rps": 999.0,
            "bytes_in": 129870,
            "latency_ms": dict(lat),
        },
        {
            "t_s": 3.0,
            "t_end_s": 4.0,
            "ts": 1764818103.0,
            "stage": 1,
            "phase": "hold",
            "clients": 16,
            "requests": 1000,
            "ok": 1000,
            "errors": dict(zero_err),
            "rps": 1000.0,
            "bytes_in": 130000,
            "latency_ms": dict(lat),
        },
    ]
    summary = {
        "driver": "ramp-http",
        "driver_version": "0.1.0",
        "load_model": "closed-loop",
        "started_at": "2026-12-04T00:00:00.000Z",
        "finished_at": "2026-12-04T00:00:04.000Z",
        "load_started_ts": 1764818100.0,
        "config": {"stages": [{"clients": 16, "duration_s": 3}]},
        "stages": [
            {
                "stage": 1,
                "clients": 16,
                "duration_s": 3.0,
                "measured_s": 2.0,
                "requests": 2000,
                "ok": 1999,
                "errors": {**zero_err, "timeout": 1},
                "error_rate": 0.0005,
                "rps": 999.5,
                "bytes_in": 259870,
                "latency_ms": dict(lat),
            }
        ],
        "totals": {
            "requests": 2000,
            "ok": 1999,
            "errors": {**zero_err, "timeout": 1},
            "error_rate": 0.0005,
            "measured_s": 2.0,
        },
        "response_sample": {"status": 200, "headers_bytes": 117, "body_bytes": 13},
    }
    return summary, intervals


def _write_pair(out_dir: Path, summary: dict[str, Any], intervals: list[dict[str, Any]]) -> None:
    write_json(out_dir / "summary.json", summary)
    write_jsonl(out_dir / "intervals.jsonl", intervals)


def test_valid_output_passes(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    _write_pair(tmp_path, summary, intervals)
    validate_driver_output(tmp_path)


def test_all_timeouts_with_null_latencies_and_null_sample_passes(tmp_path: Path) -> None:
    null_lat = {k: None for k in ("p50", "p90", "p95", "p99", "p999", "max", "mean")}
    err = {"timeout": 10, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
    intervals = [
        {
            "t_s": 0.0,
            "t_end_s": 1.0,
            "ts": 1764818100.0,
            "stage": 1,
            "phase": "hold",
            "clients": 4,
            "requests": 10,
            "ok": 0,
            "errors": dict(err),
            "rps": 0.0,
            "bytes_in": 0,
            "latency_ms": dict(null_lat),
        }
    ]
    summary = {
        "driver": "ramp-http",
        "driver_version": "0.1.0",
        "load_model": "closed-loop",
        "started_at": "2026-12-04T00:00:00.000Z",
        "finished_at": "2026-12-04T00:00:01.000Z",
        "load_started_ts": 1764818100.0,
        "config": {},
        "stages": [
            {
                "stage": 1,
                "clients": 4,
                "duration_s": 1.0,
                "measured_s": 1.0,
                "requests": 10,
                "ok": 0,
                "errors": dict(err),
                "error_rate": 1.0,
                "rps": 0.0,
                "bytes_in": 0,
                "latency_ms": dict(null_lat),
            }
        ],
        "totals": {
            "requests": 10,
            "ok": 0,
            "errors": dict(err),
            "error_rate": 1.0,
            "measured_s": 1.0,
        },
        "response_sample": None,
    }
    _write_pair(tmp_path, summary, intervals)
    validate_driver_output(tmp_path)


def test_rejects_missing_files(tmp_path: Path) -> None:
    with pytest.raises(DriverValidationError, match="Missing required"):
        validate_driver_output(tmp_path)


def test_rejects_silent_zero_latency_when_ok_is_zero(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    zero_lat = {k: 0.0 for k in ("p50", "p90", "p95", "p99", "p999", "max", "mean")}
    err = {"timeout": 10, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
    intervals = [
        {
            **intervals[2],
            "t_s": 0.0,
            "t_end_s": 1.0,
            "requests": 10,
            "ok": 0,
            "errors": err,
            "rps": 0.0,
            "bytes_in": 0,
            "latency_ms": zero_lat,
        }
    ]
    summary["stages"][0].update(
        {
            "duration_s": 1.0,
            "measured_s": 1.0,
            "requests": 10,
            "ok": 0,
            "errors": err,
            "error_rate": 1.0,
            "rps": 0.0,
            "bytes_in": 0,
            "latency_ms": zero_lat,
        }
    )
    summary["totals"].update(
        {"requests": 10, "ok": 0, "errors": err, "error_rate": 1.0, "measured_s": 1.0}
    )
    summary["response_sample"] = None
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="must be null when ok == 0"):
        validate_driver_output(tmp_path)


def test_rejects_non_monotonic_percentiles(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    summary["stages"][0]["latency_ms"]["p99"] = 0.5  # < p95 (1.02)
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="not monotonic"):
        validate_driver_output(tmp_path)


def test_rejects_missing_closed_loop_load_model_for_ramp_http(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    del summary["load_model"]
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="load_model='closed-loop'"):
        validate_driver_output(tmp_path)


def test_rejects_rps_including_errors(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    # 50% errors: ok=1000, errors=1000 -> true rps is 500, NOT 1000!
    summary["stages"][0]["ok"] = 1000
    summary["stages"][0]["errors"]["timeout"] = 1000
    summary["stages"][0]["error_rate"] = 0.5
    summary["stages"][0]["rps"] = 1000.0  # WRONG: counts requests instead of ok
    summary["totals"]["ok"] = 1000
    summary["totals"]["errors"]["timeout"] = 1000
    summary["totals"]["error_rate"] = 0.5
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="rps.*inconsistent"):
        validate_driver_output(tmp_path)


def test_rejects_hold_interval_mismatch_with_stage_summary(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    bad_intervals = copy.deepcopy(intervals)
    bad_intervals[3]["ok"] = 998
    bad_intervals[3]["requests"] = 998
    bad_intervals[3]["rps"] = 998.0
    _write_pair(tmp_path, summary, bad_intervals)
    with pytest.raises(DriverValidationError, match="do not match the sum of its 'hold' intervals"):
        validate_driver_output(tmp_path)


def test_rejects_overlapping_interval_timestamps(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    intervals[3]["t_s"] = 2.5  # overlaps previous t_end_s=3.0
    intervals[3]["t_end_s"] = 3.5
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="overlaps previous"):
        validate_driver_output(tmp_path)


def test_rejects_warmup_with_nonzero_stage(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    intervals[0]["stage"] = 1
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="must be 0 when phase == 'warmup'"):
        validate_driver_output(tmp_path)


def test_accepts_and_validates_think_time_ms_actual(tmp_path: Path) -> None:
    summary, intervals = _valid_outputs()
    summary["stages"][0]["think_time_ms_actual"] = 10.012
    _write_pair(tmp_path, summary, intervals)
    validate_driver_output(tmp_path)

    summary["stages"][0]["think_time_ms_actual"] = None
    _write_pair(tmp_path, summary, intervals)
    validate_driver_output(tmp_path)

    summary["stages"][0]["think_time_ms_actual"] = -1.0
    _write_pair(tmp_path, summary, intervals)
    with pytest.raises(DriverValidationError, match="think_time_ms_actual"):
        validate_driver_output(tmp_path)
