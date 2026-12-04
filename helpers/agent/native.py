"""Native SUT execution under `systemd-run` transient units (contract 7.5)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import socket
import time
from typing import Any

from helpers.agent._container_meta import cgroup_for_pid, context_hash, effective_nofile
from helpers.common.errors import BenchError, SubprocessError
from helpers.common.proc import run as proc_run

_UNIT_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9:_.@-]+")


class NativeError(BenchError):
    """Error during native build, systemd-run launch, inspection, or teardown."""


@dataclass(frozen=True)
class NativeBuildResult:
    """Result of running a candidate's `build.sh`."""

    image: str
    image_size_bytes: int
    build_seconds: float


@dataclass(frozen=True)
class NativeHandle:
    """Handle to a running `systemd-run` transient unit."""

    unit_name: str
    pid: int
    cgroup_path: str | None
    port: int
    log_path: Path


@dataclass(frozen=True)
class NativeInspect:
    """Parsed `systemctl show` properties for a transient unit."""

    running: bool
    pid: int
    exit_code: int
    oom_killed: bool
    restarts: int
    result: str


@dataclass(frozen=True)
class NativeStopResult:
    """Result collected when stopping a native transient unit."""

    exit_code: int
    oom_killed: bool
    restarts: int
    log_tail: str


def alloc_free_port() -> int:
    """Allocate a free ephemeral TCP port on `127.0.0.1`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _dir_size_bytes(root: Path) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__"}]
        base = Path(dirpath)
        for fname in filenames:
            fpath = base / fname
            if not fpath.is_symlink():
                try:
                    total += fpath.stat().st_size
                except OSError:
                    pass
    return total


def _systemd_manager_args() -> list[str]:
    return ["--user"] if os.geteuid() != 0 else []


def native_unit_name(run_id: str, suffix: str) -> str:
    """Build a valid systemd transient service unit name scoped to `run_id`."""
    cleaned = _UNIT_SANITIZE_RE.sub("-", suffix).strip("-.")
    return f"perfbench-{run_id}-{cleaned or 'sut'}.service"


def build_native(
    context_dir: Path,
    *,
    candidate: str,
    build_script: str = "build.sh",
    env: dict[str, str] | None = None,
    timeout_s: float = 1800.0,
    log: logging.Logger | None = None,
) -> NativeBuildResult:
    """Execute `build.sh` once inside `context_dir` and return artifact metadata."""
    ctx = Path(context_dir)
    if not ctx.is_dir():
        raise NativeError(f"Native candidate context directory not found: {ctx}")
    script = ctx / build_script
    if not script.is_file():
        raise NativeError(f"Native build script not found: {script}")

    merged_env = dict(os.environ)
    if env:
        merged_env.update({str(k): str(v) for k, v in env.items()})

    t0 = time.monotonic()
    try:
        proc_run(["bash", str(script)], cwd=ctx, env=merged_env, timeout_s=timeout_s, check=True, log=log)
    except SubprocessError as exc:
        raise NativeError(f"Native build failed for {candidate}: {exc}", hint=exc.hint) from exc
    elapsed = time.monotonic() - t0
    tag = f"native:{candidate}:{context_hash(ctx)[:12]}"
    return NativeBuildResult(image=tag, image_size_bytes=_dir_size_bytes(ctx), build_seconds=elapsed)


def _parse_systemctl_show(stdout: str) -> NativeInspect:
    props: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    active_state = props.get("ActiveState", "")
    sub_state = props.get("SubState", "")
    result = props.get("Result", "")
    pid = int(props["MainPID"]) if props.get("MainPID", "").isdigit() else 0
    exit_code = int(props["ExecMainStatus"]) if props.get("ExecMainStatus", "").lstrip("-").isdigit() else 0
    restarts = int(props["NRestarts"]) if props.get("NRestarts", "").isdigit() else 0
    running = active_state == "active" and sub_state not in ("exited", "dead", "failed")
    return NativeInspect(
        running=running,
        pid=pid,
        exit_code=exit_code,
        oom_killed=(result == "oom-kill"),
        restarts=restarts,
        result=result,
    )


def inspect_native(unit_name: str, *, log: logging.Logger | None = None) -> NativeInspect:
    """Query systemd for `MainPID`, state, exit code, OOM status, and restarts."""
    cmd = [
        "systemctl",
        *_systemd_manager_args(),
        "show",
        unit_name,
        "--property=MainPID,ActiveState,SubState,Result,ExecMainStatus,NRestarts",
    ]
    res = proc_run(cmd, timeout_s=15.0, check=False, log=log)
    if res.returncode != 0:
        raise NativeError(f"Failed inspecting systemd unit {unit_name!r}: {res.stderr.strip()}")
    return _parse_systemctl_show(res.stdout)


def _read_log_tail(log_path: Path, lines: int = 100) -> str:
    try:
        rows = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(rows[-lines:])
    except OSError:
        return ""


def start_native_unit(
    context_dir: Path,
    *,
    run_id: str,
    name: str,
    port: int,
    work_dir: Path,
    run_script: str = "run.sh",
    env: dict[str, str] | None = None,
    cpus: float | None = None,
    memory_mb: int | None = None,
    nofile: int = 1048576,
    log: logging.Logger | None = None,
) -> NativeHandle:
    """Launch `run.sh` under a transient `systemd-run` unit with cgroup limits."""
    ctx = Path(context_dir).resolve()
    script = ctx / run_script
    if not script.is_file():
        raise NativeError(f"Native run script not found: {script}")

    unit_name = native_unit_name(run_id, name)
    log_path = (work_dir / f"{unit_name}.log").resolve()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.unlink(missing_ok=True)

    mgr = _systemd_manager_args()
    proc_run(["systemctl", *mgr, "reset-failed", unit_name], timeout_s=10.0, check=False, log=log)

    cmd: list[str] = [
        "systemd-run",
        *mgr,
        f"--unit={unit_name}",
        f"--working-directory={ctx}",
        "-p",
        "RemainAfterExit=yes",
        "-p",
        f"StandardOutput=append:{log_path}",
        "-p",
        f"StandardError=append:{log_path}",
    ]
    if cpus is not None:
        cmd.extend(["-p", f"CPUQuota={max(1, round(float(cpus) * 100))}%"])
    if memory_mb is not None:
        cmd.extend(["-p", f"MemoryMax={int(memory_mb)}M", "-p", "MemorySwapMax=0"])
    eff_nofile = effective_nofile(nofile, log=log)
    cmd.extend(["-p", f"LimitNOFILE={eff_nofile}"])

    merged_env: dict[str, str] = {"PORT": str(port), "PERFBENCH_PORT": str(port)}
    if env:
        merged_env.update({str(k): str(v) for k, v in env.items()})
    for k, v in sorted(merged_env.items()):
        cmd.extend(["-E", f"{k}={v}"])

    cmd.extend(["--", "bash", str(script)])
    try:
        proc_run(cmd, timeout_s=30.0, check=True, log=log)
    except SubprocessError as exc:
        raise NativeError(
            f"systemd-run failed starting {unit_name}: {exc}",
            hint="Ensure systemd (or systemd --user when non-root) is running on the host.",
        ) from exc

    info = inspect_native(unit_name, log=log)
    for _ in range(25):
        if info.pid > 0 or not info.running:
            break
        time.sleep(0.02)
        info = inspect_native(unit_name, log=log)

    cg_path: str | None = None
    if info.pid > 0:
        try:
            cg_path = cgroup_for_pid(info.pid)
        except BenchError:
            cg_path = None
    return NativeHandle(unit_name=unit_name, pid=info.pid, cgroup_path=cg_path, port=port, log_path=log_path)


def stop_native_unit(
    handle: NativeHandle,
    *,
    log_lines: int = 100,
    log: logging.Logger | None = None,
) -> NativeStopResult:
    """Stop a transient `systemd-run` unit, collect exit/OOM/restart/log_tail, and clean up."""
    mgr = _systemd_manager_args()
    proc_run(["systemctl", *mgr, "stop", handle.unit_name], timeout_s=30.0, check=False, log=log)
    try:
        info = inspect_native(handle.unit_name, log=log)
    except NativeError:
        info = NativeInspect(running=False, pid=0, exit_code=0, oom_killed=False, restarts=0, result="")
    tail = _read_log_tail(handle.log_path, lines=log_lines)
    proc_run(["systemctl", *mgr, "reset-failed", handle.unit_name], timeout_s=10.0, check=False, log=log)
    handle.log_path.unlink(missing_ok=True)
    return NativeStopResult(
        exit_code=info.exit_code,
        oom_killed=info.oom_killed,
        restarts=info.restarts,
        log_tail=tail,
    )
