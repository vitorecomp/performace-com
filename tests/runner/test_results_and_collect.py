"""Tests for bus collection (trial markers only), build_run, verdicts, and register rules."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from helpers.common.bus import FileBus
from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, write_json, write_jsonl
from helpers.runner import cli
from helpers.runner.collect import (
    collect_from_bus,
    download_bus_diagnostics,
    download_run_raw_files,
    has_complete_collected_cache,
)
from helpers.runner.results import build_run, register


def _sample_job(
    *,
    provider: str = "gcp",
    profile: str = "full",
    dirty: bool = False,
    trials: int = 1,
) -> dict:
    return {
        "schema_version": 1,
        "run_id": "20261204-031500-abc1234",
        "provider": provider,
        "profile": profile,
        "git": {"commit": "a" * 40, "dirty": dirty},
        "trials": trials,
        "benchmark": {
            "slug": "demo-http",
            "title": "Demo",
            "summary": "Summary",
            "question": "Which is faster?",
            "tags": ["http"],
            "inspired_by": None,
        },
        "topology": {
            "kind": "vm-pair",
            "arch": "amd64",
            "hosts": {
                "sut": {"machine_type": "c4-standard-4"},
                "loadgen": {"machine_type": "c4-standard-16"},
            },
        },
        "sut": {
            "execution": "container",
            "port": 8080,
            "resources": {"cpus": 4, "memory_mb": 8192},
        },
        "candidates": [
            {
                "name": "cand-a",
                "display_name": "Cand A",
                "language": "Rust",
                "language_version": "1.83",
                "framework": "actix",
                "framework_version": "4.9",
                "color": "#0d7674",
                "tuning": {"workers": "4"},
            },
            {
                "name": "cand-b",
                "display_name": "Cand B",
                "language": "Zig",
                "language_version": "0.15.2",
                "framework": "zzz",
                "framework_version": "0.1",
                "color": "#d97706",
                "tuning": {"workers": "4"},
            },
        ],
        "parity": [],
        "scenarios": [
            {
                "name": "plaintext",
                "title": "Plaintext",
                "description": "GET /hello",
                "driver": "ramp-http",
                "think_time_ms": 10,
                "interval_s": 2,
                "settle_s": 2,
                "slo": {"p99_ms": 100, "max_error_rate": 0.001},
            }
        ],
        "units": [],
    }


def _populate_unit_on_bus(
    bus: FileBus,
    *,
    epoch: int,
    unit_id: str,
    trial: int,
    candidate: str,
    rps_s1: float,
    rps_s2: float,
    p99_s2: float,
    tmp_path: Path,
) -> None:
    prefix = f"units/e{epoch}/{unit_id}"
    drv_summary = {
        "driver": "ramp-http",
        "driver_version": "0.1.0",
        "load_started_ts": 1000.0,
        "stages": [
            {
                "stage": 1,
                "clients": 100,
                "duration_s": 6,
                "measured_s": 4.0,
                "requests": int(rps_s1 * 4),
                "ok": int(rps_s1 * 4),
                "errors": {},
                "error_rate": 0.0,
                "rps": rps_s1,
                "latency_ms": {"p50": 2.0, "p90": 5.0, "p95": 8.0, "p99": 12.0, "p999": 20.0, "max": 30.0, "mean": 2.5},
            },
            {
                "stage": 2,
                "clients": 5000,
                "duration_s": 6,
                "measured_s": 4.0,
                "requests": int(rps_s2 * 4),
                "ok": int(rps_s2 * 4),
                "errors": {},
                "error_rate": 0.0,
                "rps": rps_s2,
                "latency_ms": {"p50": 5.0, "p90": 20.0, "p95": 40.0, "p99": p99_s2, "p999": p99_s2 * 1.5, "max": p99_s2 * 2, "mean": 10.0},
            },
        ],
        "response_sample": {"status": 200, "headers_bytes": 100, "body_bytes": 13},
    }
    intervals = [
        {
            "t_s": 0.0, "t_end_s": 2.0, "ts": 1000.0, "stage": 1, "phase": "settle",
            "clients": 100, "requests": int(rps_s1 * 2), "ok": int(rps_s1 * 2),
            "rps": rps_s1, "latency_ms": {"p50": 2.0, "p90": 5.0, "p95": 8.0, "p99": 12.0, "p999": 20.0},
        },
        {
            "t_s": 2.0, "t_end_s": 4.0, "ts": 1002.0, "stage": 1, "phase": "hold",
            "clients": 100, "requests": int(rps_s1 * 2), "ok": int(rps_s1 * 2),
            "rps": rps_s1, "latency_ms": {"p50": 2.0, "p90": 5.0, "p95": 8.0, "p99": 12.0, "p999": 20.0},
        },
        {
            "t_s": 4.0, "t_end_s": 6.0, "ts": 1004.0, "stage": 2, "phase": "hold",
            "clients": 5000, "requests": int(rps_s2 * 2), "ok": int(rps_s2 * 2),
            "rps": rps_s2, "latency_ms": {"p50": 5.0, "p90": 20.0, "p95": 40.0, "p99": p99_s2, "p999": p99_s2 * 1.5},
        },
    ]
    host_raw = {
        "schema_version": 1,
        "start_ts": 998.0,
        "end_ts": 1008.0,
        "scrape_interval_s": 2,
        "sut": {
            "vcpus": 4,
            "cpu_seconds": {
                "ts": [998.0, 1000.0, 1002.0, 1004.0, 1006.0, 1008.0],
                "user": [0.0, 4.0, 8.0, 12.0, 18.0, 24.0],
                "system": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0],
                "softirq": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
                "irq": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "iowait": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "steal": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "nice": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "idle": [0.0, 2.8, 5.6, 8.4, 9.2, 10.0],
            },
            "container_cpu_seconds": {
                "ts": [998.0, 1000.0, 1002.0, 1004.0, 1006.0, 1008.0],
                "total": [0.0, 4.0, 8.0, 12.0, 18.0, 24.0],
            },
            "container_memory_bytes": {
                "ts": [999.0, 1001.0, 1003.0, 1005.0, 1007.0],
                "working_set": [20_000_000.0, 25_000_000.0, 30_000_000.0, 40_000_000.0, 40_000_000.0],
                "anon": [15_000_000.0, 20_000_000.0, 25_000_000.0, 35_000_000.0, 35_000_000.0],
            },
            "net_bytes": {
                "ts": [998.0, 1000.0, 1002.0, 1004.0, 1006.0, 1008.0],
                "rx": [0.0, 2_000_000.0, 4_000_000.0, 6_000_000.0, 8_000_000.0, 10_000_000.0],
                "tx": [0.0, 4_000_000.0, 8_000_000.0, 12_000_000.0, 16_000_000.0, 20_000_000.0],
            },
            "container_throttled_seconds": {
                "ts": [998.0, 1000.0, 1002.0, 1004.0, 1006.0, 1008.0],
                "value": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            },
        },
        "loadgen": {
            "vcpus": 16,
            "cpu_seconds": {
                "ts": [998.0, 1000.0, 1002.0, 1004.0, 1006.0, 1008.0],
                "user": [0.0, 4.0, 8.0, 12.0, 16.0, 20.0],
                "system": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0],
                "softirq": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "irq": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "iowait": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "steal": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "nice": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "idle": [0.0, 27.0, 54.0, 81.0, 108.0, 135.0],
            },
        },
    }
    bus.put_json(f"{prefix}/driver/summary.json", drv_summary)
    jl_path = tmp_path / f"{epoch}-{unit_id}.jsonl"
    write_jsonl(jl_path, intervals)
    bus.put_file(f"{prefix}/driver/intervals.jsonl", jl_path)
    bus.put_json(f"{prefix}/host_raw.json", host_raw)
    bus.put_json(
        f"{prefix}/unit.json",
        {
            "unit_id": unit_id,
            "trial": trial,
            "scenario": "plaintext",
            "candidate": candidate,
            "epoch": epoch,
            "conformance": {"ok": True},
            "start": {"startup_ms": 42.0},
            "stop": {"restarts": 0, "oom_killed": False},
            "status": "ok",
        },
    )


def test_collect_only_trial_marker_units_across_epochs(tmp_path: Path) -> None:
    bus = FileBus(tmp_path / "bus")
    job = _sample_job(provider="gcp", profile="full", trials=2)

    # Epoch 1 completes trial 1, then starts partial t2 before preemption
    _populate_unit_on_bus(bus, epoch=1, unit_id="t1-plaintext-cand-a", trial=1, candidate="cand-a", rps_s1=10000.0, rps_s2=15000.0, p99_s2=150.0, tmp_path=tmp_path)
    _populate_unit_on_bus(bus, epoch=1, unit_id="t1-plaintext-cand-b", trial=1, candidate="cand-b", rps_s1=20000.0, rps_s2=25000.0, p99_s2=150.0, tmp_path=tmp_path)
    # Stale preempted partial unit in epoch 1 (must be ignored!)
    bus.put_json("units/e1/t2-plaintext-cand-b/unit.json", {"unit_id": "stale-garbage", "trial": 2})

    # Epoch 2 completes trial 2 cleanly
    _populate_unit_on_bus(bus, epoch=2, unit_id="t2-plaintext-cand-b", trial=2, candidate="cand-b", rps_s1=22000.0, rps_s2=26000.0, p99_s2=150.0, tmp_path=tmp_path)
    _populate_unit_on_bus(bus, epoch=2, unit_id="t2-plaintext-cand-a", trial=2, candidate="cand-a", rps_s1=12000.0, rps_s2=16000.0, p99_s2=150.0, tmp_path=tmp_path)

    bus.put_json("trials/t1.json", {"trial": 1, "epoch": 1, "sut_instance_id": "vm-1", "units": ["t1-plaintext-cand-a", "t1-plaintext-cand-b"]})
    bus.put_json("trials/t2.json", {"trial": 2, "epoch": 2, "sut_instance_id": "vm-2", "units": ["t2-plaintext-cand-b", "t2-plaintext-cand-a"]})
    bus.put_json("control/epoch.json", {"epoch": 2, "reason": "preemption"})
    bus.put_json("hosts/e2/sut.json", {"instance_id": "vm-2", "machine_type": "c4-standard-4", "vcpus": 4})
    bus.put_json("hosts/e2/loadgen.json", {"instance_id": "lg-2", "machine_type": "c4-standard-16", "vcpus": 16})
    bus.put_json("sut/ready-e2.json", {"candidates": {"cand-a": {"image_size_bytes": 100, "build_seconds": 5.0}, "cand-b": {"image_size_bytes": 200, "build_seconds": 3.0}}})

    collected = collect_from_bus(bus, job, tmp_path / "work")
    assert len(collected.units) == 4
    assert collected.epochs == 2
    assert {u["unit_id"] for u in collected.units} == {
        "t1-plaintext-cand-a", "t1-plaintext-cand-b", "t2-plaintext-cand-b", "t2-plaintext-cand-a"
    }

    pricing = {
        "snapshot": "helpers/infra/pricing/gcp-2026-12-03.json",
        "currency": "USD",
        "region": "us-central1",
        "sut_usd_per_hour": {"on_demand": 0.2, "spot": 0.08},
        "run_cost_estimate_usd": 0.05,
        "basis": "compute list price",
    }
    summary, ts = build_run(job, collected.units, collected.hosts, collected.trials, pricing, candidate_build=collected.candidate_build)
    res_by_c = {r["candidate"]: r for r in summary["scenarios"][0]["results"]}
    # Lower median of [10000, 12000] is 10000; spread is min=10000, max=12000
    assert res_by_c["cand-a"]["kpis"]["max_rps_within_slo"] == 10000.0
    assert res_by_c["cand-a"]["spread"]["max_rps_within_slo"] == {"min": 10000.0, "max": 12000.0}
    assert res_by_c["cand-a"]["kpis"]["usd_per_million_requests_spot"] is not None
    # Median trial appears first in timeseries for each candidate
    a_series = [s for s in ts["series"] if s["candidate"] == "cand-a"]
    assert [s["trial"] for s in a_series] == [1, 2]
    verdict = summary["scenarios"][0]["verdict"]
    assert verdict["conclusive"] is True
    assert verdict["leader"] == "cand-b"


def _fake_unit(
    trial: int,
    candidate: str,
    max_slo: float | None,
    *,
    ok: bool = True,
    saturated: bool = True,
    lat_slo: dict | None = None,
    lat_peak: dict | None = None,
) -> dict:
    slo_dict = lat_slo if lat_slo is not None else {"p50": 1.0, "p99": 5.0}
    peak_dict = lat_peak if lat_peak is not None else {"p50": 2.0, "p99": 10.0}
    return {
        "unit_id": f"t{trial}-plaintext-{candidate}",
        "trial": trial,
        "scenario": "plaintext",
        "candidate": candidate,
        "series": {"t": [0.0], "stage": [1], "clients": [100], "rps": [max_slo or 0.0], "error_rate": [0.0], "latency_ms": {"p50": [1.0], "p90": [1.0], "p95": [1.0], "p99": [1.0], "p999": [1.0]}, "sut_cpu_pct": {"total": [50.0], "user": [40.0], "system": [10.0], "softirq": [0.0]}, "sut_container_cpu_pct": [45.0], "sut_mem_mb": {"working_set": [20.0], "rss": [15.0]}, "sut_net_mbps": {"rx": [1.0], "tx": [1.0]}, "loadgen_cpu_pct": [10.0]},
        "stages": [{"stage": 1, "rps": max_slo or 0.0}],
        "kpis": {"max_rps_within_slo": max_slo, "peak_rps": max_slo or 1000.0, "slo_stage": 1 if max_slo else None, "peak_stage": 1, "latency_ms_at_slo": slo_dict if max_slo is not None else None, "latency_ms_at_peak": peak_dict, "error_rate": 0.0, "requests_total": 100, "errors_total": 0, "cpu_pct_at_slo": 50.0, "cpu_pct_at_peak": 50.0, "cpu_pct_max": 50.0, "mem_mb_idle": 10.0, "mem_mb_at_slo": 20.0, "mem_mb_max": 20.0, "rps_per_vcpu": 250.0, "startup_ms": 10.0},
        "validity": {"ok": ok, "warnings": [], "saturated": saturated, "loadgen_cpu_pct_max": 10.0, "throttled_s": 0.0, "telemetry_complete": True, "conformance_passed": ok, "sut_restarts": 0, "oom_killed": False},
        "response_sample": {"status": 200, "headers_bytes": 50, "body_bytes": 13},
    }


def test_build_run_verdict_and_register_guards(tmp_path: Path) -> None:
    # 3 trials overlapping -> inconclusive
    job3 = _sample_job(trials=3)
    units_overlap = [
        _fake_unit(1, "cand-a", 1000.0), _fake_unit(2, "cand-a", 2000.0), _fake_unit(3, "cand-a", 3000.0),
        _fake_unit(1, "cand-b", 2500.0), _fake_unit(2, "cand-b", 3500.0), _fake_unit(3, "cand-b", 4000.0),
    ]
    s_ov, _ = build_run(job3, units_overlap, {}, [], None)
    assert s_ov["scenarios"][0]["verdict"]["conclusive"] is False
    assert s_ov["scenarios"][0]["verdict"]["leader"] is None

    # 3 trials non-overlapping -> conclusive; latency quantiles come verbatim from median trial (never mixed)
    units_sep = [
        _fake_unit(1, "cand-a", 1000.0, lat_slo={"p50": 10.0, "p99": 90.0}, lat_peak={"p50": 11.0, "p99": 91.0}),
        _fake_unit(2, "cand-a", 1200.0, lat_slo={"p50": 20.0, "p99": 99.0}, lat_peak={"p50": 21.0, "p99": 98.0}),
        _fake_unit(3, "cand-a", 1100.0, lat_slo={"p50": 50.0, "p99": 80.0}, lat_peak={"p50": 51.0, "p99": 81.0}),
        _fake_unit(1, "cand-b", 1500.0), _fake_unit(2, "cand-b", 1600.0), _fake_unit(3, "cand-b", 1700.0),
    ]
    s_sep, _ts_sep = build_run(job3, units_sep, {}, [], None)
    assert s_sep["scenarios"][0]["verdict"]["conclusive"] is True
    assert s_sep["scenarios"][0]["verdict"]["leader"] == "cand-b"
    cand_a_kpis = s_sep["scenarios"][0]["results"][0]["kpis"]
    # Median trial of [1000, 1200, 1100] is trial 3 (1100.0), NOT per-quantile medians [20.0, 90.0]
    assert cand_a_kpis["latency_ms_at_slo"] == {"p50": 50.0, "p99": 80.0}
    assert cand_a_kpis["latency_ms_at_peak"] == {"p50": 51.0, "p99": 81.0}

    # 3 trials where runner/leader has one None (failed SLO) trial -> MUST be inconclusive
    units_one_none = [
        _fake_unit(1, "cand-a", 10000.0), _fake_unit(2, "cand-a", 11000.0), _fake_unit(3, "cand-a", 12000.0),
        _fake_unit(1, "cand-b", 50000.0), _fake_unit(2, "cand-b", 52000.0), _fake_unit(3, "cand-b", None),
    ]
    s_none, _ = build_run(job3, units_one_none, {}, [], None)
    assert s_none["scenarios"][0]["verdict"]["conclusive"] is False
    assert s_none["scenarios"][0]["verdict"]["leader"] is None
    assert s_none["scenarios"][0]["results"][1]["spread"]["max_rps_within_slo"]["min"] is None

    units_two_none = [
        _fake_unit(1, "cand-a", 10000.0), _fake_unit(2, "cand-a", 11000.0), _fake_unit(3, "cand-a", 12000.0),
        _fake_unit(1, "cand-b", 50000.0), _fake_unit(2, "cand-b", None), _fake_unit(3, "cand-b", None),
    ]
    s_two_none, _ = build_run(job3, units_two_none, {}, [], None)
    assert s_two_none["scenarios"][0]["results"][1]["kpis"]["max_rps_within_slo"] is None
    assert s_two_none["scenarios"][0]["verdict"]["conclusive"] is False

    # Not saturated -> inconclusive
    job1 = _sample_job(trials=1)
    s_unsat, _ = build_run(job1, [_fake_unit(1, "cand-a", 1000.0, saturated=False), _fake_unit(1, "cand-b", 5000.0)], {}, [], None)
    assert s_unsat["scenarios"][0]["verdict"]["conclusive"] is False

    # Invalid -> inconclusive
    s_inv, _ = build_run(job1, [_fake_unit(1, "cand-a", 1000.0, ok=False), _fake_unit(1, "cand-b", 5000.0)], {}, [], None)
    assert s_inv["scenarios"][0]["verdict"]["conclusive"] is False

    # Register rules
    local_job = _sample_job(provider="local", profile="full")
    s_loc, ts_loc = build_run(local_job, [_fake_unit(1, "cand-a", 1000.0), _fake_unit(1, "cand-b", 2000.0)], {}, [], None)
    with pytest.raises(BenchError, match="non-GCP"):
        register(tmp_path, local_job, s_loc, ts_loc, refresh_reports=False)

    smoke_job = _sample_job(provider="gcp", profile="smoke")
    s_smk, ts_smk = build_run(smoke_job, [_fake_unit(1, "cand-a", 1000.0), _fake_unit(1, "cand-b", 2000.0)], {}, [], None)
    with pytest.raises(BenchError, match="non-full"):
        register(tmp_path, smoke_job, s_smk, ts_smk, refresh_reports=False)

    dirty_job = _sample_job(provider="gcp", profile="full", dirty=True)
    s_dir, ts_dir = build_run(dirty_job, [_fake_unit(1, "cand-a", 1000.0), _fake_unit(1, "cand-b", 2000.0)], {}, [], None)
    with pytest.raises(BenchError, match="dirty"):
        register(tmp_path, dirty_job, s_dir, ts_dir, refresh_reports=False)

    clean_job = _sample_job(provider="gcp", profile="full", dirty=False)
    s_ok, ts_ok = build_run(clean_job, [_fake_unit(1, "cand-a", 1000.0), _fake_unit(1, "cand-b", 2000.0)], {}, [], None)
    dest = register(tmp_path, clean_job, s_ok, ts_ok, refresh_reports=False)
    assert (dest / "summary.json").is_file()
    assert isinstance(read_json(dest / "timeseries.json"), dict)

    # Never overwrite existing run
    with pytest.raises(BenchError, match="overwrite"):
        register(tmp_path, clean_job, s_ok, ts_ok, refresh_reports=False)


def test_two_phase_collect_and_bench_collect_recovers_when_bucket_gone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".gitignore").write_text(".bench_work/\n_site/\n.env\n", encoding="utf-8")
    assert cli.main(["new", "demo-http"], repo_root=repo) == 0
    (repo / "README.md").write_text("# Root\n", encoding="utf-8")
    (repo / "other.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    run_id = "20261204-031500-abc1234"
    job = _sample_job(provider="gcp", profile="full", dirty=False, trials=1)
    work_dir = repo / ".bench_work" / "runs" / run_id
    bus_dir = tmp_path / "ephemeral-bucket"
    bus = FileBus(bus_dir)

    _populate_unit_on_bus(
        bus,
        epoch=1,
        unit_id="t1-plaintext-cand-a",
        trial=1,
        candidate="cand-a",
        rps_s1=10000.0,
        rps_s2=15000.0,
        p99_s2=150.0,
        tmp_path=tmp_path,
    )
    _populate_unit_on_bus(
        bus,
        epoch=1,
        unit_id="t1-plaintext-cand-b",
        trial=1,
        candidate="cand-b",
        rps_s1=20000.0,
        rps_s2=25000.0,
        p99_s2=150.0,
        tmp_path=tmp_path,
    )
    bus.put_json(
        "trials/t1.json",
        {
            "trial": 1,
            "epoch": 1,
            "sut_instance_id": "vm-1",
            "units": ["t1-plaintext-cand-a", "t1-plaintext-cand-b"],
        },
    )
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial"})
    bus.put_json("hosts/e1/sut.json", {"instance_id": "vm-1", "machine_type": "c4-standard-4", "vcpus": 4})
    bus.put_json("hosts/e1/loadgen.json", {"instance_id": "lg-1", "machine_type": "c4-standard-16", "vcpus": 16})
    bus.put_json("logs/agent-sut.log", {"msg": "ok"})
    bus.put_json("heartbeat/sut.json", {"ts": "2026-12-04T03:15:00Z"})
    bus.put_json("status/running.json", {"phase": "run"})
    bus.put_json(
        "sut/ready-e1.json",
        {
            "candidates": {
                "cand-a": {"image_size_bytes": 100, "build_seconds": 5.0},
                "cand-b": {"image_size_bytes": 200, "build_seconds": 3.0},
            }
        },
    )

    # Diagnostic prefixes download cleanly into work_dir/bus
    saved_diag = download_bus_diagnostics(bus, work_dir)
    assert "logs/agent-sut.log" in saved_diag
    assert "heartbeat/sut.json" in saved_diag
    assert (work_dir / "bus" / "status" / "running.json").is_file()

    # Two-phase collect downloads ALL raw unit files into collected/ BEFORE normalization raises
    def _fail_first_norm(*args: object, **kwargs: object) -> dict:
        raise ValueError("strict validation failed")

    with pytest.raises(BenchError, match="strict validation failed") as excinfo:
        collect_from_bus(bus, job, work_dir, build_unit_fn=_fail_first_norm)
    assert "collected/" in (excinfo.value.hint or "")
    assert has_complete_collected_cache(job, work_dir) is True
    for uid in ("t1-plaintext-cand-a", "t1-plaintext-cand-b"):
        assert (work_dir / "collected" / "units" / "e1" / uid / "driver" / "summary.json").is_file()
        assert (work_dir / "collected" / "units" / "e1" / uid / "host_raw.json").is_file()

    # Destroy the "bucket" completely and verify `./bench collect` recovers from disk, registers, and commits!
    for p in sorted(bus_dir.rglob("*"), reverse=True):
        if p.is_file():
            p.unlink()
        elif p.is_dir():
            p.rmdir()
    bus_dir.rmdir()
    write_json(work_dir / "job.json", job, indent=2)
    write_json(
        work_dir / "run_state.json",
        {
            "run_id": run_id,
            "provider": "gcp",
            "region": "us-central1",
            "zone": "us-central1-a",
            "provisioning": "spot",
            "bus_url": bus_dir.as_uri(),
        },
        indent=2,
    )

    # Dirty unrelated file remains uncommitted by register/collect commit
    (repo / "other.txt").write_text("unrelated-edit\n", encoding="utf-8")
    rc = cli.main(["collect", run_id], repo_root=repo)
    assert rc == 0
    captured = capsys.readouterr()
    assert "using raw files in" in captured.err
    assert "registered:" in captured.out
    assert "committed:" in captured.out

    reg_dir = repo / "benchmarks" / "demo-http" / "results" / run_id
    assert (reg_dir / "summary.json").is_file()
    assert (reg_dir / "timeseries.json").is_file()
    committed_files = subprocess.run(
        ["git", "show", "--name-only", "--pretty=", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert f"benchmarks/demo-http/results/{run_id}/summary.json" in committed_files
    assert "other.txt" not in committed_files

    # Missing raw file triggers incomplete cache refusal when bucket is gone
    (work_dir / "collected" / "units" / "e1" / "t1-plaintext-cand-b" / "host_raw.json").unlink()
    assert has_complete_collected_cache(job, work_dir) is False
    assert cli.main(["collect", run_id, "--from-disk"], repo_root=repo) != 0
    with pytest.raises(BenchError):
        download_run_raw_files(FileBus(tmp_path / "gone"), job, tmp_path / "w2")
