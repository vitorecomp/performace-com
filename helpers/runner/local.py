"""LocalProvider: run benchmarks in local containers via FileBus and unpacked bundle."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from helpers.common import proc
from helpers.common.errors import BenchError
from helpers.runner.bundle import unpack_bundle
from helpers.runner.provider import (
    DestroyRequest,
    DestroyResult,
    HostInstance,
    LeftoverResource,
    PreflightRequest,
    PreflightResult,
    ProvisionRequest,
    ProvisionResult,
    SuperviseRequest,
    SuperviseResult,
)


def detect_container_runtime() -> str:
    """Resolve container runtime binary: PERFBENCH_CONTAINER_RUNTIME, docker, or podman."""
    override = os.environ.get("PERFBENCH_CONTAINER_RUNTIME", "").strip()
    if override:
        found = shutil.which(override)
        if not found:
            raise BenchError(
                f"Configured PERFBENCH_CONTAINER_RUNTIME={override!r} was not found on PATH.",
                hint="Install docker/podman or fix PERFBENCH_CONTAINER_RUNTIME.",
            )
        return found
    for candidate in ("docker", "podman"):
        found = shutil.which(candidate)
        if found:
            return found
    raise BenchError(
        "No container runtime found (tried docker, podman).",
        hint="Install docker or podman, or set PERFBENCH_CONTAINER_RUNTIME.",
    )


def alloc_free_ports(count: int) -> list[int]:
    """Allocate `count` distinct ephemeral TCP ports bound on 127.0.0.1."""
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
        return ports
    finally:
        for sock in sockets:
            sock.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail_file(path: Path, max_lines: int = 25) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _list_own_run_containers(runtime: str, run_id: str) -> list[tuple[str, str]]:
    """Return [(container_id, name)] belonging strictly to this run_id."""
    res = proc.run(
        [
            runtime,
            "ps",
            "-a",
            "--filter",
            "label=perfbench=true",
            "--filter",
            f"label=perfbench.run={run_id}",
            "--format",
            "{{.ID}}\t{{.Names}}",
        ],
        timeout_s=20.0,
        check=False,
    )
    if res.returncode != 0:
        return []

    expected_prefix = f"perfbench-{run_id}-"
    candidate_ids: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        cid, name = parts[0].strip(), parts[1].strip()
        if cid and name.startswith(expected_prefix):
            candidate_ids.append(cid)
    if not candidate_ids:
        return []

    inspect_res = proc.run(
        [runtime, "inspect", *candidate_ids],
        timeout_s=20.0,
        check=False,
    )
    if inspect_res.returncode != 0:
        return []
    try:
        items = json.loads(inspect_res.stdout)
    except json.JSONDecodeError:
        return []

    verified: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("Id", ""))
        raw_name = str(item.get("Name", "")).lstrip("/")
        cfg = item.get("Config") if isinstance(item.get("Config"), dict) else {}
        labels = cfg.get("Labels") if isinstance(cfg.get("Labels"), dict) else {}
        if (
            raw_name.startswith(expected_prefix)
            and labels.get("perfbench") == "true"
            and labels.get("perfbench.run") == run_id
        ):
            verified.append((cid, raw_name))
    return verified


class LocalProvider:
    """Runs benchmark agents locally on a FileBus from an unpacked bundle."""

    name = "local"

    def preflight(self, req: PreflightRequest) -> PreflightResult:
        runtime = detect_container_runtime()
        req.work_dir.mkdir(parents=True, exist_ok=True)
        hosts = req.job.get("topology", {}).get("hosts", {})
        machine_types = {role: "local" for role in hosts} if hosts else {"sut": "local", "loadgen": "local"}
        return PreflightResult(
            ok=True,
            provider=self.name,
            region="local",
            provisioning="local",
            machine_types=machine_types,
            notes={"container_runtime": runtime},
        )

    def provision(self, req: ProvisionRequest) -> ProvisionResult:
        bus_dir = req.work_dir / "bus"
        bus_dir.mkdir(parents=True, exist_ok=True)
        ports_list = alloc_free_ports(5)
        ports = {
            "sut": ports_list[0],
            "node_exporter": ports_list[1],
            "cgroup_exporter": ports_list[2],
            "prometheus": ports_list[3],
            "driver_metrics": ports_list[4],
        }
        hosts = {
            role: HostInstance(
                role=role,
                name=f"perfbench-{req.run_id}-{role}",
                instance_id=f"local-{role}",
                zone="local",
                machine_type="local",
                provisioning="local",
                internal_ip="127.0.0.1",
            )
            for role in req.preflight.machine_types
        }
        return ProvisionResult(
            run_id=req.run_id,
            provider=self.name,
            bus_url=bus_dir.resolve().as_uri(),
            zone="local",
            region="local",
            provisioning="local",
            epoch=1,
            hosts=hosts,
            network_override={"mode": "published", "ports": ports},
            started_at=_utc_now(),
        )

    def supervise(self, req: SuperviseRequest) -> SuperviseResult:
        logs_dir = req.work_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        bundle_archive = req.work_dir / "bundle.tar.gz"
        if not req.bus.get_file("bundle.tar.gz", bundle_archive):
            raise BenchError("bundle.tar.gz was not found on the bus")

        bundle_tmp = Path(tempfile.mkdtemp(prefix=f"perfbench-bundle-{req.run_id}-"))
        procs: dict[str, subprocess.Popen[str]] = {}
        log_handles: list[Any] = []
        started_at = req.provision.started_at or _utc_now()
        t_start = time.monotonic()

        try:
            unpack_bundle(bundle_archive, bundle_tmp)
            roles = ["sut", "loadgen"]
            topo_kind = req.job.get("topology", {}).get("kind")
            if topo_kind == "vm-tier" and req.job.get("dependencies"):
                roles = ["dependency", "sut", "loadgen"]

            base_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            base_env["PYTHONPATH"] = str(bundle_tmp)
            base_env["PYTHONUNBUFFERED"] = "1"

            for role in roles:
                agent_work = req.work_dir / "agents" / role
                agent_work.mkdir(parents=True, exist_ok=True)
                log_path = logs_dir / f"agent-{role}.log"
                fh = log_path.open("w", encoding="utf-8")
                log_handles.append(fh)
                cmd = [
                    sys.executable,
                    "-m",
                    "helpers.agent",
                    role,
                    "--bus",
                    req.provision.bus_url,
                    "--work-dir",
                    str(agent_work),
                ]
                if req.log is not None:
                    req.log.debug("starting local %s agent from unpacked bundle %s", role, bundle_tmp)
                procs[role] = subprocess.Popen(
                    cmd,
                    cwd=str(bundle_tmp),
                    env=base_env,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                )

            while True:
                failed = req.bus.get_json("status/failed.json")
                if isinstance(failed, dict):
                    err = str(failed.get("error") or "agent reported permanent failure")
                    phase = str(failed.get("phase") or "unknown")
                    role_f = str(failed.get("role") or "agent")
                    return SuperviseResult(
                        ok=False,
                        status="failed",
                        error=f"{role_f} agent failed during {phase}: {err}",
                        hint=str(failed.get("log_tail") or "") or None,
                        failed_payload=failed,
                        started_at=started_at,
                        finished_at=_utc_now(),
                    )

                complete = req.bus.get_json("status/complete.json")
                if complete is not None:
                    for p in procs.values():
                        try:
                            p.wait(timeout=15.0)
                        except subprocess.TimeoutExpired:
                            p.terminate()
                    return SuperviseResult(
                        ok=True,
                        status="complete",
                        epochs=1,
                        preemptions=0,
                        zone="local",
                        hosts=req.provision.hosts,
                        started_at=started_at,
                        finished_at=_utc_now(),
                    )

                for role, p in procs.items():
                    rc = p.poll()
                    if rc is not None:
                        if rc != 0:
                            tail = _tail_file(logs_dir / f"agent-{role}.log")
                            return SuperviseResult(
                                ok=False,
                                status="failed",
                                error=f"Local {role} agent exited with code {rc}",
                                hint=tail or f"Inspect {logs_dir / f'agent-{role}.log'}.",
                                started_at=started_at,
                                finished_at=_utc_now(),
                            )
                        if role == "loadgen" and req.bus.get_json("status/complete.json") is None:
                            tail = _tail_file(logs_dir / "agent-loadgen.log")
                            return SuperviseResult(
                                ok=False,
                                status="failed",
                                error="Local loadgen agent exited 0 without writing status/complete.json",
                                hint=tail or None,
                                started_at=started_at,
                                finished_at=_utc_now(),
                            )

                if time.monotonic() - t_start > req.run_timeout_s:
                    return SuperviseResult(
                        ok=False,
                        status="timeout",
                        error=f"Local run exceeded timeout of {req.run_timeout_s:g}s",
                        started_at=started_at,
                        finished_at=_utc_now(),
                    )
                time.sleep(0.5)
        finally:
            for p in procs.values():
                if p.poll() is None:
                    p.terminate()
            for p in procs.values():
                if p.poll() is None:
                    try:
                        p.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(timeout=2.0)
            for fh in log_handles:
                try:
                    fh.close()
                except OSError:
                    pass
            shutil.rmtree(bundle_tmp, ignore_errors=True)

    def destroy(self, req: DestroyRequest) -> DestroyResult:
        try:
            runtime = detect_container_runtime()
        except BenchError as exc:
            return DestroyResult(ok=False, error=exc.message, hint=exc.hint)

        destroyed: list[str] = []
        errors: list[str] = []
        owned = _list_own_run_containers(runtime, req.run_id)
        for cid, cname in owned:
            stop_res = proc.run([runtime, "stop", "-t", "5", cid], timeout_s=20.0, check=False)
            rm_res = proc.run([runtime, "rm", "-f", cid], timeout_s=20.0, check=False)
            if rm_res.returncode == 0:
                destroyed.append(cname)
            else:
                errors.append(
                    f"{cname}: stop={stop_res.returncode}, rm={rm_res.returncode} ({rm_res.stderr.strip()})"
                )

        remaining = _list_own_run_containers(runtime, req.run_id)
        leftovers = tuple(
            LeftoverResource(kind="container", name=cname, location="local", detail=cid)
            for cid, cname in remaining
        )
        ok = (not errors) and (not leftovers)
        return DestroyResult(
            ok=ok,
            destroyed=tuple(destroyed),
            leftovers=leftovers,
            error="; ".join(errors) if errors else None,
        )
