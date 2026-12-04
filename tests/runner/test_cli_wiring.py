"""Tests for CLI subcommand wiring (report, site, sweep, pricing, collect, destroy) and allow-dirty."""

from __future__ import annotations

import shutil
import subprocess
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

from helpers.common.bus import FileBus
from helpers.common.jsonio import write_json
from helpers.runner import cli
from helpers.runner.bundle import write_smoke_record
from helpers.runner.lifecycle import RunOptions, execute_run
from helpers.runner.provider import DestroyResult, PreflightResult, ProvisionResult, SuperviseResult


def test_cli_wiring_report_site_sweep_pricing_collect_destroy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fake helpers.reporting.derive & site_builder
    @dataclass
    class FakeRefresh:
        stale: list[Path]
        written: list[Path]
        checked: int

        @property
        def ok(self) -> bool:
            return not self.stale

    fake_derive = types.SimpleNamespace(
        refresh=lambda root, check=False, slug=None, run_id=None: (
            FakeRefresh(stale=[Path("results/index.json")], written=[], checked=1)
            if check
            else FakeRefresh(stale=[], written=[Path("results/index.json")], checked=1)
        )
    )
    fake_site = types.SimpleNamespace(
        build_site=lambda root, out: out,
        serve_site=lambda out: None,
    )

    @dataclass
    class FakeResource:
        name: str

        def describe(self) -> str:
            return self.name

    @dataclass
    class FakeSweep:
        found: list[FakeResource]
        deleted: list[FakeResource]
        errors: list[str]

        @property
        def clean(self) -> bool:
            return not self.found and not self.errors

    sweep_state = {"delete": None, "res": FakeSweep(found=[FakeResource("vm-a")], deleted=[], errors=[])}
    fake_gcp = types.SimpleNamespace(
        sweep_project=lambda project, delete=False: (
            sweep_state.update({"delete": delete}) or sweep_state["res"]
        ),
        update_pricing_snapshot=lambda *, repo_root: repo_root / "helpers" / "infra" / "pricing" / "gcp-2026-12-03.json",
    )

    mods = {
        "helpers.reporting.derive": fake_derive,
        "helpers.reporting.site_builder": fake_site,
        "helpers.runner.gcp": fake_gcp,
    }
    monkeypatch.setattr(cli, "_load_mod", lambda name, feat: mods[name])

    assert cli.main(["report"], repo_root=tmp_path) == 0
    assert cli.main(["report", "--check"], repo_root=tmp_path) == 1
    assert cli.main(["site", "--out", "_site"], repo_root=tmp_path) == 0
    assert cli.main(["pricing", "update"], repo_root=tmp_path) == 0

    # Sweep with leftovers -> exit 3
    assert cli.main(["sweep", "--project", "p1"], repo_root=tmp_path) == 3
    assert sweep_state["delete"] is False
    # Sweep clean -> exit 0
    sweep_state["res"] = FakeSweep(found=[], deleted=[], errors=[])
    assert cli.main(["sweep", "--project", "p1", "--yes"], repo_root=tmp_path) == 0
    assert sweep_state["delete"] is True

    # Destroy --all with empty .bench_work -> 0
    assert cli.main(["destroy", "--all", "--yes"], repo_root=tmp_path) == 0

    # Collect from saved run_state + FileBus
    rid = "20261204-031500-abc1234"
    wdir = tmp_path / ".bench_work" / "runs" / rid
    bus_dir = wdir / "bus"
    bus = FileBus(bus_dir)
    job = {
        "schema_version": 1,
        "run_id": rid,
        "provider": "local",
        "profile": "smoke",
        "git": {"commit": "a" * 40, "dirty": False},
        "trials": 1,
        "benchmark": {"slug": "demo", "title": "Demo", "summary": "S", "question": "Q", "tags": [], "inspired_by": None},
        "topology": {"kind": "vm-pair", "arch": "amd64", "hosts": {"sut": {"machine_type": "c4-standard-4"}}},
        "sut": {"execution": "container", "port": 8080, "resources": {"cpus": 4, "memory_mb": 8192}},
        "candidates": [
            {"name": "a", "display_name": "A", "language": "Rust", "language_version": "1", "framework": "x", "framework_version": "1"},
            {"name": "b", "display_name": "B", "language": "Zig", "language_version": "1", "framework": "y", "framework_version": "1"},
        ],
        "parity": [],
        "scenarios": [{"name": "s1", "title": "S1", "description": "D", "driver": "ramp-http", "think_time_ms": 10, "interval_s": 1, "slo": {"p99_ms": 100, "max_error_rate": 0.001}}],
    }
    write_json(wdir / "run_state.json", {"run_id": rid, "work_dir": str(wdir), "bus_url": bus_dir.as_uri(), "provider": "local"})
    write_json(wdir / "job.json", job)
    bus.put_json("trials/t1.json", {"trial": 1, "epoch": 1, "sut_instance_id": "local-sut", "units": ["t1-s1-a", "t1-s1-b"]})
    for c in ("a", "b"):
        pref = f"units/e1/t1-s1-{c}"
        bus.put_json(f"{pref}/driver/summary.json", {"stages": []})
        bus.put_bytes(f"{pref}/driver/intervals.jsonl", b"")
        bus.put_json(f"{pref}/host_raw.json", {})
        bus.put_json(f"{pref}/unit.json", {"unit_id": f"t1-s1-{c}", "trial": 1, "scenario": "s1", "candidate": c})

    fake_export = types.SimpleNamespace(
        build_unit=lambda um, *a, **k: {
            "unit_id": um["unit_id"], "trial": 1, "scenario": "s1", "candidate": um["candidate"],
            "series": {"t": [0.0], "stage": [1], "clients": [8], "rps": [10.0], "error_rate": [0.0], "latency_ms": {"p50": [1.0], "p90": [1.0], "p95": [1.0], "p99": [1.0], "p999": [1.0]}, "sut_cpu_pct": {"total": [10.0], "user": [8.0], "system": [2.0], "softirq": [0.0]}, "sut_container_cpu_pct": [9.0], "sut_mem_mb": {"working_set": [10.0], "rss": [8.0]}, "sut_net_mbps": {"rx": [0.1], "tx": [0.1]}, "loadgen_cpu_pct": [5.0]},
            "stages": [{"stage": 1, "rps": 10.0}],
            "kpis": {"max_rps_within_slo": 10.0, "peak_rps": 10.0, "slo_stage": 1, "peak_stage": 1, "latency_ms_at_slo": {"p50": 1.0}, "latency_ms_at_peak": {"p50": 1.0}, "error_rate": 0.0, "requests_total": 10, "errors_total": 0, "cpu_pct_at_slo": 10.0, "cpu_pct_at_peak": 10.0, "cpu_pct_max": 10.0, "mem_mb_idle": 5.0, "mem_mb_at_slo": 10.0, "mem_mb_max": 10.0, "rps_per_vcpu": 2.5, "startup_ms": 5.0},
            "validity": {"ok": True, "warnings": [], "saturated": True, "loadgen_cpu_pct_max": 5.0, "throttled_s": 0.0, "telemetry_complete": True, "conformance_passed": True, "sut_restarts": 0, "oom_killed": False},
        }
    )
    import sys as _sys
    monkeypatch.setitem(_sys.modules, "helpers.telemetry.export", fake_export)
    assert cli.main(["collect", rid], repo_root=tmp_path) == 0
    assert (wdir / "out" / "summary.json").is_file()
    assert (wdir / "out" / "report.md").is_file()
    assert (wdir / "out" / "charts" / "s1-rps.svg").is_file()

    # Non-interactive destroy without --yes refuses
    assert cli.main(["destroy", rid], repo_root=tmp_path) == 1
    _ = capsys.readouterr()


