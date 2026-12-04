"""Tests for Dockerfile base-image checks, ./bench validate, and ./bench plan."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from helpers.runner import cli
from helpers.runner.dockerfile import check_dockerfile_base_images
from helpers.runner.validate import DEFAULT_SPEC_HEADINGS, run_validate


def _create_valid_repo(root: Path, *, with_pricing: bool = True) -> None:
    bdir = root / "benchmarks" / "demo-http"
    for cand in ("cand-a", "cand-b"):
        cdir = bdir / "sut" / cand
        cdir.mkdir(parents=True)
        (cdir / "Dockerfile").write_text("FROM rust:1.83-bookworm AS build\nFROM debian:bookworm-slim\n", encoding="utf-8")
    (bdir / "workload").mkdir(parents=True)
    (bdir / "README.md").write_text(
        "# Demo\n\n<!-- perfbench:begin results -->\nNo runs yet.\n<!-- perfbench:end results -->\n",
        encoding="utf-8",
    )
    (bdir / "benchmark.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "slug": "demo-http",
                "title": "Demo HTTP",
                "summary": "Summary",
                "question": "Which is faster?",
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
                },
                "candidates": [
                    {
                        "name": "cand-a",
                        "display_name": "Cand A",
                        "language": "Rust",
                        "language_version": "1.83",
                        "framework": "actix",
                        "framework_version": "4.9",
                        "source": "sut/cand-a",
                    },
                    {
                        "name": "cand-b",
                        "display_name": "Cand B",
                        "language": "Zig",
                        "language_version": "0.15.2",
                        "framework": "zzz",
                        "framework_version": "0.1",
                        "source": "sut/cand-b",
                    },
                ],
                "conformance": [
                    {
                        "name": "hello",
                        "request": {"method": "GET", "path": "/hello"},
                        "expect": {"status": 200, "body": "Hello, world!"},
                    }
                ],
                "parity": [
                    {"id": "build", "aspect": "Build", "same": "release"},
                    {"id": "concurrency", "aspect": "Threads", "same": "4"},
                    {"id": "resources", "aspect": "Limits", "same": "4 vCPU"},
                    {"id": "workload", "aspect": "Workload", "same": "same"},
                    {"id": "tuning", "aspect": "Tuning", "same": "none"},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (bdir / "workload" / "scenarios.yaml").write_text(
        yaml.safe_dump(
            {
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
                        "stages": {"ramp": {"from_clients": 500, "to_clients": 1500, "steps": 3, "duration_s": 10}},
                    }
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
                        "stages": {"ramp": {"from_clients": 8, "to_clients": 24, "steps": 3, "duration_s": 4}},
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    specs_dir = root / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    spec_lines = ["# Demo HTTP", ""]
    for heading in DEFAULT_SPEC_HEADINGS:
        spec_lines.extend([f"## {heading}", "", "Content.", ""])
    (specs_dir / "demo-http.md").write_text("\n".join(spec_lines), encoding="utf-8")

    if with_pricing:
        pdir = root / "helpers" / "infra" / "pricing"
        pdir.mkdir(parents=True)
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


def test_dockerfile_base_image_pinning(tmp_path: Path) -> None:
    good = tmp_path / "Dockerfile.good"
    good.write_text(
        "\n".join(
            [
                "ARG RUST_TAG=1.83-bookworm",
                "FROM --platform=$BUILDPLATFORM rust:${RUST_TAG} AS builder",
                "FROM gcr.io/distroless/cc-debian12@sha256:" + ("b" * 64),
                "FROM builder",
                "FROM localhost:5000/tools/helper:1.2.3",
                "FROM scratch",
            ]
        ),
        encoding="utf-8",
    )
    assert check_dockerfile_base_images(good) == []

    bad = tmp_path / "Dockerfile.bad"
    bad.write_text(
        "\n".join(
            [
                "FROM rust:latest",
                "FROM debian",
                "FROM localhost:5000/my-image",
                "FROM unknown-stage",
            ]
        ),
        encoding="utf-8",
    )
    errs = check_dockerfile_base_images(bad)
    assert len(errs) == 4


def test_validate_pass_warn_and_fail_cases(tmp_path: Path) -> None:
    _create_valid_repo(tmp_path, with_pricing=True)
    results, ok = run_validate(tmp_path, slug="demo-http", no_terraform=True)
    assert ok is True
    by_id = {r.check_id: r for r in results}
    assert by_id["manifest.benchmark.parse"].status == "PASS"
    assert by_id["manifest.candidates.base_images"].status == "PASS"
    assert by_id["pricing.machine_types"].status == "PASS"
    assert by_id["spec.exists_and_headings"].status == "PASS"
    assert by_id["readme.exists_and_block"].status == "PASS"
    assert by_id["terraform.validate"].status == "SKIP"

    # Missing pricing gives WARN, still passes overall
    (tmp_path / "helpers" / "infra" / "pricing" / "gcp-2026-12-03.json").unlink()
    results_warn, ok_warn = run_validate(tmp_path, slug="demo-http", no_terraform=True)
    assert ok_warn is True
    assert {r.check_id: r for r in results_warn}["pricing.machine_types"].status == "WARN"

    # :latest Dockerfile and missing README block fail with exit code 2 via CLI
    (tmp_path / "benchmarks" / "demo-http" / "sut" / "cand-a" / "Dockerfile").write_text(
        "FROM rust:latest\n", encoding="utf-8"
    )
    (tmp_path / "benchmarks" / "demo-http" / "README.md").write_text("# No block\n", encoding="utf-8")
    assert cli.main(["validate", "demo-http", "--no-terraform"], repo_root=tmp_path) == 2


def test_plan_cli_and_no_traceback_without_verbose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_valid_repo(tmp_path, with_pricing=True)
    rc = cli.main(["plan", "demo-http", "--trials", "2", "--json"], repo_root=tmp_path)
    assert rc == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert [u["unit_id"] for u in plan_data["units"]] == [
        "t1-plaintext-cand-a",
        "t1-plaintext-cand-b",
        "t2-plaintext-cand-b",
        "t2-plaintext-cand-a",
    ]
    assert plan_data["estimated_load_duration_s"] == 220.0
    assert plan_data["pricing"]["total_hourly_usd"] == 0.3

    # Missing slug raises ManifestError -> exit 2, error:/hint:, no Traceback
    rc_bad = cli.main(["plan", "missing-slug"], repo_root=tmp_path)
    assert rc_bad == 2
    err_out = capsys.readouterr().err
    assert "error:" in err_out
    assert "Traceback" not in err_out

    # Unexpected exception hides traceback without -v and prints it with -v
    def _boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("boom!")

    monkeypatch.setattr(cli, "build_plan", _boom)
    assert cli.main(["plan", "demo-http"], repo_root=tmp_path) == 1
    quiet_err = capsys.readouterr().err
    assert "Traceback" not in quiet_err
    assert "Re-run with -v" in quiet_err

    assert cli.main(["plan", "demo-http", "-v"], repo_root=tmp_path) == 1
    verb_err = capsys.readouterr().err
    assert "Traceback" in verb_err
    assert "RuntimeError: boom!" in verb_err


def test_new_benchmark_validates_with_real_template_and_native_checks(tmp_path: Path) -> None:
    import shutil
    real_root = Path(__file__).resolve().parents[2]
    (tmp_path / "specs").mkdir(parents=True)
    shutil.copyfile(real_root / "specs" / "TEMPLATE.md", tmp_path / "specs" / "TEMPLATE.md")

    assert cli.main(["new", "e2e-check"], repo_root=tmp_path) == 0
    results, passed = run_validate(tmp_path, slug="e2e-check", no_terraform=True)
    assert passed is True
    by_id = {r.check_id: r for r in results}
    assert by_id["spec.exists_and_headings"].status == "PASS"
    assert by_id["readme.exists_and_block"].status == "PASS"
    assert by_id["manifest.conformance.coverage"].status == "PASS"

    # Also verify real terraform validate when terraform binary is available
    if shutil.which("terraform") is not None and (real_root / "helpers" / "infra" / "vm-pair").is_dir():
        shutil.copytree(
            real_root / "helpers" / "infra",
            tmp_path / "helpers" / "infra",
            ignore=shutil.ignore_patterns(".terraform"),
        )
        res_tf, passed_tf = run_validate(tmp_path, slug="e2e-check", no_terraform=False)
        assert passed_tf is True
        assert {r.check_id: r for r in res_tf}["terraform.validate"].status == "PASS"

    # Switch to native execution: validates build.sh and run.sh instead of Dockerfile
    bdir = tmp_path / "benchmarks" / "e2e-check"
    byaml = yaml.safe_load((bdir / "benchmark.yaml").read_text(encoding="utf-8"))
    byaml["sut"]["execution"] = "native"
    (bdir / "benchmark.yaml").write_text(yaml.safe_dump(byaml, sort_keys=False), encoding="utf-8")
    res_missing_sh, passed_missing_sh = run_validate(tmp_path, slug="e2e-check", no_terraform=True)
    assert passed_missing_sh is False
    assert {r.check_id: r for r in res_missing_sh}["manifest.candidates.sources"].status == "FAIL"

    for c in ("cand-a", "cand-b"):
        (bdir / "sut" / c / "build.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (bdir / "sut" / c / "run.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    res_native, passed_native = run_validate(tmp_path, slug="e2e-check", no_terraform=True)
    assert passed_native is True
    assert "manifest.candidates.base_images" not in {r.check_id for r in res_native}
