"""Real podman end-to-end test running `sut` + `loadgen` with real `helpers.telemetry`."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request
import uuid

import pytest

from helpers.agent.common import AgentServices
from helpers.agent.containers import ContainerRuntime
from helpers.agent.loadgen import LoadgenConfig, run_loadgen
from helpers.agent.sut import SutConfig, run_sut
from helpers.telemetry.collect import collect_host_samples
from helpers.telemetry.exporters import (
    load_tool_images,
    start_cgroup_exporter,
    start_node_exporter,
    stop_cgroup_exporter,
    stop_node_exporter,
)
from helpers.telemetry.prometheus import start_prometheus, stop_prometheus
from tests.agent.fakes import FileBus, make_test_job


@pytest.mark.container
def test_podman_sut_and_loadgen_end_to_end(tmp_path: Path) -> None:
    podman = shutil.which("podman")
    if not podman:
        pytest.skip("podman not installed")

    uid = uuid.uuid4().hex[:7]
    fixture_ctx = Path(__file__).resolve().parent / "fixture_sut"
    bus = FileBus(tmp_path / "bus")
    job = make_test_job(fixture_ctx, trials=1, provider="local", candidates=["fixture-py"])
    job["run_id"] = f"20261204-010000-{uid}"
    job["benchmark"]["slug"] = f"e2e-{uid}"
    job["images"] = load_tool_images()
    job["sut"]["resources"] = {"cpus": 1, "memory_mb": 128}
    job["conformance"].append(
        {
            "name": "json",
            "request": {"method": "GET", "path": "/json"},
            "expect": {"status": 200, "json": {"message": "Hello, world!"}, "headers": {"content-type": "application/json"}},
        }
    )
    job["scenarios"][0]["idle_sample_s"] = 1.0
    job["scenarios"][0]["cooldown_s"] = 0.2

    bus.put_json("job.json", job)
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T01:00:00Z"})

    def fake_ensure_driver_images(job_doc: dict, runtime: ContainerRuntime) -> dict[str, str]:
        return {"ramp-http": "fake-driver:0"}

    def fake_run_driver(scenario: dict, target: dict, out_dir: Path, **_: object) -> None:
        base = f"{target['scheme']}://{target['host']}:{target['port']}"
        ok_count = 0
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/hello", timeout=2.0) as resp:
                if resp.status == 200:
                    resp.read()
                    ok_count += 1
            time.sleep(0.05)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(
            json.dumps(
                {
                    "driver": "ramp-http",
                    "driver_version": "0.1.0",
                    "load_model": "closed-loop",
                    "response_sample": {"status": 200, "headers_bytes": 80, "body_bytes": 13},
                }
            ),
            encoding="utf-8",
        )
        (out_dir / "intervals.jsonl").write_text(
            json.dumps({"t_s": 0.0, "t_end_s": 2.0, "stage": 1, "phase": "hold", "clients": 1, "requests": ok_count, "ok": ok_count}) + "\n",
            encoding="utf-8",
        )

    def fake_validate_driver(out_dir: Path) -> None:
        assert (out_dir / "summary.json").is_file()
        assert (out_dir / "intervals.jsonl").is_file()

    services = AgentServices(
        start_node_exporter=start_node_exporter,
        stop_node_exporter=stop_node_exporter,
        start_cgroup_exporter=start_cgroup_exporter,
        stop_cgroup_exporter=stop_cgroup_exporter,
        start_prometheus=start_prometheus,
        stop_prometheus=stop_prometheus,
        collect_host_samples=collect_host_samples,
        ensure_driver_images=fake_ensure_driver_images,
        run_driver=fake_run_driver,
        validate_driver_output=fake_validate_driver,
    )

    sut_rt = ContainerRuntime(job["run_id"], binary=podman, role="sut")
    lg_rt = ContainerRuntime(job["run_id"], binary=podman, role="loadgen")
    built_image: str | None = None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_sut = pool.submit(
                run_sut,
                bus,
                job=job,
                epoch_doc={"epoch": 1},
                work_dir=tmp_path / "sut_work",
                bundle_root=tmp_path,
                runtime=sut_rt,
                services=services,
                config=SutConfig(idle_poll_s=0.05, running_poll_s=0.1, readiness_poll_s=0.05, heartbeat_s=1.0),
            )
            f_lg = pool.submit(
                run_loadgen,
                bus,
                job=job,
                epoch_doc={"epoch": 1},
                work_dir=tmp_path / "lg_work",
                runtime=lg_rt,
                services=services,
                config=LoadgenConfig(poll_s=0.05, heartbeat_s=1.0, scrape_settle_s=2.5, ready_timeout_s=120.0, ack_timeout_s=30.0),
            )
            sut_rc = f_sut.result(timeout=120)
            lg_rc = f_lg.result(timeout=120)

        assert sut_rc == 0
        assert lg_rc == 0
        assert bus.exists("status/complete.json")
        assert not bus.exists("status/failed.json")

        ready = bus.get_json("sut/ready-e1.json")
        built_image = ready["candidates"]["fixture-py"]["image"]
        assert built_image.startswith(f"perfbench-{job['benchmark']['slug']}-fixture-py:")
        assert ready["candidates"]["fixture-py"]["image_size_bytes"] > 0

        ack_start = bus.get_json("ack/e1/000001.json")
        assert ack_start["ok"] is True
        assert ack_start["port"] != 8080
        assert ack_start["cgroup"] and ack_start["cgroup"].startswith("/")

        host_raw = bus.get_json("units/e1/t1-plaintext-fixture-py/host_raw.json")
        assert host_raw is not None
        assert len(host_raw["sut"]["cpu_seconds"]["ts"]) >= 1
        assert len(host_raw["sut"]["container_memory_bytes"]["current"]) >= 1
        assert max(host_raw["sut"]["container_memory_bytes"]["current"]) > 0
        assert len(host_raw["loadgen"]["cpu_seconds"]["ts"]) >= 1

        unit_doc = bus.get_json("units/e1/t1-plaintext-fixture-py/unit.json")
        assert unit_doc["status"] == "ok"
        assert unit_doc["conformance"]["ok"] is True
        assert unit_doc["stop"]["exit_code"] in (0, 143, -15)

        assert not (tmp_path / "sut_work" / "cgroup_pointer.json").exists()

        ps = subprocess.run(
            [podman, "ps", "-a", "-q", "--filter", f"label=perfbench.run={job['run_id']}"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert ps.stdout.strip() == ""
    finally:
        sut_rt.cleanup_run()
        lg_rt.cleanup_run()
        if built_image:
            subprocess.run([podman, "rmi", "-f", built_image], check=False, capture_output=True)
