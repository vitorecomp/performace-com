"""Hand-computed KPI, interpolation, unit, and edge-case tests for export.build_unit."""

from __future__ import annotations

import pytest

from helpers.telemetry.export import build_unit


def _base_scenario(*, think_time_ms: int = 10, p99_ms: float = 50.0, max_error_rate: float = 0.01) -> dict:
    return {
        "name": "plaintext",
        "think_time_ms": think_time_ms,
        "interval_s": 2,
        "settle_s": 2,
        "idle_sample_s": 2,
        "slo": {"p99_ms": p99_ms, "max_error_rate": max_error_rate},
    }


def _base_meta(*, conformance_passed: bool = True, restarts: int = 0, oom_killed: bool = False) -> dict:
    return {
        "unit_id": "t1-plaintext-rust-actix",
        "trial": 1,
        "scenario": "plaintext",
        "candidate": "rust-actix",
        "conformance": [{"name": "hello", "passed": conformance_passed}],
        "start": {"startup_ms": 125.0},
        "stop": {"restarts": restarts, "oom_killed": oom_killed},
    }


def _make_interval(
    t_s: float,
    t_end_s: float,
    ts: float,
    stage: int,
    phase: str,
    clients: int,
    rps: float,
    *,
    p50: float | None = 1.0,
    p99: float | None = 5.0,
    requests: int = 1000,
    errors: dict[str, int] | None = None,
) -> dict:
    err_dict = errors or {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
    err_sum = sum(err_dict.values())
    return {
        "t_s": t_s,
        "t_end_s": t_end_s,
        "ts": ts,
        "stage": stage,
        "phase": phase,
        "clients": clients,
        "requests": requests,
        "ok": max(0, requests - err_sum),
        "errors": err_dict,
        "rps": rps,
        "bytes_in": requests * 100,
        "latency_ms": {
            "p50": p50,
            "p90": p50,
            "p95": p50,
            "p99": p99,
            "p999": p99,
            "max": p99,
            "mean": p50,
        },
    }


def _linear_host_raw(
    ts_points: list[float],
    *,
    sut_vcpus: int = 4,
    lg_vcpus: int = 16,
    sut_user_rate: float = 1.6,       # 40% of 4 vcpus
    sut_sys_rate: float = 0.4,        # 10% of 4 vcpus
    sut_softirq_rate: float = 0.2,    # 5% of 4 vcpus
    sut_irq_rate: float = 0.2,        # 5% of 4 vcpus -> total = 60%
    sut_iowait_rate: float = 0.4,     # excluded from total!
    sut_idle_rate: float = 1.2,       # excluded from total!
    cont_cpu_rate: float = 2.0,       # 50% of 4 vcpus (less than host total!)
    lg_user_rate: float = 4.0,        # 25% of 16 vcpus
    ws_bytes: float = 40_000_000.0,   # 40 MB (1 MB = 1_000_000 B)
    anon_bytes: float = 25_000_000.0, # 25 MB
    rx_bytes_s: float = 1_250_000.0,  # 10.0 Mbps
    tx_bytes_s: float = 2_500_000.0,  # 20.0 Mbps
    throttled_s: float = 0.0,
) -> dict:
    t0 = ts_points[0]
    return {
        "schema_version": 1,
        "start_ts": t0,
        "end_ts": ts_points[-1],
        "scrape_interval_s": 2,
        "sut": {
            "vcpus": sut_vcpus,
            "cpu_seconds": {
                "ts": ts_points,
                "user": [(t - t0) * sut_user_rate for t in ts_points],
                "system": [(t - t0) * sut_sys_rate for t in ts_points],
                "softirq": [(t - t0) * sut_softirq_rate for t in ts_points],
                "irq": [(t - t0) * sut_irq_rate for t in ts_points],
                "iowait": [(t - t0) * sut_iowait_rate for t in ts_points],
                "steal": [0.0 for _ in ts_points],
                "nice": [0.0 for _ in ts_points],
                "idle": [(t - t0) * sut_idle_rate for t in ts_points],
            },
            "container_cpu_seconds": {
                "ts": ts_points,
                "total": [(t - t0) * cont_cpu_rate for t in ts_points],
                "user": [(t - t0) * cont_cpu_rate * 0.8 for t in ts_points],
                "system": [(t - t0) * cont_cpu_rate * 0.2 for t in ts_points],
            },
            "container_memory_bytes": {
                "ts": ts_points,
                "current": [ws_bytes + 5_000_000.0 for _ in ts_points],
                "anon": [anon_bytes for _ in ts_points],
                "working_set": [ws_bytes for _ in ts_points],
                "peak": [ws_bytes + 10_000_000.0 for _ in ts_points],
            },
            "container_pids": {"ts": ts_points, "value": [8.0 for _ in ts_points]},
            "container_throttled_seconds": {
                "ts": ts_points,
                "value": [throttled_s if t > t0 else 0.0 for t in ts_points],
            },
            "net_bytes": {
                "ts": ts_points,
                "rx": [(t - t0) * rx_bytes_s for t in ts_points],
                "tx": [(t - t0) * tx_bytes_s for t in ts_points],
            },
            "tcp_retrans_segs": {"ts": ts_points, "value": [0.0 for _ in ts_points]},
        },
        "loadgen": {
            "vcpus": lg_vcpus,
            "cpu_seconds": {
                "ts": ts_points,
                "user": [(t - t0) * lg_user_rate for t in ts_points],
                "system": [0.0 for _ in ts_points],
                "softirq": [0.0 for _ in ts_points],
                "irq": [0.0 for _ in ts_points],
                "iowait": [0.0 for _ in ts_points],
                "steal": [0.0 for _ in ts_points],
                "nice": [0.0 for _ in ts_points],
                "idle": [(t - t0) * (lg_vcpus - lg_user_rate) for t in ts_points],
            },
        },
    }


def test_build_unit_hand_computed_units_settle_and_percentiles() -> None:
    # Idle samples at t=96, 98 (before load_started_ts=100)
    # Load buckets are at odd timestamps [100..102, 102..104, 104..106, 106..108, 108..110, 110..112]
    # Host scrapes are at EVEN/OFFSET timestamps [96, 98, 101, 103, 105, 107, 109, 111, 113]
    # so every bucket edge requires linear interpolation!
    ts_points = [96.0, 98.0, 101.0, 103.0, 105.0, 107.0, 109.0, 111.0, 113.0]
    host_raw = _linear_host_raw(ts_points)
    # Distinct idle memory (20 MB) vs load working_set (40 MB) and one spike (55 MB) during stage 2 settle
    ws = host_raw["sut"]["container_memory_bytes"]["working_set"]
    ws[0] = 20_000_000.0
    ws[1] = 20_000_000.0
    ws[5] = 55_000_000.0  # t=107 -> inside stage 2 settle [106, 108]

    intervals = [
        _make_interval(0.0, 2.0, 100.0, 0, "warmup", 100, 10_000.0, p99=2.0),
        _make_interval(2.0, 4.0, 102.0, 1, "settle", 500, 40_000.0, p99=999.0),  # settle ignored in stage mean & percentiles
        _make_interval(4.0, 6.0, 104.0, 1, "hold", 500, 48_000.0, p99=10.0),
        _make_interval(6.0, 8.0, 106.0, 2, "settle", 1000, 60_000.0, p99=999.0),
        _make_interval(8.0, 10.0, 108.0, 2, "hold", 1000, 70_000.0, p99=80.0),   # misses SLO (p99=80 > 50)
        _make_interval(10.0, 12.0, 110.0, 2, "hold", 1000, 72_000.0, p99=90.0),
    ]
    # Stage percentiles come verbatim from driver_summary, NOT averaged from interval buckets!
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1,
                "clients": 500,
                "duration_s": 4,
                "measured_s": 2.0,
                "requests": 96_000,
                "ok": 96_000,
                "errors": {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0},
                "error_rate": 0.0,
                "rps": 48_000.0,
                "latency_ms": {"p50": 2.1, "p90": 5.0, "p95": 7.0, "p99": 12.3, "p999": 25.0, "max": 30.0, "mean": 2.5},
            },
            {
                "stage": 2,
                "clients": 1000,
                "duration_s": 6,
                "measured_s": 4.0,
                "requests": 284_000,
                "ok": 284_000,
                "errors": {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0},
                "error_rate": 0.0,
                "rps": 71_000.0,
                "latency_ms": {"p50": 15.0, "p90": 45.0, "p95": 60.0, "p99": 88.8, "p999": 120.0, "max": 150.0, "mean": 20.0},
            },
        ],
    }

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(think_time_ms=10, p99_ms=50.0),
        sut_vcpus=4,
        strict=True,
    )

    assert unit["series"]["t"] == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]
    # CPU: user=40%, system=10%, softirq=5%, irq=5% -> total=60% (iowait & idle excluded!)
    assert unit["series"]["sut_cpu_pct"]["user"] == pytest.approx([40.0] * 6)
    assert unit["series"]["sut_cpu_pct"]["system"] == pytest.approx([10.0] * 6)
    assert unit["series"]["sut_cpu_pct"]["softirq"] == pytest.approx([5.0] * 6)
    assert unit["series"]["sut_cpu_pct"]["total"] == pytest.approx([60.0] * 6)
    assert unit["series"]["sut_container_cpu_pct"] == pytest.approx([50.0] * 6)
    assert unit["series"]["loadgen_cpu_pct"] == pytest.approx([25.0] * 6)
    assert unit["series"]["sut_net_mbps"]["rx"] == pytest.approx([10.0] * 6)
    assert unit["series"]["sut_net_mbps"]["tx"] == pytest.approx([20.0] * 6)
    assert unit["series"]["sut_mem_mb"]["rss"] == pytest.approx([25.0] * 6)

    # Stages exclude settle! Stage 2 hold buckets are [8..10] and [10..12] (ws=40 MB, not the 55 MB settle spike)
    st1, st2 = unit["stages"]
    assert st1["offered_rps"] == pytest.approx(50_000.0)
    assert st1["meets_slo"] is True
    assert st1["latency_ms"]["p99"] == 12.3  # exact driver stage histogram, never averaged
    assert st1["sut_mem_mb"] == pytest.approx(40.0)

    assert st2["offered_rps"] == pytest.approx(100_000.0)
    assert st2["meets_slo"] is False
    assert st2["latency_ms"]["p99"] == 88.8
    assert st2["sut_mem_mb"] == pytest.approx(40.0)  # settle spike at t=107 excluded from hold mean!

    kpis = unit["kpis"]
    assert kpis["max_rps_within_slo"] == 48_000.0
    assert kpis["slo_stage"] == 1
    assert kpis["peak_rps"] == 71_000.0
    assert kpis["peak_stage"] == 2
    assert kpis["latency_ms_at_slo"]["p99"] == 12.3
    assert kpis["latency_ms_at_peak"]["p99"] == 88.8
    assert kpis["cpu_pct_at_slo"] == pytest.approx(60.0)
    assert kpis["cpu_pct_max"] == pytest.approx(60.0)
    assert kpis["mem_mb_idle"] == pytest.approx(20.0)
    assert kpis["mem_mb_at_slo"] == pytest.approx(40.0)
    assert kpis["mem_mb_max"] == pytest.approx(55.0)  # highest sample of the whole unit
    assert kpis["rps_per_vcpu"] == pytest.approx(12_000.0)
    assert kpis["startup_ms"] == 125.0

    assert unit["validity"] == {
        "ok": True,
        "warnings": [],
        "saturated": True,
        "loadgen_cpu_pct_max": pytest.approx(25.0),
        "throttled_s": 0.0,
        "telemetry_complete": True,
        "conformance_passed": True,
        "sut_restarts": 0,
        "oom_killed": False,
    }