def test_gcp_allow_dirty_never_registers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".gitignore").write_text(".bench_work/\n", encoding="utf-8")
    assert cli.main(["new", "demo-dirty"], repo_root=repo) == 0
    (repo / "helpers").mkdir(exist_ok=True)
    (repo / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    write_smoke_record(repo, "demo-dirty", "20261204-031500-abc1234")
    # Make working tree dirty outside helpers/benchmark
    (repo / "stray.txt").write_text("dirty\n", encoding="utf-8")

    class _Provider:
        name = "gcp"
        def preflight(self, req): return PreflightResult(ok=True, provider="gcp", project=req.project, region=req.region, provisioning="spot")
        def provision(self, req):
            b = FileBus(req.work_dir / "bus")
            b.put_json("trials/t1.json", {"trial": 1, "epoch": 1, "sut_instance_id": "vm-1", "units": ["t1-plaintext-cand-a", "t1-plaintext-cand-b"]})
            for c in ("cand-a", "cand-b"):
                pref = f"units/e1/t1-plaintext-{c}"
                b.put_json(f"{pref}/driver/summary.json", {"stages": []})
                b.put_bytes(f"{pref}/driver/intervals.jsonl", b"")
                b.put_json(f"{pref}/host_raw.json", {})
                b.put_json(f"{pref}/unit.json", {"unit_id": f"t1-plaintext-{c}", "trial": 1, "scenario": "plaintext", "candidate": c})
            return ProvisionResult(run_id=req.run_id, provider="gcp", bus_url=(req.work_dir / "bus").as_uri(), region="us-central1", zone="us-central1-a", provisioning="spot")
        def supervise(self, req): return SuperviseResult(ok=True, status="complete", zone="us-central1-a")
        def destroy(self, req): return DestroyResult(ok=True)

    rc = execute_run(
        repo,
        RunOptions(slug="demo-dirty", project="p1", allow_dirty=True, yes=True),
        provider_override=_Provider(),
        build_unit_fn=lambda um, *a, **k: {
            "unit_id": um["unit_id"], "trial": 1, "scenario": "plaintext", "candidate": um["candidate"],
            "series": {"t": [0.0], "stage": [1], "clients": [100], "rps": [10.0], "error_rate": [0.0], "latency_ms": {"p50": [1.0], "p90": [1.0], "p95": [1.0], "p99": [1.0], "p999": [1.0]}, "sut_cpu_pct": {"total": [10.0], "user": [8.0], "system": [2.0], "softirq": [0.0]}, "sut_container_cpu_pct": [9.0], "sut_mem_mb": {"working_set": [10.0], "rss": [8.0]}, "sut_net_mbps": {"rx": [0.1], "tx": [0.1]}, "loadgen_cpu_pct": [5.0]},
            "stages": [{"stage": 1, "rps": 10.0}],
            "kpis": {"max_rps_within_slo": 10.0, "peak_rps": 10.0, "slo_stage": 1, "peak_stage": 1, "latency_ms_at_slo": {"p50": 1.0}, "latency_ms_at_peak": {"p50": 1.0}, "error_rate": 0.0, "requests_total": 10, "errors_total": 0, "cpu_pct_at_slo": 10.0, "cpu_pct_at_peak": 10.0, "cpu_pct_max": 10.0, "mem_mb_idle": 5.0, "mem_mb_at_slo": 10.0, "mem_mb_max": 10.0, "rps_per_vcpu": 2.5, "startup_ms": 5.0},
            "validity": {"ok": True, "warnings": [], "saturated": True, "loadgen_cpu_pct_max": 5.0, "throttled_s": 0.0, "telemetry_complete": True, "conformance_passed": True, "sut_restarts": 0, "oom_killed": False},
        },
    )
    assert rc == 0
    assert not (repo / "benchmarks" / "demo-dirty" / "results").exists()


def test_cli_real_report_and_site_integration(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    site_root = repo_root / "tests" / "reporting" / "site_root"
    assert cli.main(["report", "--check"], repo_root=site_root) == 0
    out_dir = tmp_path / "built_site"
    assert cli.main(["site", "--root", str(site_root), "--out", str(out_dir)], repo_root=repo_root) == 0
    assert (out_dir / "index.html").is_file()
    assert (out_dir / "methodology.html").is_file()


def test_open_runner_bus_forces_gcloud_provider_even_on_gce_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import helpers.common.bus as bus_mod
    from helpers.runner import schema_utils

    monkeypatch.setattr(bus_mod, "_is_gce_vm", lambda: True)
    seen: list[str] = []

    def _fake_gcloud():
        seen.append("gcloud")
        return lambda: "tok"

    def _fake_meta():
        seen.append("metadata")
        return lambda: "bad"

    monkeypatch.setattr(schema_utils, "gcloud_token_provider", _fake_gcloud)
    monkeypatch.setattr(bus_mod, "metadata_token_provider", _fake_meta)

    gbus = schema_utils.open_runner_bus("gs://test-bucket/runs/r1")
    assert isinstance(gbus, bus_mod.GcsBus)
    assert seen == ["gcloud"]


def test_cli_load_mod_names_actual_failing_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    from helpers.common.errors import BenchError

    pkg_dir = tmp_path / "dummy_mod"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("import nonexistent_transitive_pkg\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(BenchError) as excinfo:
        cli._load_mod("dummy_mod", "site")
    assert "nonexistent_transitive_pkg" in excinfo.value.message
    assert "Check that all platform packages are present" not in (excinfo.value.hint or "")

    # Real CLI output through main() when site_builder hits a nested ImportError
    monkeypatch.setattr(cli, "_load_mod", lambda n, f: cli.import_feature_module("dummy_mod", f))
    rc = cli.main(["site", "--root", str(tmp_path), "--out", str(tmp_path / "out")], repo_root=tmp_path)
    assert rc == 1
    err = capsys.readouterr().err
    assert "nonexistent_transitive_pkg" in err
    sys.modules.pop("dummy_mod", None)
