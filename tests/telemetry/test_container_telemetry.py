"""Container integration test: real node_exporter + cgroup_exporter + Prometheus via podman."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from helpers.telemetry import collect, exporters, prometheus


def _write_fake_cgroup(cg_dir: Path) -> None:
    cg_dir.mkdir(parents=True, exist_ok=True)
    (cg_dir / "cpu.stat").write_text(
        "usage_usec 5000000\n"
        "user_usec 3500000\n"
        "system_usec 1500000\n"
        "nr_periods 50\n"
        "nr_throttled 0\n"
        "throttled_usec 0\n",
        encoding="utf-8",
    )
    (cg_dir / "memory.current").write_text("42000000\n", encoding="utf-8")
    (cg_dir / "memory.peak").write_text("48000000\n", encoding="utf-8")
    (cg_dir / "memory.stat").write_text(
        "anon 25000000\nfile 17000000\ninactive_file 10000000\n",
        encoding="utf-8",
    )
    (cg_dir / "pids.current").write_text("4\n", encoding="utf-8")


@pytest.mark.container
def test_real_node_exporter_and_prometheus_collect(tmp_path: Path) -> None:
    run_id = f"test-{int(time.time())}"
    cg_root = tmp_path / "sys_fs_cgroup"
    _write_fake_cgroup(cg_root / "sut.scope")
    pointer = tmp_path / "pointer.json"
    pointer.write_text(
        json.dumps({"candidate": "rust-actix", "cgroup": "/sut.scope"}),
        encoding="utf-8",
    )

    sut_node = None
    lg_node = None
    cg_exp = None
    prom = None
    try:
        cg_exp = exporters.start_cgroup_exporter(
            pointer_path=pointer,
            port=0,
            host="127.0.0.1",
            cgroup_root=cg_root,
        )
        sut_node = exporters.start_node_exporter(
            run_id=run_id,
            role="sut",
            port=0,
            provider="local",
        )
        lg_node = exporters.start_node_exporter(
            run_id=run_id,
            role="loadgen",
            port=0,
            provider="local",
        )
        prom = prometheus.start_prometheus(
            run_id=run_id,
            work_dir=tmp_path / "prom",
            targets={
                "sut_node": f"{sut_node.host}:{sut_node.port}",
                "sut_cgroup": f"{cg_exp.host}:{cg_exp.port}",
                "loadgen_node": f"{lg_node.host}:{lg_node.port}",
            },
            port=0,
            provider="local",
            scrape_interval_s=1,
        )

        start_ts = time.time()
        # Allow Prometheus (~1s scrape interval) to gather at least 2 scrapes
        time.sleep(2.5)
        end_ts = time.time()

        raw = collect.collect_host_samples(prom.url, start_ts, end_ts, scrape_interval_s=1)

        assert raw["sut"]["vcpus"] >= 1
        assert len(raw["sut"]["cpu_seconds"]["ts"]) >= 2
        assert len(raw["sut"]["cpu_seconds"]["read_ts"]) == len(raw["sut"]["cpu_seconds"]["ts"])
        assert len(raw["sut"]["container_cpu_seconds"]["ts"]) >= 2
        assert len(raw["sut"]["container_cpu_seconds"]["read_ts"]) == len(
            raw["sut"]["container_cpu_seconds"]["ts"]
        )
        assert raw["sut"]["container_cpu_seconds"]["total"][-1] == pytest.approx(5.0)
        assert raw["sut"]["container_memory_bytes"]["working_set"][-1] == pytest.approx(32_000_000.0)
        assert raw["sut"]["container_pids"]["value"][-1] == pytest.approx(4.0)
        assert len(raw["sut"]["tcp_retrans_segs"]["ts"]) >= 2
        assert raw["loadgen"]["vcpus"] >= 1
        assert len(raw["loadgen"]["cpu_seconds"]["ts"]) >= 2
        assert len(raw["loadgen"]["cpu_seconds"]["read_ts"]) == len(
            raw["loadgen"]["cpu_seconds"]["ts"]
        )
    finally:
        if prom is not None:
            prometheus.stop_prometheus(prom)
        if lg_node is not None:
            exporters.stop_node_exporter(lg_node)
        if sut_node is not None:
            exporters.stop_node_exporter(sut_node)
        if cg_exp is not None:
            exporters.stop_cgroup_exporter(cg_exp)