def test_build_unit_no_stage_meets_slo_and_null_p99() -> None:
    ts_points = [98.0, 100.0, 102.0, 104.0, 106.0]
    host_raw = _linear_host_raw(ts_points)
    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 10_000.0, p99=120.0),
        _make_interval(2.0, 4.0, 102.0, 2, "hold", 1000, 0.0, p50=None, p99=None, requests=100, errors={"timeout": 100}),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1,
                "clients": 500,
                "duration_s": 2,
                "measured_s": 2.0,
                "requests": 20_000,
                "ok": 20_000,
                "errors": {"timeout": 0},
                "error_rate": 0.0,
                "rps": 10_000.0,
                "latency_ms": {"p50": 50.0, "p99": 120.0},
            },
            {
                "stage": 2,
                "clients": 1000,
                "duration_s": 2,
                "measured_s": 2.0,
                "requests": 100,
                "ok": 0,
                "errors": {"timeout": 100},
                "error_rate": 1.0,
                "rps": 0.0,
                "latency_ms": {"p50": None, "p99": None},
            },
        ],
    }

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(p99_ms=50.0, max_error_rate=0.5),
        sut_vcpus=4,
        strict=True,
    )
    assert unit["stages"][0]["meets_slo"] is False
    assert unit["stages"][1]["meets_slo"] is False  # null p99 is never <= slo.p99_ms
    assert unit["kpis"]["max_rps_within_slo"] is None
    assert unit["kpis"]["slo_stage"] is None
    assert unit["kpis"]["latency_ms_at_slo"] is None
    assert unit["kpis"]["cpu_pct_at_slo"] is None
    assert unit["kpis"]["mem_mb_at_slo"] is None
    assert unit["kpis"]["rps_per_vcpu"] is None
    assert unit["kpis"]["peak_rps"] == 10_000.0
    assert unit["validity"]["saturated"] is True
    assert unit["validity"]["ok"] is True


