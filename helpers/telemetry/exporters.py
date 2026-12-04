"""Lifecycle control for node_exporter and cgroup_exporter."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

NODE_EXPORTER_COLLECTORS: tuple[str, ...] = (
    "cpu",
    "meminfo",
    "netdev",
    "loadavg",
    "stat",
    "netstat",
    "sockstat",
    "filefd",
    "time",
)

IMAGES_PATH = Path(__file__).with_name("images.json")


@dataclass(frozen=True)
class ExporterHandle:
    """Running node_exporter container handle."""

    container_id: str
    name: str
    host: str
    port: int
    url: str
    run_id: str
    runtime_binary: str | None = None
    container_runtime: Any | None = None


@dataclass(frozen=True)
class CgroupExporterHandle:
    """Running cgroup_exporter subprocess handle."""

    process: subprocess.Popen[bytes]
    host: str
    port: int
    url: str
    pointer_path: Path


def load_tool_images(path: Path | None = None) -> dict[str, str]:
    """Load pinned tool image references from images.json."""
    target = path or IMAGES_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {target}")
    return {str(k): str(v) for k, v in data.items()}


def find_free_port(host: str = "127.0.0.1") -> int:
    """Bind an ephemeral TCP port on host and return the port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def detect_runtime(preferred: str | None = None) -> str:
    """Choose container runtime: preferred / env override, else docker, else podman."""
    override = preferred or os.environ.get("PERFBENCH_CONTAINER_RUNTIME")
    if override:
        resolved = shutil.which(override)
        if resolved is None:
            raise RuntimeError(f"Configured container runtime not found: {override}")
        return resolved
    for candidate in ("docker", "podman"):
        resolved = shutil.which(candidate)
        if resolved is not None:
            return resolved
    raise RuntimeError("No container runtime found (expected docker or podman)")


def wait_http_ready(url: str, *, timeout_s: float = 30.0, poll_s: float = 0.2) -> None:
    """Poll url until it returns HTTP 200 or timeout_s expires."""
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except (URLError, OSError, TimeoutError) as exc:
            last_err = exc
        time.sleep(poll_s)
    raise TimeoutError(f"Timed out after {timeout_s}s waiting for {url}: {last_err}")


def node_exporter_args(
    *,
    listen_address: str,
    mount_host_paths: bool,
) -> list[str]:
    """Build node_exporter CLI flags with only the contracted collectors."""
    args = ["--collector.disable-defaults"]
    args.extend(f"--collector.{c}" for c in NODE_EXPORTER_COLLECTORS)
    if mount_host_paths:
        args.extend(["--path.procfs=/host/proc", "--path.sysfs=/host/sys"])
    args.append(f"--web.listen-address={listen_address}")
    return args


def build_node_exporter_run_cmd(
    *,
    runtime_binary: str,
    run_id: str,
    name: str,
    image: str,
    port: int,
    provider: str,
    bind_host: str = "127.0.0.1",
) -> list[str]:
    """Build the container run command for node_exporter."""
    is_gcp = provider == "gcp"
    listen_addr = f":{port}" if is_gcp else f"{bind_host}:{port}"
    cmd = [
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
    ]
    if is_gcp:
        cmd.append("--pid=host")
    else:
        cmd.extend(["-v", "/proc:/host/proc:ro", "-v", "/sys:/host/sys:ro"])
    cmd.append(image)
    cmd.extend(node_exporter_args(listen_address=listen_addr, mount_host_paths=not is_gcp))
    return cmd


def _run_checked(cmd: list[str], *, timeout_s: float = 60.0) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def start_node_exporter(
    *,
    run_id: str,
    role: str = "sut",
    port: int = 0,
    provider: str = "local",
    image: str | None = None,
    runtime: Any | None = None,
    wait_ready: bool = True,
    timeout_s: float = 30.0,
) -> ExporterHandle:
    """Start the node_exporter container and optionally wait until /metrics is ready."""
    is_gcp = provider == "gcp"
    bind_host = "0.0.0.0" if is_gcp else "127.0.0.1"
    check_host = "127.0.0.1"
    if port <= 0:
        port = 9100 if is_gcp else find_free_port(bind_host)

    resolved_image = image or load_tool_images()["node_exporter"]
    short_name = f"{role}-node-exporter"
    full_name = f"perfbench-{run_id}-{short_name}"
    listen_addr = f":{port}" if is_gcp else f"{bind_host}:{port}"
    exporter_cmd = node_exporter_args(listen_address=listen_addr, mount_host_paths=not is_gcp)
    mounts: list[tuple[str, str, bool]] = (
        [] if is_gcp else [("/proc", "/host/proc", True), ("/sys", "/host/sys", True)]
    )

    if runtime is not None:
        if hasattr(runtime, "pull"):
            runtime.pull(resolved_image, if_missing=True)
        handle = runtime.run_detached(
            resolved_image,
            name=short_name,
            command=exporter_cmd,
            network="host",
            mounts=mounts or None,
            pid_mode="host" if is_gcp else None,
        )
        container_id = str(handle.container_id)
        container_name = str(handle.name)
        runtime_binary = None
    else:
        runtime_binary = detect_runtime()
        run_cmd = build_node_exporter_run_cmd(
            runtime_binary=runtime_binary,
            run_id=run_id,
            name=full_name,
            image=resolved_image,
            port=port,
            provider=provider,
            bind_host=bind_host,
        )
        container_id = _run_checked(run_cmd, timeout_s=120.0)
        container_name = full_name

    url = f"http://{check_host}:{port}/metrics"
    exp_handle = ExporterHandle(
        container_id=container_id,
        name=container_name,
        host=check_host,
        port=port,
        url=url,
        run_id=run_id,
        runtime_binary=runtime_binary,
        container_runtime=runtime,
    )
    if wait_ready:
        try:
            wait_http_ready(url, timeout_s=timeout_s)
        except Exception:
            stop_node_exporter(exp_handle)
            raise
    return exp_handle


def stop_node_exporter(handle: ExporterHandle) -> None:
    """Stop and remove only the node_exporter container created by start_node_exporter."""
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


def start_cgroup_exporter(
    *,
    pointer_path: Path,
    port: int = 0,
    host: str = "127.0.0.1",
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    python_exe: str | None = None,
    wait_ready: bool = True,
    timeout_s: float = 15.0,
) -> CgroupExporterHandle:
    """Start cgroup_exporter as a background subprocess and wait until ready."""
    chosen_port = port if port > 0 else find_free_port(host if host != "0.0.0.0" else "127.0.0.1")
    exe = python_exe or sys.executable
    cmd = [
        exe,
        "-m",
        "helpers.telemetry.cgroup_exporter",
        "--host",
        host,
        "--port",
        str(chosen_port),
        "--pointer",
        str(pointer_path),
        "--cgroup-root",
        str(cgroup_root),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    check_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{check_host}:{chosen_port}/metrics"
    handle = CgroupExporterHandle(
        process=proc,
        host=check_host,
        port=chosen_port,
        url=url,
        pointer_path=pointer_path,
    )
    if wait_ready:
        try:
            wait_http_ready(f"http://{check_host}:{chosen_port}/healthz", timeout_s=timeout_s)
        except Exception:
            stop_cgroup_exporter(handle)
            raise
    return handle


def stop_cgroup_exporter(handle: CgroupExporterHandle, *, timeout_s: float = 5.0) -> None:
    """Terminate the cgroup_exporter subprocess cleanly."""
    proc = handle.process
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=timeout_s)
