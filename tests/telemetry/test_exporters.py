"""Tests for cgroup_exporter, exporters, prometheus config, and images.json."""

from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.request import urlopen

from helpers.telemetry import cgroup_exporter, exporters, prometheus


def _write_fake_cgroup(
    cg_dir: Path,
    *,
    usage_usec: int = 2_500_000,
    user_usec: int = 1_800_000,
    system_usec: int = 700_000,
    throttled_usec: int = 50_000,
    nr_throttled: int = 4,
    mem_current: int = 50_000_000,
    mem_anon: int = 30_000_000,
    mem_file: int = 20_000_000,
    mem_inactive_file: int = 12_000_000,
    mem_peak: int = 60_000_000,
    pids: int = 16,
) -> None:
    cg_dir.mkdir(parents=True, exist_ok=True)
    (cg_dir / "cpu.stat").write_text(
        f"usage_usec {usage_usec}\n"
        f"user_usec {user_usec}\n"
        f"system_usec {system_usec}\n"
        f"nr_periods 100\n"
        f"nr_throttled {nr_throttled}\n"
        f"throttled_usec {throttled_usec}\n",
        encoding="utf-8",
    )
    (cg_dir / "memory.current").write_text(f"{mem_current}\n", encoding="utf-8")
    (cg_dir / "memory.peak").write_text(f"{mem_peak}\n", encoding="utf-8")
    (cg_dir / "memory.stat").write_text(
        f"anon {mem_anon}\nfile {mem_file}\ninactive_file {mem_inactive_file}\n",
        encoding="utf-8",
    )
    (cg_dir / "pids.current").write_text(f"{pids}\n", encoding="utf-8")


def test_images_json_pinned_by_tag_and_digest() -> None:
    images = exporters.load_tool_images()
    assert set(images.keys()) == {"node_exporter", "prometheus", "k6"}
    pattern = re.compile(r"^[^:@]+/[^:@]+:[^:@]+@sha256:[0-9a-f]{64}$")
    for key, ref in images.items():
        assert pattern.match(ref), f"{key} image not pinned by tag@sha256: {ref}"


def test_cgroup_exporter_render_lifecycle(tmp_path: Path) -> None:
    cg_root = tmp_path / "sys_fs_cgroup"
    cg_rel = "/perfbench.slice/sut-rust.scope"
    _write_fake_cgroup(cg_root / cg_rel.lstrip("/"))
    pointer = tmp_path / "pointer.json"

    # Before pointer file exists: up == 0, no work between scrapes
    text = cgroup_exporter.render_metrics(pointer, cg_root)
    assert 'perfbench_sut_up{candidate=""} 0' in text
    assert "perfbench_sut_cpu_usage_seconds_total" not in text

    # Pointer written with relative cgroup path from /proc/<pid>/cgroup
    pointer.write_text(
        json.dumps({"candidate": "rust-actix", "cgroup": cg_rel}),
        encoding="utf-8",
    )
    text = cgroup_exporter.render_metrics(pointer, cg_root)
    assert 'perfbench_sut_up{candidate="rust-actix"} 1' in text
    assert 'perfbench_sut_cpu_usage_seconds_total{candidate="rust-actix",mode="total"} 2.500000' in text
    assert 'perfbench_sut_cpu_usage_seconds_total{candidate="rust-actix",mode="user"} 1.800000' in text
    assert 'perfbench_sut_cpu_usage_seconds_total{candidate="rust-actix",mode="system"} 0.700000' in text
    assert 'perfbench_sut_cpu_throttled_seconds_total{candidate="rust-actix"} 0.050000' in text
    assert 'perfbench_sut_cpu_throttled_periods_total{candidate="rust-actix"} 4' in text
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="current"} 50000000' in text
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="anon"} 30000000' in text
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="file"} 20000000' in text
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="inactive_file"} 12000000' in text
    # working_set = current - inactive_file = 50_000_000 - 12_000_000 = 38_000_000
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="working_set"} 38000000' in text
    assert 'perfbench_sut_memory_bytes{candidate="rust-actix",kind="peak"} 60000000' in text
    assert 'perfbench_sut_pids{candidate="rust-actix"} 16' in text
    assert 'perfbench_sut_read_time_seconds{candidate="rust-actix"} ' in text

    # Pointer removed at stop -> up == 0 again
    pointer.unlink()
    text_after = cgroup_exporter.render_metrics(pointer, cg_root)
    assert 'perfbench_sut_up{candidate=""} 0' in text_after