def test_build_unit_loadgen_limited_stages() -> None:
    # Loadgen at 80% (> 75%) during stage 2
    ts_points = [98.0, 100.0, 102.0, 104.0, 106.0]
    host_raw = _linear_host_raw(ts_points, lg_user_rate=3.2)  # 20% initially
    # Ramp loadgen user CPU at 12.8 cores/s (80% of 16 vcpus) during [102..106]
    # while idle drops correspondingly to 3.2 cores/s so all_modes == 16.0 vcpus.
    lg_user = host_raw["loadgen"]["cpu_seconds"]["user"]
    lg_idle = host_raw["loadgen"]["cpu_seconds"]["idle"]
    # t=98: 0, t=100: 6.4, t=102: 12.8, t=104: 38.4 (+25.6 => 12.8/s = 80%), t=106: 64.0
    lg_user[0], lg_user[1], lg_user[2], lg_user[3], lg_user[4] = 0.0, 6.4, 12.8, 38.4, 64.0
    lg_idle[0], lg_idle[1], lg_idle[2], lg_idle[3], lg_idle[4] = 0.0, 25.6, 51.2, 57.6, 64.0

    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 48_000.0, p99=10.0),
        _make_interval(2.0, 4.0, 102.0, 2, "hold", 1000, 95_000.0, p99=15.0),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 2, "measured_s": 2.0,
                "requests": 96_000, "ok": 96_000, "errors": {}, "error_rate": 0.0,
                "rps": 48_000.0, "latency_ms": {"p99": 10.0},
            },
            {
                "stage": 2, "clients": 1000, "duration_s": 2, "measured_s": 2.0,
                "requests": 190_000, "ok": 190_000, "errors": {}, "error_rate": 0.0,
                "rps": 95_000.0, "latency_ms": {"p99": 15.0},
            },
        ],
    }

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(think_time_ms=10, p99_ms=50.0),
        sut_vcpus=4,
        strict=True,
    )
    assert unit["stages"][0]["loadgen_limited"] is False
    assert unit["stages"][1]["loadgen_limited"] is True
    # Stage 2 is ineligible for peak_rps and max_rps_within_slo!
    assert unit["kpis"]["peak_rps"] == 48_000.0
    assert unit["kpis"]["peak_stage"] == 1
    assert unit["kpis"]["max_rps_within_slo"] == 48_000.0
    assert unit["kpis"]["slo_stage"] == 1
    assert "loadgen_cpu_high" in unit["validity"]["warnings"]
    assert unit["validity"]["loadgen_cpu_pct_max"] == pytest.approx(80.0)


