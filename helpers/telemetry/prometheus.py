"""Prometheus configuration and container lifecycle control."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import time
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from helpers.telemetry.exporters import (
    detect_runtime,
    find_free_port,
    load_tool_images,
    wait_http_ready,
)

PROMETHEUS_JOBS: tuple[str, ...] = ("sut_node", "sut_cgroup", "loadgen_node")


@dataclass(frozen=True)
class PrometheusHandle:
    """Running Prometheus container handle."""

    container_id: str
    name: str
    host: str
    port: int
    url: str
    config_path: Path
    run_id: str
    runtime_binary: str | None = None
    container_runtime: Any | None = None


def render_prometheus_config(
    *,
    targets: dict[str, str],
    scrape_interval_s: int = 2,
) -> str:
    """Render prometheus.yml for the three contracted jobs."""
    if scrape_interval_s <= 0:
        raise ValueError(f"scrape_interval_s must be positive, got {scrape_interval_s}")
    for job in PROMETHEUS_JOBS:
        if not targets.get(job):
            raise ValueError(f"Missing target address for Prometheus job {job!r}")

    lines = [
        "global:",
        f"  scrape_interval: {scrape_interval_s}s",
        f"  evaluation_interval: {scrape_interval_s}s",
        "",
        "scrape_configs:",
    ]
    for job in PROMETHEUS_JOBS:
        target = targets[job]
        lines.extend([
            f'  - job_name: "{job}"',
            "    static_configs:",
            f'      - targets: ["{target}"]',
        ])
    return "\n".join(lines) + "\n"


def build_prometheus_run_cmd(
    *,
    runtime_binary: str,
    run_id: str,
    name: str,
    image: str,
    config_path: Path,
    port: int,
    provider: str,
    bind_host: str = "127.0.0.1",
) -> list[str]:
    """Build the container run command for Prometheus."""
    listen_addr = f":{port}" if provider == "gcp" else f"{bind_host}:{port}"
    return [
        runtime_binary,
        "run",
        "-d",
        "--name",
        name,
        "--label",
        "perfbench=true",
        "--label",
        f"perfbench.run={run_id}",
        "--network=host",
        "-v",
        f"{config_path}:/etc/prometheus/prometheus.yml:ro",
        image,
        "--config.file=/etc/prometheus/prometheus.yml",
        "--storage.tsdb.path=/prometheus",
        f"--web.listen-address={listen_addr}",
    ]


def wait_prometheus_ready(
    url: str,
    *,
    jobs: tuple[str, ...] = PROMETHEUS_JOBS,
    require_targets_up: bool = True,
    timeout_s: float = 30.0,
    poll_s: float = 0.25,
) -> None:
    """Wait until Prometheus /-/ready is 200 and scrape targets are registered/up."""
    deadline = time.monotonic() + timeout_s
    wait_http_ready(f"{url.rstrip('/')}/-/ready", timeout_s=timeout_s, poll_s=poll_s)
    last_state = ""
    while time.monotonic() < deadline:
        try:
            with urlopen(f"{url.rstrip('/')}/api/v1/targets", timeout=3.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            active = (payload.get("data") or {}).get("activeTargets") or []
            by_job = {
                str((item.get("labels") or {}).get("job", "")): item for item in active
            }
            if all(job in by_job for job in jobs):
                if not require_targets_up or all(
                    by_job[job].get("health") == "up" for job in jobs
                ):
                    return
                last_state = f"targets health={ {j: by_job[j].get('health') for j in jobs} }"
            else:
                last_state = f"active jobs={sorted(by_job)}"
        except (URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
            last_state = str(exc)
        time.sleep(poll_s)
    raise TimeoutError(
        f"Timed out after {timeout_s}s waiting for Prometheus targets at {url}: {last_state}"
    )


def start_prometheus(
    *,
    run_id: str,
    work_dir: Path,
    targets: dict[str, str],
    port: int = 0,
    provider: str = "local",
    scrape_interval_s: int = 2,
    image: str | None = None,
    runtime: Any | None = None,
    wait_ready: bool = True,
    require_targets_up: bool = True,
    timeout_s: float = 30.0,
) -> PrometheusHandle:
    """Write Prometheus config, start the container, and wait until /-/ready."""
    is_gcp = provider == "gcp"
    bind_host = "0.0.0.0" if is_gcp else "127.0.0.1"
    check_host = "127.0.0.1"
    if port <= 0:
        port = 9090 if is_gcp else find_free_port(bind_host)

    work_dir.mkdir(parents=True, exist_ok=True)
    # Prometheus runs as "nobody" inside the container; allow traverse/read.
    work_dir.chmod(0o755)
    config_path = work_dir / "prometheus.yml"
    config_path.write_text(
        render_prometheus_config(targets=targets, scrape_interval_s=scrape_interval_s),
        encoding="utf-8",
    )
    config_path.chmod(0o644)

    resolved_image = image or load_tool_images()["prometheus"]
    short_name = "prometheus"
    full_name = f"perfbench-{run_id}-{short_name}"
    listen_addr = f":{port}" if is_gcp else f"{bind_host}:{port}"
    prom_cmd = [
        "--config.file=/etc/prometheus/prometheus.yml",
        "--storage.tsdb.path=/prometheus",
        f"--web.listen-address={listen_addr}",
    ]

    if runtime is not None:
        if hasattr(runtime, "pull"):
            runtime.pull(resolved_image, if_missing=True)
        handle = runtime.run_detached(
            resolved_image,
            name=short_name,
            command=prom_cmd,
            network="host",
            mounts=[(config_path, "/etc/prometheus/prometheus.yml", True)],
        )
        container_id = str(handle.container_id)
        container_name = str(handle.name)
        runtime_binary = None
    else:
        runtime_binary = detect_runtime()
        run_cmd = build_prometheus_run_cmd(
            runtime_binary=runtime_binary,
            run_id=run_id,
            name=full_name,
            image=resolved_image,
            config_path=config_path,
            port=port,
            provider=provider,
            bind_host=bind_host,
        )
        proc = subprocess.run(
            run_cmd,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to start Prometheus ({proc.returncode}): {proc.stderr.strip()}"
            )
        container_id = proc.stdout.strip()
        container_name = full_name

    url = f"http://{check_host}:{port}"
    prom_handle = PrometheusHandle(
        container_id=container_id,
        name=container_name,
        host=check_host,
        port=port,
        url=url,
        config_path=config_path,
        run_id=run_id,
        runtime_binary=runtime_binary,
        container_runtime=runtime,
    )
    if wait_ready:
        try:
            wait_prometheus_ready(
                url,
                require_targets_up=require_targets_up,
                timeout_s=timeout_s,
            )
        except Exception:
            stop_prometheus(prom_handle)
            raise
    return prom_handle


def stop_prometheus(handle: PrometheusHandle) -> None:
    """Stop and remove only the Prometheus container created by start_prometheus."""
    if handle.container_runtime is not None:
        handle.container_runtime.stop_and_remove(handle.container_id)
        return
    if handle.runtime_binary is None:
        return
    subprocess.run(
        [handle.runtime_binary, "rm", "-f", handle.container_id],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
