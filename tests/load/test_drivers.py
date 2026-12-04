"""Fast unit tests for helpers/load/drivers.py using a fake ContainerRuntime."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, write_json, write_jsonl
from helpers.load.drivers import (
    DriverValidationError,
    build_ramp_http_config,
    ensure_driver_images,
    run_driver,
)


@dataclass
class FakeBuildResult:
    image: str
    image_size_bytes: int = 12_345_678
    build_seconds: float = 0.5


@dataclass
class FakePullResult:
    image: str
    image_size_bytes: int = 10_000_000
    pull_seconds: float = 0.2


@dataclass
class FakeForegroundResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class FakeContainerRuntime:
    def __init__(
        self,
        run_id: str = "20261204-000000-abc1234",
        *,
        exit_code: int = 0,
        stderr: str = "",
        write_valid_output: bool = True,
    ) -> None:
        self.run_id = run_id
        self.exit_code = exit_code
        self.stderr = stderr
        self.write_valid_output = write_valid_output
        self.build_calls: list[dict[str, Any]] = []
        self.pull_calls: list[dict[str, Any]] = []
        self.run_calls: list[dict[str, Any]] = []
        self.seen_config: dict[str, Any] | None = None

    def build(
        self,
        context_dir: Path,
        *,
        tag: str | None = None,
        slug: str | None = None,
        name: str | None = None,
        dockerfile: str = "Dockerfile",
        labels: dict[str, str] | None = None,
        timeout_s: float = 1800.0,
    ) -> FakeBuildResult:
        self.build_calls.append(
            {"context_dir": Path(context_dir), "tag": tag, "slug": slug, "name": name}
        )
        return FakeBuildResult(image=f"perfbench-{slug}-{name}:deadbeef1234")

    def pull(
        self,
        image: str,
        *,
        if_missing: bool = False,
        timeout_s: float = 600.0,
    ) -> FakePullResult:
        self.pull_calls.append({"image": image, "if_missing": if_missing})
        return FakePullResult(image=image)

    def run_foreground(
        self,
        image: str,
        *,
        name: str,
        command: list[str] | None = None,
        entrypoint: str | None = None,
        env: dict[str, str] | None = None,
        cpus: float | None = None,
        memory_mb: int | None = None,
        nofile: int | None = None,
        network: str = "host",
        publish: dict[int, int] | None = None,
        mounts: list[tuple[Path | str, str, bool]] | None = None,
        user: str | None = None,
        workdir: str | None = None,
        labels: dict[str, str] | None = None,
        timeout_s: float = 600.0,
    ) -> FakeForegroundResult:
        self.run_calls.append(
            {
                "image": image,
                "name": name,
                "command": command,
                "nofile": nofile,
                "network": network,
                "mounts": mounts,
                "timeout_s": timeout_s,
            }
        )
        assert mounts is not None
        mount_map = {dst: (Path(src), ro) for src, dst, ro in mounts}
        cfg_dir, cfg_ro = mount_map["/config"]
        out_dir, out_ro = mount_map["/out"]
        assert cfg_ro is True
        assert out_ro is False
        self.seen_config = read_json(cfg_dir / "config.json")

        if self.exit_code == 0 and self.write_valid_output:
            zero_err = {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
            lat = {
                "p50": 0.5, "p90": 0.9, "p95": 1.1, "p99": 2.0,
                "p999": 3.0, "max": 4.0, "mean": 0.6,
            }
            write_jsonl(
                out_dir / "intervals.jsonl",
                [
                    {
                        "t_s": 0.0, "t_end_s": 1.0, "ts": 1764818100.0,
                        "stage": 1, "phase": "hold", "clients": 8,
                        "requests": 100, "ok": 100, "errors": zero_err,
                        "rps": 100.0, "bytes_in": 13000, "latency_ms": lat,
                    }
                ],
            )
            write_json(
                out_dir / "summary.json",
                {
                    "driver": "ramp-http",
                    "driver_version": "0.1.0",
                    "load_model": "closed-loop",
                    "started_at": "2026-12-04T00:00:00.000Z",
                    "finished_at": "2026-12-04T00:00:01.000Z",
                    "load_started_ts": 1764818100.0,
                    "config": self.seen_config,
                    "stages": [
                        {
                            "stage": 1, "clients": 8, "duration_s": 1.0, "measured_s": 1.0,
                            "requests": 100, "ok": 100, "errors": zero_err,
                            "error_rate": 0.0, "rps": 100.0, "bytes_in": 13000,
                            "latency_ms": lat,
                        }
                    ],
                    "totals": {
                        "requests": 100, "ok": 100, "errors": zero_err,
                        "error_rate": 0.0, "measured_s": 1.0,
                    },
                    "response_sample": {"status": 200, "headers_bytes": 117, "body_bytes": 13},
                },
            )
        return FakeForegroundResult(exit_code=self.exit_code, stderr=self.stderr)


def _sample_scenario() -> dict[str, Any]:
    return {
        "name": "plaintext",
        "driver": "ramp-http",
        "request": {"method": "GET", "path": "/hello", "headers": {}, "body_b64": None},
        "warmup": {"clients": 4, "duration_s": 1},
        "stages": [{"clients": 8, "duration_s": 3}],
        "think_time_ms": 10,
        "think_time_jitter": 0.1,
        "request_timeout_ms": 1000,
        "interval_s": 1,
        "settle_s": 1,
    }


def _sample_job(scenario: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": "20261204-000000-abc1234",
        "scenarios": [scenario],
        "images": {"k6": "grafana/k6@sha256:0000"},
        "limits": {"unit_timeout_s": 120},
    }


def test_build_ramp_http_config_maps_fields() -> None:
    sc = _sample_scenario()
    cfg = build_ramp_http_config(sc, {"scheme": "http", "host": "10.0.0.2", "port": 8080})
    assert cfg["target"] == {"scheme": "http", "host": "10.0.0.2", "port": 8080}
    assert cfg["out_dir"] == "/out"
    assert cfg["request"]["path"] == "/hello"
    assert cfg["stages"] == [{"clients": 8, "duration_s": 3}]
    assert cfg["settle_s"] == 1
    assert cfg["think_time_ms"] == 10


def test_ensure_driver_images_caches_build_across_run_driver_calls(tmp_path: Path) -> None:
    sc = _sample_scenario()
    job = _sample_job(sc)
    rt = FakeContainerRuntime()

    imgs = ensure_driver_images(job, rt)
    assert imgs["ramp-http"] == "perfbench-driver-ramp-http:deadbeef1234"
    assert len(rt.build_calls) == 1
    assert rt.build_calls[0]["slug"] == "driver"
    assert rt.build_calls[0]["name"] == "ramp-http"

    run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 18080}, tmp_path / "u1", job=job, runtime=rt)
    run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 18081}, tmp_path / "u2", job=job, runtime=rt)
    # Build was reused from cache; run_foreground invoked twice.
    assert len(rt.build_calls) == 1
    assert len(rt.run_calls) == 2
    assert rt.run_calls[0]["network"] == "host"
    assert rt.run_calls[0]["command"] == ["--config", "/config/config.json"]
    assert rt.run_calls[0]["nofile"] is not None and rt.run_calls[0]["nofile"] > 0
    assert rt.seen_config is not None
    assert rt.seen_config["target"]["port"] == 18081


def test_run_driver_raises_on_nonzero_exit(tmp_path: Path) -> None:
    sc = _sample_scenario()
    job = _sample_job(sc)
    rt = FakeContainerRuntime(exit_code=2, stderr="error: bad config")
    with pytest.raises(BenchError, match="exited with status 2.*bad config"):
        run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path, job=job, runtime=rt)


def test_run_driver_raises_validation_error_when_outputs_missing(tmp_path: Path) -> None:
    sc = _sample_scenario()
    job = _sample_job(sc)
    rt = FakeContainerRuntime(exit_code=0, write_valid_output=False)
    with pytest.raises(DriverValidationError, match="Missing required"):
        run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path, job=job, runtime=rt)


def test_run_driver_rejects_unimplemented_and_unknown_drivers(tmp_path: Path) -> None:
    job = _sample_job(_sample_scenario())
    rt = FakeContainerRuntime()
    for drv, pattern in (("k6", "wave 2"), ("custom", "wave 2"), ("bogus", "Unknown load driver")):
        sc = {**_sample_scenario(), "driver": drv}
        with pytest.raises(BenchError, match=pattern):
            run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path, job=job, runtime=rt)