def test_build_unit_not_saturated() -> None:
    ts_points = [98.0, 100.0, 102.0, 104.0]
    host_raw = _linear_host_raw(ts_points, sut_user_rate=1.0, sut_sys_rate=0.2, sut_softirq_rate=0.0, sut_irq_rate=0.0)  # 30% CPU
    intervals = [_make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 48_000.0, p99=5.0)]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 2, "measured_s": 2.0,
                "requests": 96_000, "ok": 96_000, "errors": {}, "error_rate": 0.0,
                "rps": 48_000.0, "latency_ms": {"p99": 5.0},
            }
        ],
    }
    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(think_time_ms=10, p99_ms=50.0),
        sut_vcpus=4,
        strict=True,
    )
    assert unit["validity"]["saturated"] is False
    assert "not_saturated" in unit["validity"]["warnings"]
    assert unit["validity"]["ok"] is True


def test_build_unit_missing_samples_strict_vs_non_strict() -> None:
    # Samples stop at t=102, missing bucket [102..104]; also container_memory_bytes empty
    ts_points = [98.0, 100.0, 102.0]
    host_raw = _linear_host_raw(ts_points)
    host_raw["sut"]["container_memory_bytes"] = {"ts": [], "current": [], "anon": [], "working_set": [], "peak": []}

    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 48_000.0, p99=10.0),
        _make_interval(2.0, 4.0, 102.0, 2, "hold", 1000, 80_000.0, p99=15.0),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 2, "measured_s": 2.0,
                "requests": 96_000, "ok": 96_000, "errors": {}, "error_rate": 0.0,
                "rps": 48_000.0, "latency_ms": {"p99": 10.0},
            },
            {
                "stage": 2, "clients": 1000, "duration_s": 2, "measured_s": 2.0,
                "requests": 160_000, "ok": 160_000, "errors": {}, "error_rate": 0.0,
                "rps": 80_000.0, "latency_ms": {"p99": 15.0},
            },
        ],
    }

    with pytest.raises(ValueError, match="strict"):
        build_unit(
            _base_meta(),
            driver_summary,
            intervals,
            host_raw,
            _base_scenario(),
            sut_vcpus=4,
            strict=True,
        )

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(),
        sut_vcpus=4,
        strict=False,
    )
    # Missing values MUST be None (null), never silent 0!
    assert unit["series"]["sut_cpu_pct"]["total"][0] == pytest.approx(60.0)
    assert unit["series"]["sut_cpu_pct"]["total"][1] is None
    assert unit["series"]["sut_mem_mb"]["working_set"] == [None, None]
    assert unit["stages"][1]["sut_cpu_pct"] is None
    assert unit["kpis"]["mem_mb_idle"] is None
    assert unit["kpis"]["mem_mb_at_slo"] is None
    assert unit["kpis"]["mem_mb_max"] is None
    assert unit["validity"]["telemetry_complete"] is False
    assert unit["validity"]["ok"] is False
    assert "telemetry_incomplete" in unit["validity"]["warnings"]


