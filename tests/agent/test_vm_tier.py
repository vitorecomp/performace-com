"""Tests for `dependency` agent and `vm-tier` 3-host coordination (contract 7.4)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import uuid

import pytest

from helpers.agent.common import AgentServices
from helpers.agent.containers import ContainerHandle, ContainerInspect, ContainerRuntime, ContainerStopResult, ForegroundResult
from helpers.agent.dependency import DependencyConfig, run_dependency
from helpers.agent.loadgen import LoadgenConfig, run_loadgen
from helpers.agent.sut import SutConfig, run_sut
from tests.agent.fakes import FakeRuntime, FileBus, make_fake_services, make_test_job


class FakeDepRuntime(FakeRuntime):
    """FakeRuntime extended with `exec`, `ensure_network`, `remove_own_networks`, and TCP readiness."""

    def __init__(self, run_id: str, *, fail_reset: bool = False) -> None:
        super().__init__(run_id)
        self.fail_reset = fail_reset
        self.exec_calls: list[tuple[str, list[str]]] = []
        self.networks_created: list[str] = []
        self.networks_removed: list[str] = []
        self.dep_envs_seen: list[dict[str, str]] = []
        self._tcp_sockets: list[socket.socket] = []

    def ensure_network(self, name: str = "net") -> str:
        net = f"perfbench-{self.run_id}-{name}"
        if net not in self.networks_created:
            self.networks_created.append(net)
        return net

    def remove_own_networks(self) -> list[str]:
        removed = list(self.networks_created)
        self.networks_removed.extend(removed)
        self.networks_created.clear()
        return removed

    def run_detached(
        self,
        image: str,
        *,
        name: str,
        env: dict[str, str] | None = None,
        publish: dict[int, int] | None = None,
        **kwargs,
    ) -> ContainerHandle:
        if env and any(k.startswith("PERFBENCH_DEP_") for k in env):
            self.dep_envs_seen.append(dict(env))
        if name.startswith("dep-"):
            # Open an ephemeral TCP listener so TCP readiness succeeds without fixed ports.
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            self._tcp_sockets.append(srv)
            bound = int(srv.getsockname()[1])
            cid = f"dep-{len(self._tcp_sockets)}"
            cname = f"perfbench-{self.run_id}-{name}"
            self._containers[cid] = type(
                "_DepFake", (), {"name": cname, "stopped": False, "port": bound, "server": None}
            )()
            return ContainerHandle(
                container_id=cid,
                name=cname,
                image=image,
                pid=20000 + len(self._tcp_sockets),
                cgroup_path=None,
                ports={cport: bound for cport in (publish or {5432: 0})},
            )
        return super().run_detached(image, name=name, env=env, publish=publish, **kwargs)

    def exec(self, container: str, command: list[str], **kwargs) -> ForegroundResult:
        self.exec_calls.append((container, list(command)))
        if self.fail_reset:
            return ForegroundResult(exit_code=1, stdout="", stderr="reset failed boom")
        return ForegroundResult(exit_code=0, stdout="reset ok\n", stderr="")

    def stop_and_remove(self, container: str, *, ignore_missing: bool = False, **kwargs):
        if container.startswith("dep-"):
            entry = self._containers.pop(container, None)
            if entry is not None:
                self.stopped_containers.append(entry.name)
            return ContainerStopResult(exit_code=0, oom_killed=False, restarts=0, log_tail="")
        return super().stop_and_remove(container, ignore_missing=ignore_missing, **kwargs)

    def cleanup_run(self) -> list[str]:
        for sock in self._tcp_sockets:
            try:
                sock.close()
            except OSError:
                pass
        self._tcp_sockets.clear()
        return super().cleanup_run()


def _make_vm_tier_job(ctx: Path) -> dict:
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a", "cand-b"])
    job["topology"] = {
        "kind": "vm-tier",
        "arch": "amd64",
        "hosts": {"sut": {"machine_type": "c4-standard-4"}, "loadgen": {"machine_type": "c4-standard-16"}, "dependency": {"machine_type": "c4-standard-4"}},
    }
    job["dependencies"] = [
        {
            "name": "app-db",
            "image": "docker.io/library/postgres:16-alpine@sha256:" + "0" * 64,
            "port": 5432,
            "env": {"POSTGRES_PASSWORD": "bench"},
            "readiness": {"tcp": 5432},
            "reset": {"command": ["psql", "-c", "TRUNCATE items"]},
        }
    ]
    job["scenarios"][0]["idle_sample_s"] = 0.01
    job["scenarios"][0]["cooldown_s"] = 0.01
    return job


def test_vm_tier_3_agents_reset_before_each_unit_and_dep_env(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = _make_vm_tier_job(ctx)
    bus.put_json("job.json", job)
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T00:00:00Z"})

    dep_rt = FakeDepRuntime(job["run_id"])
    sut_rt = FakeDepRuntime(job["run_id"])
    lg_rt = FakeDepRuntime(job["run_id"])
    svc = make_fake_services(bus)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_dep = pool.submit(
            run_dependency, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "dep_work",
            runtime=dep_rt, services=svc, config=DependencyConfig(idle_poll_s=0.01, readiness_poll_s=0.005),
        )
        f_sut = pool.submit(
            run_sut, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "sut_work",
            bundle_root=tmp_path, runtime=sut_rt, services=svc,
            config=SutConfig(idle_poll_s=0.01, running_poll_s=0.02, readiness_poll_s=0.005),
        )
        f_lg = pool.submit(
            run_loadgen, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "lg_work",
            runtime=lg_rt, services=svc,
            config=LoadgenConfig(poll_s=0.01, scrape_settle_s=0.01, ready_timeout_s=5.0, ack_timeout_s=5.0),
        )
        assert f_dep.result(timeout=15) == 0
        assert f_sut.result(timeout=15) == 0
        assert f_lg.result(timeout=15) == 0

    assert bus.exists("hosts/e1/dependency.json")
    dep_ready = bus.get_json("dependency/ready-e1.json")
    assert "app-db" in dep_ready["services"]
    assert len(dep_rt.exec_calls) == 2
    assert dep_rt.exec_calls[0][1] == ["psql", "-c", "TRUNCATE items"]

    # Reset ack written BEFORE each SUT start command
    idx_dep_ack1 = bus.write_log.index("ack/e1/dep-000001.json")
    idx_sut_start1 = bus.write_log.index("cmd/e1/000001.json")
    idx_dep_ack2 = bus.write_log.index("ack/e1/dep-000002.json")
    idx_sut_start2 = bus.write_log.index("cmd/e1/000003.json")
    assert idx_dep_ack1 < idx_sut_start1
    assert idx_dep_ack2 < idx_sut_start2

    # Dependency shutdown after SUT shutdown; network cleaned up
    assert bus.get_json("cmd/e1/dep-000003.json")["verb"] == "shutdown"
    assert bus.get_json("ack/e1/dep-000003.json")["ok"] is True
    assert dep_rt.networks_removed == [f"perfbench-{job['run_id']}-net"]

    # Candidates received PERFBENCH_DEP_APP_DB_HOST and PORT
    assert len(sut_rt.dep_envs_seen) == 2
    for env in sut_rt.dep_envs_seen:
        assert env["PERFBENCH_DEP_APP_DB_HOST"] == "app-db"
        assert env["PERFBENCH_DEP_APP_DB_PORT"] == "5432"

    assert bus.exists("status/complete.json")
    assert not bus.exists("status/failed.json")


def test_vm_tier_failed_reset_fails_run_cleanly(tmp_path: Path) -> None:
    ctx = tmp_path / "cand_ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = _make_vm_tier_job(ctx)
    bus.put_json("job.json", job)
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T00:00:00Z"})

    dep_rt = FakeDepRuntime(job["run_id"], fail_reset=True)
    sut_rt = FakeDepRuntime(job["run_id"])
    lg_rt = FakeDepRuntime(job["run_id"])
    svc = make_fake_services(bus)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_dep = pool.submit(
            run_dependency, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "dep_work",
            runtime=dep_rt, services=svc, config=DependencyConfig(idle_poll_s=0.01, readiness_poll_s=0.005),
        )
        f_sut = pool.submit(
            run_sut, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "sut_work",
            bundle_root=tmp_path, runtime=sut_rt, services=svc,
            config=SutConfig(idle_poll_s=0.01, running_poll_s=0.02, readiness_poll_s=0.005),
        )
        f_lg = pool.submit(
            run_loadgen, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "lg_work",
            runtime=lg_rt, services=svc,
            config=LoadgenConfig(poll_s=0.01, scrape_settle_s=0.01, ready_timeout_s=5.0, ack_timeout_s=5.0),
        )
        assert f_dep.result(timeout=15) == 1
        assert f_sut.result(timeout=15) == 1
        assert f_lg.result(timeout=15) == 1

    failed = bus.get_json("status/failed.json")
    assert failed is not None
    assert failed["role"] == "dependency"
    assert failed["phase"] == "reset"
    assert not bus.exists("status/complete.json")


@pytest.mark.container
def test_podman_vm_tier_dependency_reset_and_sut_networking(tmp_path: Path) -> None:
    podman = shutil.which("podman")
    if not podman:
        pytest.skip("podman not installed")

    uid = uuid.uuid4().hex[:7]
    run_id = f"20261204-020000-{uid}"
    bus = FileBus(tmp_path / "bus")

    # Dependency fixture: python:3.12-slim HTTP server keeping state in /tmp/dep_count,
    # reset via `podman exec` writing "0" to /tmp/dep_count.
    dep_ctx = tmp_path / "dep_ctx"
    dep_ctx.mkdir()
    (dep_ctx / "Dockerfile").write_text(
        "FROM docker.io/library/python:3.12-slim\n"
        "RUN printf 'from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\\n"
        "import os, signal, threading\\n"
        "STATE = \"/tmp/dep_count\"\\n"
        "open(STATE, \"w\").write(\"0\")\\n"
        "class H(BaseHTTPRequestHandler):\\n"
        "  def do_GET(self):\\n"
        "    if self.path == \"/health\":\\n"
        "      self.send_response(200); self.send_header(\"Content-Length\",\"2\"); self.end_headers(); self.wfile.write(b\"ok\"); return\\n"
        "    c = int(open(STATE).read().strip() or \"0\") + 1\\n"
        "    open(STATE, \"w\").write(str(c))\\n"
        "    b = f\"count={c}\".encode()\\n"
        "    self.send_response(200); self.send_header(\"Content-Length\", str(len(b))); self.end_headers(); self.wfile.write(b)\\n"
        "  def log_message(self, *a): return\\n"
        "s = ThreadingHTTPServer((\"0.0.0.0\", 9000), H)\\n"
        "signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=s.shutdown, daemon=True).start())\\n"
        "s.serve_forever()\\n' > /dep.py\n"
        "EXPOSE 9000\n"
        "CMD [\"python3\", \"/dep.py\"]\n",
        encoding="utf-8",
    )

    # SUT fixture: calls http://$PERFBENCH_DEP_COUNTER_HOST:$PERFBENCH_DEP_COUNTER_PORT/incr on /hello
    sut_ctx = tmp_path / "sut_ctx"
    sut_ctx.mkdir()
    (sut_ctx / "Dockerfile").write_text(
        "FROM docker.io/library/python:3.12-slim\n"
        "RUN printf 'from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\\n"
        "import os, signal, threading, urllib.request\\n"
        "class H(BaseHTTPRequestHandler):\\n"
        "  def do_GET(self):\\n"
        "    if self.path == \"/ready\":\\n"
        "      self.send_response(200); self.send_header(\"Content-Length\",\"2\"); self.end_headers(); self.wfile.write(b\"ok\"); return\\n"
        "    h = os.environ[\"PERFBENCH_DEP_COUNTER_HOST\"]\\n"
        "    p = os.environ[\"PERFBENCH_DEP_COUNTER_PORT\"]\\n"
        "    b = urllib.request.urlopen(f\"http://{h}:{p}/incr\", timeout=3).read()\\n"
        "    self.send_response(200); self.send_header(\"Content-Type\",\"text/plain\"); self.send_header(\"Content-Length\", str(len(b))); self.end_headers(); self.wfile.write(b)\\n"
        "  def log_message(self, *a): return\\n"
        "s = ThreadingHTTPServer((\"0.0.0.0\", 8080), H)\\n"
        "signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=s.shutdown, daemon=True).start())\\n"
        "s.serve_forever()\\n' > /sut.py\n"
        "EXPOSE 8080\n"
        "CMD [\"python3\", \"/sut.py\"]\n",
        encoding="utf-8",
    )

    dep_rt = ContainerRuntime(run_id, binary=podman, role="dependency")
    sut_rt = ContainerRuntime(run_id, binary=podman, role="sut")
    lg_rt = ContainerRuntime(run_id, binary=podman, role="loadgen")
    dep_img = f"perfbench-vmtier-{uid}-dep:local"
    built_sut_img: str | None = None

    try:
        dep_rt.build(dep_ctx, tag=dep_img)
        job = make_test_job(sut_ctx, trials=1, provider="local", candidates=["cand-a", "cand-b"])
        job["run_id"] = run_id
        job["benchmark"]["slug"] = f"vmtier-{uid}"
        job["sut"]["resources"] = {"cpus": 1, "memory_mb": 128}
        job["sut"]["readiness"] = {"path": "/ready", "status": 200, "timeout_s": 15}
        job["conformance"] = [
            {
                "name": "dep-reset-count-1",
                "request": {"method": "GET", "path": "/hello"},
                "expect": {"status": 200, "body": "count=1", "headers": {"content-type": "text/plain"}},
            }
        ]
        job["scenarios"][0]["idle_sample_s"] = 0.05
        job["scenarios"][0]["cooldown_s"] = 0.05
        job["topology"] = {"kind": "vm-tier", "arch": "amd64", "hosts": {"sut": {}, "loadgen": {}, "dependency": {}}}
        job["dependencies"] = [
            {
                "name": "counter",
                "image": dep_img,
                "port": 9000,
                "env": {},
                "readiness": {"http": {"port": 9000, "path": "/health"}},
                "reset": {"command": ["sh", "-c", "printf '0' > /tmp/dep_count"]},
            }
        ]
        bus.put_json("job.json", job)
        bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T02:00:00Z"})

        svc = make_fake_services(bus)
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_dep = pool.submit(
                run_dependency, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "dep_work",
                runtime=dep_rt, services=svc, config=DependencyConfig(idle_poll_s=0.05, readiness_poll_s=0.05),
            )
            f_sut = pool.submit(
                run_sut, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "sut_work",
                bundle_root=tmp_path, runtime=sut_rt, services=svc,
                config=SutConfig(idle_poll_s=0.05, running_poll_s=0.1, readiness_poll_s=0.05),
            )
            f_lg = pool.submit(
                run_loadgen, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "lg_work",
                runtime=lg_rt, services=svc,
                config=LoadgenConfig(poll_s=0.05, scrape_settle_s=0.05, ready_timeout_s=60.0, ack_timeout_s=30.0),
            )
            assert f_dep.result(timeout=120) == 0
            assert f_sut.result(timeout=120) == 0
            assert f_lg.result(timeout=120) == 0

        ready = bus.get_json("sut/ready-e1.json")
        built_sut_img = ready["candidates"]["cand-a"]["image"]
        # Both candidates saw "count=1" because dependency reset ran before each unit!
        assert bus.get_json("units/e1/t1-plaintext-cand-a/unit.json")["conformance"]["ok"] is True
        assert bus.get_json("units/e1/t1-plaintext-cand-b/unit.json")["conformance"]["ok"] is True
        assert bus.exists("status/complete.json")

        # Zero containers and zero networks left behind for this run_id
        ps = subprocess.run(
            [podman, "ps", "-a", "-q", "--filter", f"label=perfbench.run={run_id}"],
            capture_output=True, text=True, check=True,
        )
        assert ps.stdout.strip() == ""
        nets = subprocess.run(
            [podman, "network", "ls", "-q", "--filter", f"label=perfbench.run={run_id}"],
            capture_output=True, text=True, check=True,
        )
        assert nets.stdout.strip() == ""
    finally:
        ContainerRuntime(run_id, binary=podman).cleanup_run()
        for img in (dep_img, built_sut_img):
            if img:
                subprocess.run([podman, "rmi", "-f", img], check=False, capture_output=True)