def test_cgroup_exporter_http_subprocess(tmp_path: Path) -> None:
    cg_root = tmp_path / "cg"
    cg_dir = cg_root / "unit.scope"
    _write_fake_cgroup(cg_dir, usage_usec=1_000_000)
    pointer = tmp_path / "pointer.json"
    pointer.write_text(
        json.dumps({"candidate": "zig-zzz", "cgroup": "/unit.scope"}),
        encoding="utf-8",
    )

    handle = exporters.start_cgroup_exporter(
        pointer_path=pointer,
        port=0,
        host="127.0.0.1",
        cgroup_root=cg_root,
    )
    try:
        with urlopen(handle.url, timeout=5.0) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
        assert 'perfbench_sut_up{candidate="zig-zzz"} 1' in body
        assert 'perfbench_sut_cpu_usage_seconds_total{candidate="zig-zzz",mode="total"} 1.000000' in body
    finally:
        exporters.stop_cgroup_exporter(handle)


def test_node_exporter_cmd_gcp_vs_local() -> None:
    gcp_cmd = exporters.build_node_exporter_run_cmd(
        runtime_binary="docker",
        run_id="20261204-010203-abcdef1",
        name="perfbench-20261204-010203-abcdef1-sut-node-exporter",
        image="img:v1@sha256:" + "0" * 64,
        port=9100,
        provider="gcp",
    )
    assert "--network=host" in gcp_cmd
    assert "--pid=host" in gcp_cmd
    assert "--label" in gcp_cmd and "perfbench=true" in gcp_cmd
    assert "perfbench.run=20261204-010203-abcdef1" in gcp_cmd
    assert "--collector.disable-defaults" in gcp_cmd
    for c in exporters.NODE_EXPORTER_COLLECTORS:
        assert f"--collector.{c}" in gcp_cmd
    assert "--web.listen-address=:9100" in gcp_cmd
    assert "/proc:/host/proc:ro" not in gcp_cmd

    local_cmd = exporters.build_node_exporter_run_cmd(
        runtime_binary="podman",
        run_id="20261204-010203-abcdef1",
        name="perfbench-20261204-010203-abcdef1-sut-node-exporter",
        image="img:v1@sha256:" + "0" * 64,
        port=19100,
        provider="local",
    )
    assert "--network=host" in local_cmd
    assert "--pid=host" not in local_cmd
    assert "/proc:/host/proc:ro" in local_cmd
    assert "/sys:/host/sys:ro" in local_cmd
    assert "--path.procfs=/host/proc" in local_cmd
    assert "--path.sysfs=/host/sys" in local_cmd
    assert "--web.listen-address=127.0.0.1:19100" in local_cmd


def test_render_prometheus_config_three_jobs() -> None:
    cfg = prometheus.render_prometheus_config(
        targets={
            "sut_node": "10.0.0.2:9100",
            "sut_cgroup": "10.0.0.2:9101",
            "loadgen_node": "127.0.0.1:9100",
        },
        scrape_interval_s=2,
    )
    assert "scrape_interval: 2s" in cfg
    assert 'job_name: "sut_node"' in cfg
    assert 'targets: ["10.0.0.2:9100"]' in cfg
    assert 'job_name: "sut_cgroup"' in cfg
    assert 'targets: ["10.0.0.2:9101"]' in cfg
    assert 'job_name: "loadgen_node"' in cfg
    assert 'targets: ["127.0.0.1:9100"]' in cfg