def test_build_unit_counter_reset() -> None:
    # Counter increases at 2.0 cpu-s/s (50% of 4 vcpus) for user, with a reset between t=102 and t=104:
    # t=100: 100.0, t=102: 104.0 (+4.0), t=104: 2.0 (reset to 0 at t=103, +2.0 => total delta +2.0 or if reset right at t=102 => +4.0)
    # Using standard reset assumption (reset to 0 => delta = val_after = 2.0 over [102, 104], then +4.0 over [104, 106])
    ts_points = [100.0, 102.0, 104.0, 106.0]
    host_raw = _linear_host_raw(
        ts_points,
        sut_user_rate=2.0,
        sut_sys_rate=0.0,
        sut_softirq_rate=0.0,
        sut_irq_rate=0.0,
        sut_iowait_rate=0.4,
        sut_idle_rate=1.6,
    )
    host_raw["sut"]["cpu_seconds"]["user"] = [100.0, 104.0, 2.0, 6.0]

    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 48_000.0, p99=10.0),
        _make_interval(2.0, 4.0, 102.0, 1, "hold", 500, 48_000.0, p99=10.0),
        _make_interval(4.0, 6.0, 104.0, 1, "hold", 500, 48_000.0, p99=10.0),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 6, "measured_s": 6.0,
                "requests": 288_000, "ok": 288_000, "errors": {}, "error_rate": 0.0,
                "rps": 48_000.0, "latency_ms": {"p99": 10.0},
            }
        ],
    }

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    # [100,102]: delta 4.0 / (2*4) = 50%
    # [102,104]: reset delta 2.0 / (2*4) = 25% (never negative!)
    # [104,106]: delta 4.0 / (2*4) = 50%
    assert unit["series"]["sut_cpu_pct"]["user"] == pytest.approx([50.0, 25.0, 50.0])


def test_build_unit_all_warnings_and_think_time_zero() -> None:
    ts_points = [98.0, 100.0, 102.0]
    host_raw = _linear_host_raw(ts_points, throttled_s=0.25)
    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 1000.0, p99=10.0, requests=100, errors={"http_5xx": 10}),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 2, "measured_s": 2.0,
                "requests": 100, "ok": 90, "errors": {"http_5xx": 10}, "error_rate": 0.10,
                "rps": 45.0, "latency_ms": {"p99": 10.0},
            }
        ],
    }
    unit = build_unit(
        _base_meta(conformance_passed=False, restarts=1, oom_killed=True),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(think_time_ms=0, max_error_rate=0.01),
        sut_vcpus=4,
        strict=True,
    )
    assert unit["stages"][0]["offered_rps"] is None
    assert unit["validity"]["ok"] is False
    warnings = set(unit["validity"]["warnings"])
    assert {"errors_above_slo", "cpu_throttled", "sut_restarted", "oom_killed"} <= warnings


