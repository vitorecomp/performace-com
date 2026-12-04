"""Unit tests for helpers.runner.manifest, scenarios, and job resolution."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
import yaml

from helpers.common.errors import BenchError, ManifestError
from helpers.runner.manifest import (
    load_benchmark_manifest,
    load_scenarios_manifest,
    machine_type_capacity,
    resolve_job,
)


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _base_benchmark_dict(slug: str = "demo-http") -> dict:
    return {
        "schema_version": 1,
        "slug": slug,
        "title": "Demo HTTP",
        "summary": "Demo summary.",
        "question": "Which server handles more RPS?",
        "tags": ["http"],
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
            "readiness": {"path": "/hello", "status": 200, "timeout_s": 60},
            "env": {"APP_ENV": "bench"},
        },
        "candidates": [
            {
                "name": "cand-a",
                "display_name": "Cand A",
                "language": "Rust",
                "language_version": "1.83.0",
                "framework": "actix-web",
                "framework_version": "4.9.0",
                "color": "#D9822B",
                "source": "sut/cand-a",
                "env": {"WORKERS": "4"},
                "tuning": {"build": "release"},
            },
            {
                "name": "cand-b",
                "display_name": "Cand B",
                "language": "Zig",
                "language_version": "0.15.2",
                "framework": "zzz",
                "framework_version": "0.1.0",
                "source": "sut/cand-b",
            },
            {
                "name": "cand-c",
                "display_name": "Cand C",
                "language": "Go",
                "language_version": "1.23.0",
                "framework": "stdlib",
                "framework_version": "1.23.0",
                "image": "ghcr.io/example/cand-c:1.0@sha256:" + ("a" * 64),
            },
        ],
        "dependencies": [],
        "conformance": [
            {
                "name": "hello",
                "request": {"method": "GET", "path": "/hello"},
                "expect": {"status": 200, "body": "Hello, world!", "headers": {"content-type": "text/plain"}},
            },
            {
                "name": "echo",
                "request": {"method": "POST", "path": "/echo", "body_file": "workload/payload.json"},
                "expect": {"status": 200, "json": {"ok": True}},
            },
        ],
        "parity": [
            {"id": "build", "aspect": "Build", "values": {"cand-a": "a", "cand-b": "b", "cand-c": "c"}},
            {"id": "concurrency", "aspect": "Threads", "same": "4"},
            {"id": "resources", "aspect": "Limits", "same": "4 vCPU, 8192 MB"},
            {"id": "workload", "aspect": "Requests", "same": "identical"},
            {"id": "tuning", "aspect": "Tuning", "same": "default"},
        ],
    }


def _base_scenarios_dict() -> dict:
    return {
        "schema_version": 1,
        "defaults": {
            "driver": "ramp-http",
            "interval_s": 2,
            "settle_s": 3,
            "think_time_ms": 10,
            "think_time_jitter": 0.1,
            "request_timeout_ms": 1000,
            "idle_sample_s": 5,
            "cooldown_s": 10,
            "warmup": {"clients": 100, "duration_s": 10},
            "slo": {"p99_ms": 100, "max_error_rate": 0.001},
        },
        "scenarios": [
            {
                "name": "plaintext",
                "title": "Plaintext",
                "description": "GET /hello",
                "request": {"method": "GET", "path": "/hello"},
                "stages": {"ramp": {"from_clients": 500, "to_clients": 8000, "steps": 16, "duration_s": 15}},
            },
            {
                "name": "echo",
                "title": "Echo",
                "description": "POST /echo",
                "request": {"method": "POST", "path": "/echo", "body_file": "workload/payload.json"},
                "stages": [{"clients": 200, "duration_s": 12}],
            },
        ],
        "profiles": {
            "smoke": {
                "defaults": {
                    "interval_s": 1,
                    "settle_s": 1,
                    "idle_sample_s": 1,
                    "cooldown_s": 1,
                    "warmup": {"clients": 8, "duration_s": 2},
                },
                "stages": {"ramp": {"from_clients": 8, "to_clients": 32, "steps": 3, "duration_s": 4}},
            }
        },
    }


def test_load_manifests_and_resolve_job_rotation_and_profiles(tmp_path: Path) -> None:
    bdir = tmp_path / "benchmarks" / "demo-http"
    (bdir / "workload").mkdir(parents=True)
    (bdir / "workload" / "payload.json").write_text('{"ping":1}', encoding="utf-8")
    _write_yaml(bdir / "benchmark.yaml", _base_benchmark_dict())
    _write_yaml(bdir / "workload" / "scenarios.yaml", _base_scenarios_dict())

    bm = load_benchmark_manifest(bdir / "benchmark.yaml")
    sm = load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)

    assert len(sm.scenarios[0].stages) == 16
    assert [s["clients"] for s in sm.scenarios[0].stages[:3]] == [500, 1000, 1500]
    assert sm.scenarios[0].stages[-1]["clients"] == 8000

    job = resolve_job(
        bm,
        sm,
        run_id="20261204-031500-abc1234",
        provider="gcp",
        profile="full",
        trials=3,
        git_commit="a" * 40,
        images={"node_exporter": "prom/node-exporter:v1.8@sha256:" + ("1" * 64)},
    )
    assert job["network"]["mode"] == "host"
    assert job["scenarios"][1]["request"]["body_b64"] == base64.b64encode(b'{"ping":1}').decode("ascii")

    # Verify exact unit rotation across 3 trials x 2 scenarios x 3 candidates.
    unit_ids = [u["unit_id"] for u in job["units"]]
    assert unit_ids == [
        "t1-plaintext-cand-a", "t1-plaintext-cand-b", "t1-plaintext-cand-c",
        "t1-echo-cand-a", "t1-echo-cand-b", "t1-echo-cand-c",
        "t2-plaintext-cand-b", "t2-plaintext-cand-c", "t2-plaintext-cand-a",
        "t2-echo-cand-b", "t2-echo-cand-c", "t2-echo-cand-a",
        "t3-plaintext-cand-c", "t3-plaintext-cand-a", "t3-plaintext-cand-b",
        "t3-echo-cand-c", "t3-echo-cand-a", "t3-echo-cand-b",
    ]

    smoke_job = resolve_job(
        bm,
        sm,
        run_id="20261204-031500-abc1234",
        provider="local",
        profile="smoke",
        trials=1,
        images={},
        network_ports={"sut": 18080},
    )
    assert smoke_job["network"]["mode"] == "published"
    assert smoke_job["network"]["ports"]["sut"] == 18080
    assert [s["clients"] for s in smoke_job["scenarios"][0]["stages"]] == [8, 20, 32]
    assert [s["clients"] for s in smoke_job["scenarios"][1]["stages"]] == [8, 20, 32]


def test_benchmark_manifest_validation_rejections(tmp_path: Path) -> None:
    assert machine_type_capacity("c4-standard-4") == (4, 15360)

    def _check_fails(mutator: callable) -> None:
        bdir = tmp_path / "case" / "demo-http"
        data = _base_benchmark_dict()
        mutator(data)
        p = bdir / "benchmark.yaml"
        _write_yaml(p, data)
        with pytest.raises(ManifestError):
            load_benchmark_manifest(p)

    _check_fails(lambda d: d.update({"slug": "other-slug"}))
    _check_fails(lambda d: d["sut"]["resources"].update({"cpus": 8}))
    _check_fails(lambda d: d["sut"]["resources"].update({"memory_mb": 32768}))
    _check_fails(lambda d: d["candidates"][2].update({"image": "nginx:1.25"}))
    _check_fails(lambda d: d["candidates"][0].update({"image": "nginx:1.25@sha256:" + "a" * 64}))
    _check_fails(lambda d: d["parity"].pop())
    _check_fails(lambda d: d["topology"]["hosts"].update({"dependency": {"machine_type": "c4-standard-4"}}))
    _check_fails(lambda d: d["topology"].update({"kind": "vm-tier"}))


def test_scenarios_validation_rejections_and_filters(tmp_path: Path) -> None:
    bdir = tmp_path / "benchmarks" / "demo-http"
    (bdir / "workload").mkdir(parents=True)
    (bdir / "workload" / "payload.json").write_text("{}", encoding="utf-8")
    _write_yaml(bdir / "benchmark.yaml", _base_benchmark_dict())

    # Stage shorter than settle_s + 2 * interval_s (3 + 4 = 7s)
    bad_dur = _base_scenarios_dict()
    bad_dur["scenarios"][1]["stages"] = [{"clients": 100, "duration_s": 6}]
    _write_yaml(bdir / "workload" / "scenarios.yaml", bad_dur)
    with pytest.raises(ManifestError):
        load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)

    # Smoke profile >= 30s
    bad_smoke = _base_scenarios_dict()
    bad_smoke["profiles"]["smoke"]["stages"] = {"ramp": {"from_clients": 8, "to_clients": 32, "steps": 3, "duration_s": 10}}
    _write_yaml(bdir / "workload" / "scenarios.yaml", bad_smoke)
    with pytest.raises(ManifestError):
        load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)

    # Uncovered scenario request
    good_scen = _base_scenarios_dict()
    good_scen["scenarios"].append(
        {
            "name": "missing-conf",
            "title": "Missing",
            "description": "No conformance",
            "request": {"method": "GET", "path": "/uncovered"},
            "stages": [{"clients": 10, "duration_s": 10}],
        }
    )
    _write_yaml(bdir / "workload" / "scenarios.yaml", good_scen)
    bm = load_benchmark_manifest(bdir / "benchmark.yaml")
    sm = load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)
    with pytest.raises(ManifestError):
        resolve_job(bm, sm, run_id="20261204-031500-abc1234", provider="local", images={})

    # Unknown filter raises BenchError
    _write_yaml(bdir / "workload" / "scenarios.yaml", _base_scenarios_dict())
    sm_ok = load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)
    with pytest.raises(BenchError):
        resolve_job(bm, sm_ok, run_id="20261204-031500-abc1234", provider="local", candidate_filter=["nope"], images={})


def test_vm_tier_native_k6_custom_and_plan_boot_allowance(tmp_path: Path) -> None:
    from helpers.runner.plan import BOOT_AND_BUILD_ALLOWANCE_S, build_plan, format_plan

    slug = "tier-native-mix"
    bdir = tmp_path / "benchmarks" / slug
    (bdir / "workload").mkdir(parents=True)
    (bdir / "workload" / "payload.json").write_text('{"ping":1}', encoding="utf-8")
    (bdir / "sut" / "c1").mkdir(parents=True)
    (bdir / "sut" / "c2").mkdir(parents=True)
    (bdir / "workload" / "k6-main.js").write_text("export default function() {}\n", encoding="utf-8")

    bench_dict = _base_benchmark_dict(slug=slug)
    bench_dict["topology"] = {
        "kind": "vm-tier",
        "arch": "amd64",
        "hosts": {
            "sut": {"machine_type": "c4-standard-4"},
            "loadgen": {"machine_type": "c4-standard-16"},
            "dependency": {"machine_type": "c4-standard-4"},
        },
    }
    bench_dict["sut"]["execution"] = "native"
    bench_dict["candidates"] = [
        {
            "name": "cand-a",
            "display_name": "Cand A",
            "language": "Rust",
            "language_version": "1.83.0",
            "framework": "actix",
            "framework_version": "4.9.0",
            "source": "sut/c1",
        },
        {
            "name": "cand-b",
            "display_name": "Cand B",
            "language": "Go",
            "language_version": "1.23.0",
            "framework": "stdlib",
            "framework_version": "1.23.0",
            "source": "sut/c2",
        },
    ]
    bench_dict["dependencies"] = [
        {
            "name": "postgres",
            "image": "postgres:16-alpine@sha256:" + ("c" * 64),
            "port": 5432,
            "env": {"POSTGRES_PASSWORD": "bench"},
            "readiness": {"tcp": {"port": 5432, "timeout_s": 30}},
            "reset": {"command": ["pg_isready"]},
        }
    ]
    bench_dict["parity"][0] = {"id": "build", "aspect": "Build", "values": {"cand-a": "a", "cand-b": "b"}}
    _write_yaml(bdir / "benchmark.yaml", bench_dict)

    scen_dict = {
        "schema_version": 1,
        "defaults": {
            "driver": "k6",
            "interval_s": 2,
            "settle_s": 3,
            "think_time_ms": 0,
            "think_time_jitter": 0.0,
            "request_timeout_ms": 1000,
            "idle_sample_s": 5,
            "cooldown_s": 5,
            "warmup": {"clients": 10, "duration_s": 5},
            "slo": {"p99_ms": 100, "max_error_rate": 0.001},
        },
        "scenarios": [
            {
                "name": "k6-read",
                "title": "k6 Read",
                "description": "k6 scenario",
                "script": "workload/k6-main.js",
                "stages": [{"clients": 50, "duration_s": 10}],
            },
            {
                "name": "custom-ws",
                "title": "Custom Driver",
                "description": "custom container driver",
                "driver": "custom",
                "image": "ghcr.io/example/custom-drv:1.0@sha256:" + ("d" * 64),
                "command": ["./drv", "--run"],
                "stages": [{"clients": 25, "duration_s": 10}],
            },
        ],
        "profiles": {
            "smoke": {
                "defaults": {"idle_sample_s": 2, "cooldown_s": 2, "warmup": {"clients": 4, "duration_s": 2}},
                "stages": [{"clients": 10, "duration_s": 7}],
            }
        },
    }
    _write_yaml(bdir / "workload" / "scenarios.yaml", scen_dict)

    pdir = tmp_path / "helpers" / "infra" / "pricing"
    pdir.mkdir(parents=True)
    import json
    (pdir / "gcp-2026-12-03.json").write_text(
        json.dumps(
            {
                "regions": {
                    "us-central1": {
                        "c4-standard-4": {"on_demand": 0.2, "spot": 0.06},
                        "c4-standard-16": {"on_demand": 0.8, "spot": 0.24},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    bm = load_benchmark_manifest(bdir / "benchmark.yaml")
    sm = load_scenarios_manifest(bdir / "workload" / "scenarios.yaml", benchmark_dir=bdir)
    job = resolve_job(bm, sm, run_id="20261204-031500-abc1234", provider="gcp", images={})
    assert job["topology"]["kind"] == "vm-tier"
    assert len(job["dependencies"]) == 1
    assert job["candidates"][0]["build"] == {
        "context": f"benchmarks/{slug}/sut/c1",
        "dockerfile": None,
        "build_script": "build.sh",
        "run_script": "run.sh",
    }
    assert job["scenarios"][0]["driver"] == "k6"
    assert job["scenarios"][0]["script"] == "workload/k6-main.js"
    assert job["scenarios"][1]["driver"] == "custom"
    assert job["scenarios"][1]["command"] == ["./drv", "--run"]

    plan = build_plan(tmp_path, slug, trials=1)
    assert plan["boot_and_build_allowance_s"] == BOOT_AND_BUILD_ALLOWANCE_S == 300.0
    assert plan["estimated_total_duration_s"] == plan["estimated_load_duration_s"] + 300.0
    assert set(plan["pricing"]["hourly_usd_by_role"]) == {"sut", "loadgen", "dependency"}
    text = format_plan(plan)
    assert "300s (5.0 min) boot/build allowance" in text
    assert "incl. 5.0 min boot/build allowance" in text
