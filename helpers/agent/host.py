"""Host preparation (GCP sysctl/limits/cache drop) and host facts collection."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import platform
import resource
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from helpers.common.errors import BenchError
from helpers.common.proc import run as proc_run

_METADATA_BASE = "http://metadata.google.internal/computeMetadata/v1/"

GCP_SYSCTLS: dict[str, str] = {
    "fs.file-max": "2097152",
    "fs.nr_open": "2097152",
    "net.core.somaxconn": "65535",
    "net.core.netdev_max_backlog": "16384",
    "net.ipv4.tcp_max_syn_backlog": "16384",
    "net.ipv4.ip_local_port_range": "1024 65535",
    "net.ipv4.tcp_tw_reuse": "1",
    "net.ipv4.tcp_fin_timeout": "15",
}

GCP_NOFILE_LIMIT = 1048576

GCP_BACKGROUND_UNITS: tuple[str, ...] = (
    "unattended-upgrades.service",
    "apt-daily.timer",
    "apt-daily.service",
    "apt-daily-upgrade.timer",
    "apt-daily-upgrade.service",
)


class HostPrepError(BenchError):
    """Error during host preparation or metadata collection."""


def _default_sysctl_apply(key: str, value: str, log: logging.Logger | None) -> None:
    proc_run(["sysctl", "-w", f"{key}={value}"], timeout_s=15.0, check=True, log=log)


def _default_service_stop(unit: str, log: logging.Logger | None) -> str:
    res = proc_run(["systemctl", "stop", unit], timeout_s=15.0, check=False, log=log)
    if res.returncode == 0:
        return "stopped"
    detail = (res.stderr or res.stdout or f"rc={res.returncode}").strip().splitlines()[-1]
    return f"ignored: {detail}"


def prepare_host(
    provider: str,
    *,
    sysctl_apply: Callable[[str, str], None] | None = None,
    service_stop: Callable[[str], str] | None = None,
    limits_path: Path = Path("/etc/security/limits.d/99-perfbench.conf"),
    apply_rlimit: bool = True,
    log: logging.Logger | None = None,
) -> dict[str, Any]:
    """Apply sysctl, limits, and stop background apt units on `gcp`; no-op on `local`."""
    if provider != "gcp":
        return {"applied": False, "reason": f"provider={provider}", "sysctl": {}, "limits": {}, "stopped_services": {}}

    logger = log or logging.getLogger(__name__)
    applier = sysctl_apply or (lambda k, v: _default_sysctl_apply(k, v, logger))
    stopper = service_stop or (lambda unit: _default_service_stop(unit, logger))

    applied_sysctls: dict[str, str] = {}
    sysctl_errors: dict[str, str] = {}
    for key, val in GCP_SYSCTLS.items():
        try:
            applier(key, val)
            applied_sysctls[key] = val
        except Exception as exc:
            logger.warning("Failed setting sysctl %s=%s: %s", key, val, exc)
            sysctl_errors[key] = str(exc)

    stopped_services: dict[str, str] = {}
    for unit in GCP_BACKGROUND_UNITS:
        try:
            stopped_services[unit] = stopper(unit)
        except Exception as exc:
            logger.warning("Ignoring failure stopping %s: %s", unit, exc)
            stopped_services[unit] = f"ignored: {exc}"

    limits_info: dict[str, Any] = {"nofile": GCP_NOFILE_LIMIT}
    if apply_rlimit:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (GCP_NOFILE_LIMIT, GCP_NOFILE_LIMIT))
            limits_info["process_rlimit_applied"] = True
        except (OSError, ValueError) as exc:
            logger.warning("Could not set process RLIMIT_NOFILE to %d: %s", GCP_NOFILE_LIMIT, exc)
            limits_info["process_rlimit_applied"] = False
            limits_info["process_rlimit_error"] = str(exc)

    try:
        limits_path.parent.mkdir(parents=True, exist_ok=True)
        limits_path.write_text(
            f"* soft nofile {GCP_NOFILE_LIMIT}\n"
            f"* hard nofile {GCP_NOFILE_LIMIT}\n"
            f"root soft nofile {GCP_NOFILE_LIMIT}\n"
            f"root hard nofile {GCP_NOFILE_LIMIT}\n",
            encoding="utf-8",
        )
        limits_info["limits_file"] = str(limits_path)
    except OSError as exc:
        logger.warning("Could not write %s: %s", limits_path, exc)
        limits_info["limits_file_error"] = str(exc)

    result: dict[str, Any] = {
        "applied": True,
        "sysctl": applied_sysctls,
        "limits": limits_info,
        "stopped_services": stopped_services,
    }
    if sysctl_errors:
        result["sysctl_errors"] = sysctl_errors
    return result


def drop_page_cache(
    provider: str,
    *,
    drop_caches_path: Path = Path("/proc/sys/vm/drop_caches"),
    sync_fn: Callable[[], None] = os.sync,
) -> bool:
    """Sync and drop the Linux page cache before each candidate on `gcp`."""
    if provider != "gcp":
        return False
    sync_fn()
    drop_caches_path.write_text("3\n", encoding="utf-8")
    return True


def _fetch_metadata(
    path: str,
    *,
    timeout_s: float = 3.0,
    retries: int = 3,
    opener: Callable[[urllib.request.Request, float], str] | None = None,
) -> str:
    url = f"{_METADATA_BASE}{path.lstrip('/')}"
    req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})

    def _default_open(request: urllib.request.Request, timeout: float) -> str:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.read().decode("utf-8").strip()

    open_fn = opener or _default_open
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            return open_fn(req, timeout_s)
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.5)
    raise HostPrepError(f"Failed reading GCE metadata {path!r}: {last_exc}")


def _read_memory_mb(proc_root: Path) -> int:
    meminfo = proc_root / "meminfo"
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) // 1024
    except OSError:
        pass
    return 0


def _read_cpu_model(proc_root: Path) -> str:
    cpuinfo = proc_root / "cpuinfo"
    try:
        for line in cpuinfo.read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            key_clean = key.strip().lower()
            if key_clean in ("model name", "model", "processor"):
                val_clean = val.strip()
                if val_clean and not val_clean.isdigit():
                    return val_clean
    except OSError:
        pass
    return platform.processor() or "unknown"


def _read_os_pretty(os_release_path: Path) -> str:
    try:
        for line in os_release_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                val = line.split("=", 1)[1].strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                return val
    except OSError:
        pass
    return platform.platform()


def _normalize_arch(machine: str) -> str:
    m = machine.lower()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    return m


def collect_host_facts(
    provider: str,
    container_runtime: str,
    host_tuning: dict[str, Any],
    *,
    metadata_opener: Callable[[urllib.request.Request, float], str] | None = None,
    proc_root: Path = Path("/proc"),
    os_release_path: Path = Path("/etc/os-release"),
) -> dict[str, Any]:
    """Collect contract 6 host facts (`hosts/e<E>/<role>.json`) without shelling out to gcloud."""
    if provider == "gcp":
        instance_id = _fetch_metadata("instance/id", opener=metadata_opener)
        machine_type = _fetch_metadata("instance/machine-type", opener=metadata_opener).rsplit("/", 1)[-1]
        zone = _fetch_metadata("instance/zone", opener=metadata_opener).rsplit("/", 1)[-1]
        internal_ip = _fetch_metadata("instance/network-interfaces/0/ip", opener=metadata_opener)
        image = _fetch_metadata("instance/image", opener=metadata_opener).rsplit("/", 1)[-1]
    else:
        instance_id = "local"
        machine_type = "local"
        zone = "local"
        internal_ip = "127.0.0.1"
        image = "local"

    return {
        "instance_id": instance_id,
        "machine_type": machine_type,
        "zone": zone,
        "internal_ip": internal_ip,
        "vcpus": os.cpu_count() or 1,
        "memory_mb": _read_memory_mb(proc_root),
        "arch": _normalize_arch(platform.machine()),
        "cpu_model": _read_cpu_model(proc_root),
        "kernel": platform.release(),
        "os": _read_os_pretty(os_release_path),
        "image": image,
        "container_runtime": container_runtime,
        "host_tuning": host_tuning,
    }