def _multi_stage_unit(
    stage_specs: list[tuple[int, float, float, float, float]],
    *,
    think_time_ms: int = 10,
    p99_ms: float = 100.0,
) -> dict:
    """Build a unit from (clients, rps, p99, sut_cpu_pct, lg_cpu_pct) per 2s stage."""
    ts_points = [98.0]
    sut_user_cum = [0.0]
    sut_idle_cum = [0.0]
    lg_user_cum = [0.0]
    lg_idle_cum = [0.0]
    intervals = []
    stages = []

    t_cur = 100.0
    t_rel = 0.0
    for idx, (clients, rps, p99, sut_pct, lg_pct) in enumerate(stage_specs, start=1):
        dt = 2.0
        ts_points.append(t_cur)
        if idx == 1:
            # First point at t=100
            sut_user_cum.append(0.0)
            sut_idle_cum.append(0.0)
            lg_user_cum.append(0.0)
            lg_idle_cum.append(0.0)
        ts_points_next = t_cur + dt
        sut_u_rate = (sut_pct / 100.0) * 4.0
        lg_u_rate = (lg_pct / 100.0) * 16.0
        sut_user_cum.append(sut_user_cum[-1] + sut_u_rate * dt)
        sut_idle_cum.append(sut_idle_cum[-1] + (4.0 - sut_u_rate) * dt)
        lg_user_cum.append(lg_user_cum[-1] + lg_u_rate * dt)
        lg_idle_cum.append(lg_idle_cum[-1] + (16.0 - lg_u_rate) * dt)

        intervals.append(
            _make_interval(t_rel, t_rel + dt, t_cur, idx, "hold", clients, rps, p99=p99)
        )
        stages.append({
            "stage": idx,
            "clients": clients,
            "duration_s": 2,
            "measured_s": 2.0,
            "requests": int(rps * dt),
            "ok": int(rps * dt),
            "errors": {},
            "error_rate": 0.0,
            "rps": rps,
            "latency_ms": {"p50": p99 * 0.5, "p99": p99},
        })
        t_cur = ts_points_next
        t_rel += dt

    # Ensure ts_points matches cumulative arrays (remove duplicate t=100)
    ts_points = [98.0, 100.0] + [100.0 + 2.0 * i for i in range(1, len(stage_specs) + 1)]
    sut_user_cum = [0.0] + sut_user_cum[1:]
    sut_idle_cum = [0.0] + sut_idle_cum[1:]
    lg_user_cum = [0.0] + lg_user_cum[1:]
    lg_idle_cum = [0.0] + lg_idle_cum[1:]

    host_raw = _linear_host_raw(ts_points)
    host_raw["sut"]["cpu_seconds"]["user"] = sut_user_cum
    host_raw["sut"]["cpu_seconds"]["system"] = [0.0 for _ in ts_points]
    host_raw["sut"]["cpu_seconds"]["softirq"] = [0.0 for _ in ts_points]
    host_raw["sut"]["cpu_seconds"]["irq"] = [0.0 for _ in ts_points]
    host_raw["sut"]["cpu_seconds"]["iowait"] = [0.0 for _ in ts_points]
    host_raw["sut"]["cpu_seconds"]["idle"] = sut_idle_cum
    host_raw["loadgen"]["cpu_seconds"]["user"] = lg_user_cum
    host_raw["loadgen"]["cpu_seconds"]["idle"] = lg_idle_cum

    return build_unit(
        _base_meta(),
        {"load_started_ts": 100.0, "stages": stages},
        intervals,
        host_raw,
        _base_scenario(think_time_ms=think_time_ms, p99_ms=p99_ms),
        sut_vcpus=4,
        strict=True,
    )


def test_saturated_linear_growth_constant_40ms_latency_not_saturated() -> None:
    # Closed-loop: think_time=10 ms, constant 40 ms latency => rps = clients / 0.05 = 20 * clients
    # (only 20% of offered_rps = 100 * clients, which used to trip <90% offered_rps!)
    unit = _multi_stage_unit([
        (500, 10_000.0, 40.0, 15.0, 10.0),
        (1000, 20_000.0, 40.0, 30.0, 15.0),
        (1500, 30_000.0, 40.0, 45.0, 20.0),
        (2000, 40_000.0, 40.0, 60.0, 25.0),
    ])
    assert unit["validity"]["saturated"] is False
    assert "not_saturated" in unit["validity"]["warnings"]


def test_saturated_branch_1_slo_peak_not_last_stage_of_e() -> None:
    # All stages meet SLO, but RPS dipped at the last eligible stage (so slo_stage != last of E)
    unit_dip = _multi_stage_unit([
        (500, 20_000.0, 10.0, 40.0, 10.0),
        (1000, 40_000.0, 20.0, 70.0, 20.0),
        (1500, 38_000.0, 30.0, 80.0, 25.0),  # meets SLO, lower RPS than stage 2
    ])
    assert unit_dip["kpis"]["slo_stage"] == 2
    assert unit_dip["validity"]["saturated"] is True

    # If the final stage is loadgen_limited, E excludes it; last of E is stage 2 (peak SLO) => NOT saturated
    unit_lg_tail = _multi_stage_unit([
        (500, 20_000.0, 10.0, 30.0, 10.0),
        (1000, 40_000.0, 20.0, 50.0, 20.0),
        (2000, 35_000.0, 120.0, 45.0, 85.0),  # excluded from E (loadgen > 75%)
    ])
    assert unit_lg_tail["validity"]["saturated"] is False


def test_saturated_branch_2_sut_cpu_at_or_above_95() -> None:
    # Meets SLO, linear RPS growth, no plateau, but SUT CPU >= 95% in E
    unit = _multi_stage_unit([
        (500, 20_000.0, 10.0, 50.0, 10.0),
        (1000, 40_000.0, 15.0, 95.0, 20.0),
    ])
    assert unit["validity"]["saturated"] is True


def test_saturated_branch_3_throughput_plateau_uses_latest_ref() -> None:
    # last clients = 2000 -> 0.8 * 2000 = 1600 -> latest ref in E[:-1] with clients <= 1600 is stage 3 (1500)
    # rps(stage 4) = 51_000 < 1.05 * 50_000 (52_500) => plateau => saturated!
    unit_plateau = _multi_stage_unit([
        (500, 20_000.0, 10.0, 30.0, 10.0),
        (1000, 40_000.0, 15.0, 55.0, 15.0),
        (1500, 50_000.0, 20.0, 75.0, 20.0),
        (2000, 51_000.0, 25.0, 85.0, 25.0),
    ])
    assert unit_plateau["validity"]["saturated"] is True

    # Growth >= 5% over ref (53_000 >= 1.05 * 50_000 = 52_500) => NOT saturated
    unit_growing = _multi_stage_unit([
        (500, 20_000.0, 10.0, 30.0, 10.0),
        (1000, 40_000.0, 15.0, 55.0, 15.0),
        (1500, 50_000.0, 20.0, 75.0, 20.0),
        (2000, 53_000.0, 25.0, 85.0, 25.0),
    ])
    assert unit_growing["validity"]["saturated"] is False


