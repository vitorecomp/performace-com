"""Container metadata, runtime discovery, cgroup lookup, and context hashing helpers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import resource
import shutil

from helpers.common.errors import BenchError


class ContainerError(BenchError):
    """Error during container build, pull, launch, inspection, or cleanup."""


@dataclass(frozen=True)
class BuildResult:
    """Result of building a container image."""

    image: str
    image_size_bytes: int
    build_seconds: float


@dataclass(frozen=True)
class PullResult:
    """Result of pulling a container image."""

    image: str
    image_size_bytes: int
    pull_seconds: float


@dataclass(frozen=True)
class ContainerHandle:
    """Handle to a started detached container."""

    container_id: str
    name: str
    image: str
    pid: int
    cgroup_path: str | None
    ports: dict[int, int]


@dataclass(frozen=True)
class ForegroundResult:
    """Result of running a one-shot foreground container."""

    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class ContainerInspect:
    """Parsed subset of `docker/podman inspect` output."""

    container_id: str
    name: str
    running: bool
    pid: int
    exit_code: int
    oom_killed: bool
    restarts: int
    labels: dict[str, str]
    ports: dict[int, int]


@dataclass(frozen=True)
class ContainerStopResult:
    """Result collected when stopping and removing a container."""

    exit_code: int
    oom_killed: bool
    restarts: int
    log_tail: str


def detect_runtime() -> str:
    """Select the container CLI (`PERFBENCH_CONTAINER_RUNTIME`, else docker, else podman)."""
    override = os.environ.get("PERFBENCH_CONTAINER_RUNTIME", "").strip()
    if override:
        resolved = shutil.which(override)
        if resolved:
            return resolved
        path = Path(override)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        raise ContainerError(
            f"Configured container runtime {override!r} was not found or is not executable.",
            hint="Check PERFBENCH_CONTAINER_RUNTIME.",
        )
    for candidate in ("docker", "podman"):
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise ContainerError(
        "No container runtime found (tried docker and podman).",
        hint="Install docker or podman, or set PERFBENCH_CONTAINER_RUNTIME.",
    )


def context_hash(context_dir: Path) -> str:
    """Return deterministic SHA-256 hex digest of a build context directory."""
    root = Path(context_dir)
    if not root.is_dir():
        raise ContainerError(f"Build context directory does not exist: {root}")

    entries: list[tuple[str, Path, bool]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__"})
        base = Path(dirpath)
        for dname in dirnames:
            dpath = base / dname
            if dpath.is_symlink():
                entries.append((dpath.relative_to(root).as_posix(), dpath, True))
        for fname in sorted(filenames):
            fpath = base / fname
            entries.append((fpath.relative_to(root).as_posix(), fpath, fpath.is_symlink()))

    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for rel, path, is_link in entries:
        rel_bytes = rel.encode("utf-8")
        if is_link:
            target = os.readlink(path).encode("utf-8")
            digest.update(b"L\0" + rel_bytes + b"\0" + target + b"\0")
            continue
        digest.update(b"F\0" + rel_bytes + b"\0")
        with path.open("rb") as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def cgroup_for_pid(pid: int, *, proc_root: Path = Path("/proc")) -> str:
    """Resolve a running container's cgroup path strictly via `/proc/<pid>/cgroup`."""
    if pid <= 0:
        raise ContainerError(f"Cannot resolve cgroup for invalid pid {pid}.")
    cg_file = proc_root / str(pid) / "cgroup"
    try:
        raw = cg_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContainerError(f"Failed to read {cg_file}: {exc}") from exc

    v1_fallback: str | None = None
    any_fallback: str | None = None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, cg_path = parts
        if hierarchy == "0" and controllers == "":
            return cg_path or "/"
        if any_fallback is None:
            any_fallback = cg_path or "/"
        ctrl_set = set(controllers.split(","))
        if v1_fallback is None and ("cpu" in ctrl_set or "memory" in ctrl_set):
            v1_fallback = cg_path or "/"
    chosen = v1_fallback or any_fallback
    if chosen is None:
        raise ContainerError(f"No valid cgroup entries found in {cg_file}.")
    return chosen


def effective_nofile(requested: int, *, log: logging.Logger | None = None) -> int:
    """Cap requested RLIMIT_NOFILE to the unprivileged hard limit when non-root."""
    if requested <= 0:
        raise ValueError(f"nofile limit must be positive, got {requested}")
    if os.geteuid() != 0:
        _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard > 0 and requested > hard:
            if log is not None:
                log.warning("Capping container RLIMIT_NOFILE from %d to hard limit %d", requested, hard)
            return hard
    return requested


def parse_ports(network_settings: dict) -> dict[int, int]:
    """Parse `NetworkSettings.Ports` into `{container_port: host_port}`."""
    raw_ports = network_settings.get("Ports") or {}
    parsed: dict[int, int] = {}
    if not isinstance(raw_ports, dict):
        return parsed
    for key, bindings in raw_ports.items():
        if not bindings or not isinstance(bindings, list):
            continue
        port_str = str(key).split("/", 1)[0]
        if not port_str.isdigit():
            continue
        first = bindings[0]
        if isinstance(first, dict) and str(first.get("HostPort", "")).isdigit():
            parsed[int(port_str)] = int(first["HostPort"])
    return parsed
