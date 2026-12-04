"""Tests for `helpers.agent.host` (host prep, page cache drop, host facts)."""

from __future__ import annotations

from pathlib import Path
import urllib.request

from helpers.agent.host import (
    GCP_BACKGROUND_UNITS,
    GCP_NOFILE_LIMIT,
    GCP_SYSCTLS,
    collect_host_facts,
    drop_page_cache,
    prepare_host,
)


def test_prepare_host_and_drop_cache_noop_on_local(tmp_path: Path) -> None:
    called: list[tuple[str, str]] = []
    stopped: list[str] = []
    limits_file = tmp_path / "limits.conf"
    drop_file = tmp_path / "drop_caches"

    tuning = prepare_host(
        "local",
        sysctl_apply=lambda k, v: called.append((k, v)),
        service_stop=lambda u: stopped.append(u) or "stopped",
        limits_path=limits_file,
        apply_rlimit=False,
    )
    assert tuning["applied"] is False
    assert called == []
    assert stopped == []
    assert tuning["stopped_services"] == {}
    assert not limits_file.exists()

    synced = False

    def fake_sync() -> None:
        nonlocal synced
        synced = True

    assert drop_page_cache("local", drop_caches_path=drop_file, sync_fn=fake_sync) is False
    assert not synced
    assert not drop_file.exists()


def test_prepare_host_and_drop_cache_on_gcp(tmp_path: Path) -> None:
    applied: list[tuple[str, str]] = []
    stopped_units: list[str] = []
    limits_file = tmp_path / "99-perfbench.conf"
    drop_file = tmp_path / "drop_caches"

    def fake_stop(unit: str) -> str:
        stopped_units.append(unit)
        if unit == "apt-daily.service":
            raise RuntimeError("unit not loaded")
        return "stopped"

    tuning = prepare_host(
        "gcp",
        sysctl_apply=lambda k, v: applied.append((k, v)),
        service_stop=fake_stop,
        limits_path=limits_file,
        apply_rlimit=False,
    )
    assert tuning["applied"] is True
    assert dict(applied) == GCP_SYSCTLS
    assert tuning["sysctl"] == GCP_SYSCTLS
    assert tuple(stopped_units) == GCP_BACKGROUND_UNITS
    assert tuning["stopped_services"]["unattended-upgrades.service"] == "stopped"
    assert "ignored" in tuning["stopped_services"]["apt-daily.service"]
    assert tuning["limits"]["nofile"] == GCP_NOFILE_LIMIT
    assert f"* hard nofile {GCP_NOFILE_LIMIT}" in limits_file.read_text(encoding="utf-8")

    synced = False

    def fake_sync() -> None:
        nonlocal synced
        synced = True

    assert drop_page_cache("gcp", drop_caches_path=drop_file, sync_fn=fake_sync) is True
    assert synced
    assert drop_file.read_text(encoding="utf-8") == "3\n"


def test_collect_host_facts_gcp_and_local(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal:       16384000 kB\nMemFree: 1000 kB\n", encoding="utf-8")
    (proc / "cpuinfo").write_text("processor\t: 0\nmodel name\t: Intel Xeon Emerald\n", encoding="utf-8")
    os_rel = tmp_path / "os-release"
    os_rel.write_text('NAME="Ubuntu"\nPRETTY_NAME="Ubuntu 24.04.1 LTS"\n', encoding="utf-8")

    meta_map = {
        "instance/id": "1234567890",
        "instance/machine-type": "projects/999/machineTypes/c4-standard-4",
        "instance/zone": "projects/999/zones/us-central1-a",
        "instance/network-interfaces/0/ip": "10.128.0.5",
        "instance/image": "projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v20261130",
    }

    def fake_meta(req: urllib.request.Request, timeout: float) -> str:
        assert req.get_header("Metadata-flavor") == "Google"
        suffix = req.full_url.split("/computeMetadata/v1/", 1)[1]
        return meta_map[suffix]

    facts_gcp = collect_host_facts(
        "gcp",
        "podman 5.8.6",
        {"applied": True},
        metadata_opener=fake_meta,
        proc_root=proc,
        os_release_path=os_rel,
    )
    expected_keys = {
        "instance_id",
        "machine_type",
        "zone",
        "internal_ip",
        "vcpus",
        "memory_mb",
        "arch",
        "cpu_model",
        "kernel",
        "os",
        "image",
        "container_runtime",
        "host_tuning",
    }
    assert set(facts_gcp.keys()) == expected_keys
    assert facts_gcp["instance_id"] == "1234567890"
    assert facts_gcp["machine_type"] == "c4-standard-4"
    assert facts_gcp["zone"] == "us-central1-a"
    assert facts_gcp["internal_ip"] == "10.128.0.5"
    assert facts_gcp["image"] == "ubuntu-2404-noble-amd64-v20261130"
    assert facts_gcp["memory_mb"] == 16384000 // 1024
    assert facts_gcp["cpu_model"] == "Intel Xeon Emerald"
    assert facts_gcp["os"] == "Ubuntu 24.04.1 LTS"

    facts_local = collect_host_facts(
        "local",
        "podman 5.8.6",
        {"applied": False},
        proc_root=proc,
        os_release_path=os_rel,
    )
    assert set(facts_local.keys()) == expected_keys
    assert facts_local["internal_ip"] == "127.0.0.1"
    assert facts_local["instance_id"] == "local"