def test_saturated_empty_e_is_false() -> None:
    unit = _multi_stage_unit([
        (500, 20_000.0, 10.0, 30.0, 80.0),
        (1000, 25_000.0, 20.0, 40.0, 90.0),
    ])
    assert unit["validity"]["saturated"] is False
    assert "not_saturated" in unit["validity"]["warnings"]


def test_offered_rps_prefers_think_time_ms_actual_with_fallback() -> None:
    ts_points = [98.0, 100.0, 102.0, 104.0, 106.0]
    host_raw = _linear_host_raw(ts_points)
    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 25_000.0, p99=10.0),
        _make_interval(2.0, 4.0, 102.0, 2, "hold", 1000, 40_000.0, p99=15.0),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1,
                "clients": 500,
                "duration_s": 2,
                "measured_s": 2.0,
                "requests": 50_000,
                "ok": 50_000,
                "errors": {},
                "error_rate": 0.0,
                "rps": 25_000.0,
                "think_time_ms_actual": 12.5,
                "latency_ms": {"p99": 10.0},
            },
            {
                "stage": 2,
                "clients": 1000,
                "duration_s": 2,
                "measured_s": 2.0,
                "requests": 80_000,
                "ok": 80_000,
                "errors": {},
                "error_rate": 0.0,
                "rps": 40_000.0,
                "latency_ms": {"p99": 15.0},
            },
        ],
    }
    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(think_time_ms=10),
        sut_vcpus=4,
        strict=True,
    )
    # Stage 1 uses think_time_ms_actual = 12.5 ms -> 500 / 0.0125 = 40_000.0
    assert unit["stages"][0]["offered_rps"] == pytest.approx(40_000.0)
    # Stage 2 falls back to scenario think_time_ms = 10 ms -> 1000 / 0.01 = 100_000.0
    assert unit["stages"][1]["offered_rps"] == pytest.approx(100_000.0)


def test_deliberately_late_reads_use_read_ts_and_fallback() -> None:
    # Prometheus scrape timestamps are on the 2s grid [98, 100, 102, 104, 106],
    # but the exporter read at t=102.9 (0.9s late!) while running steady 50% host CPU
    # (2.0 busy/s, 2.0 idle/s), 40% container CPU (1.6/s), 10 Mbps rx (1.25 MB/s), 25% loadgen.
    scrape_ts = [98.0, 100.0, 102.0, 104.0, 106.0]
    read_ts = [98.0, 100.0, 102.9, 104.0, 106.0]
    host_raw = _linear_host_raw(
        read_ts,
        sut_user_rate=1.6,
        sut_sys_rate=0.4,
        sut_softirq_rate=0.0,
        sut_irq_rate=0.0,
        sut_iowait_rate=0.0,
        sut_idle_rate=2.0,
        cont_cpu_rate=1.6,
        lg_user_rate=4.0,
        rx_bytes_s=1_250_000.0,
    )
    # Overwrite ts with the distorted Prometheus grid timestamps while keeping read_ts exact
    for section in (
        host_raw["sut"]["cpu_seconds"],
        host_raw["sut"]["container_cpu_seconds"],
        host_raw["sut"]["container_memory_bytes"],
        host_raw["sut"]["net_bytes"],
        host_raw["loadgen"]["cpu_seconds"],
    ):
        section["ts"] = list(scrape_ts)
    for section in (
        host_raw["sut"]["cpu_seconds"],
        host_raw["sut"]["container_cpu_seconds"],
        host_raw["sut"]["net_bytes"],
        host_raw["loadgen"]["cpu_seconds"],
    ):
        section["read_ts"] = list(read_ts)

    intervals = [
        _make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 20_000.0, p99=10.0),
        _make_interval(2.0, 4.0, 102.0, 1, "hold", 500, 20_000.0, p99=10.0),
    ]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 4, "measured_s": 4.0,
                "requests": 80_000, "ok": 80_000, "errors": {}, "error_rate": 0.0,
                "rps": 20_000.0, "latency_ms": {"p99": 10.0},
            }
        ],
    }

    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert unit["series"]["sut_cpu_pct"]["total"] == pytest.approx([50.0, 50.0])
    assert unit["series"]["sut_container_cpu_pct"] == pytest.approx([40.0, 40.0])
    assert unit["series"]["sut_net_mbps"]["rx"] == pytest.approx([10.0, 10.0])
    assert unit["series"]["loadgen_cpu_pct"] == pytest.approx([25.0, 25.0])
    assert "cpu_accounting_inconsistent" not in unit["validity"]["warnings"]

    # Without read_ts: self-normalizing fallback (busy / all_modes) STILL recovers 50% host CPU!
    for section in (
        host_raw["sut"]["cpu_seconds"],
        host_raw["sut"]["container_cpu_seconds"],
        host_raw["sut"]["net_bytes"],
        host_raw["loadgen"]["cpu_seconds"],
    ):
        section.pop("read_ts")
    unit_fallback = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert unit_fallback["series"]["sut_cpu_pct"]["total"] == pytest.approx([50.0, 50.0])
    # Stage mean of all_modes over [100, 104] averages 4.000 CPUs -> no stage-level inconsistency
    assert "cpu_accounting_inconsistent" not in unit_fallback["validity"]["warnings"]


def test_cpu_accounting_inconsistent_warning_and_self_normalization() -> None:
    # Mimic GCP Run 1 stage 6: all_modes sums to 3.52 CPUs (< 97% of 4 vCPUs),
    # raw host busy = 2.23 CPUs (55.75%), container = 2.49 CPUs (62.25%).
    # Self-normalizing gives 2.23 / 3.52 = 63.35% (> container 62.25%) + warning!
    ts_points = [98.0, 100.0, 102.0, 104.0, 106.0]
    host_raw = _linear_host_raw(
        ts_points,
        sut_user_rate=1.23,
        sut_sys_rate=0.50,
        sut_softirq_rate=0.50,
        sut_irq_rate=0.0,
        sut_iowait_rate=0.0,
        sut_idle_rate=1.29,  # sum = 3.52 (< 3.88 = 97% of 4)
        cont_cpu_rate=2.49,
    )
    host_raw["sut"]["cpu_seconds"]["read_ts"] = list(ts_points)
    intervals = [_make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 20_000.0, p99=10.0)]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 2, "measured_s": 2.0,
                "requests": 40_000, "ok": 40_000, "errors": {}, "error_rate": 0.0,
                "rps": 20_000.0, "latency_ms": {"p99": 10.0},
            }
        ],
    }
    unit = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_raw,
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert "cpu_accounting_inconsistent" in unit["validity"]["warnings"]
    assert unit["validity"]["ok"] is True
    assert unit["stages"][0]["sut_cpu_pct"] == pytest.approx((2.23 / 3.52) * 100.0)
    assert unit["stages"][0]["sut_cpu_pct"] > unit["stages"][0]["sut_container_cpu_pct"]

    # Within 3% (e.g. 3.90 CPUs = -2.5% of 4 vCPUs) -> no warning
    host_ok = _linear_host_raw(
        ts_points,
        sut_user_rate=1.6,
        sut_sys_rate=0.4,
        sut_softirq_rate=0.0,
        sut_irq_rate=0.0,
        sut_iowait_rate=0.0,
        sut_idle_rate=1.90,  # sum = 3.90 (2.5% off 4.0)
    )
    host_ok["sut"]["cpu_seconds"]["read_ts"] = list(ts_points)
    unit_ok = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        host_ok,
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert "cpu_accounting_inconsistent" not in unit_ok["validity"]["warnings"]


def test_cpu_throttled_warning_requires_one_percent_of_measured_time() -> None:
    ts_points = [98.0, 100.0, 102.0, 104.0]
    intervals = [_make_interval(0.0, 2.0, 100.0, 1, "hold", 500, 20_000.0, p99=10.0)]
    driver_summary = {
        "load_started_ts": 100.0,
        "stages": [
            {
                "stage": 1, "clients": 500, "duration_s": 20, "measured_s": 20.0,
                "requests": 400_000, "ok": 400_000, "errors": {}, "error_rate": 0.0,
                "rps": 20_000.0, "latency_ms": {"p99": 10.0},
            }
        ],
    }

    # 0.18s / 20.0s = 0.9% < 1% -> throttled_s reported, warning NOT raised
    unit_below = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        _linear_host_raw(ts_points, throttled_s=0.18),
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert unit_below["validity"]["throttled_s"] == pytest.approx(0.18)
    assert "cpu_throttled" not in unit_below["validity"]["warnings"]

    # 0.20s / 20.0s = 1.0% >= 1% -> warning raised
    unit_at = build_unit(
        _base_meta(),
        driver_summary,
        intervals,
        _linear_host_raw(ts_points, throttled_s=0.20),
        _base_scenario(),
        sut_vcpus=4,
        strict=True,
    )
    assert unit_at["validity"]["throttled_s"] == pytest.approx(0.20)
    assert "cpu_throttled" in unit_at["validity"]["warnings"]
