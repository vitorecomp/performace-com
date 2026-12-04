"""Test fakes (FileBus, virtual clock, in-process HTTP FakeRuntime, fake telemetry/load)."""

from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from helpers.common.bus import FileBus as CommonFileBus
from helpers.agent.common import AgentServices
from helpers.agent.containers import (
    BuildResult,
    ContainerHandle,
    ContainerInspect,
    ContainerStopResult,
    PullResult,
)


class FileBus(CommonFileBus):
    """Real `helpers.common.bus.FileBus` wrapped to trace read/write keys in tests."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.read_log: list[str] = []
        self.write_log: list[str] = []

    def put_bytes(self, key: str, data: bytes, *, if_absent: bool = False) -> bool:
        wrote = super().put_bytes(key, data, if_absent=if_absent)
        if wrote:
            self.write_log.append(key)
        return wrote

    def put_file(self, key: str, path: Path) -> None:
        super().put_file(key, path)
        self.write_log.append(key)

    def get_bytes(self, key: str) -> bytes | None:
        self.read_log.append(key)
        return super().get_bytes(key)


class FakeClock:
    """Thread-safe virtual monotonic clock that records sleep durations."""

    def __init__(self, real_sleep_s: float = 0.002) -> None:
        self._lock = threading.Lock()
        self._now = 1000.0
        self.sleeps: list[float] = []
        self._real_sleep_s = real_sleep_s

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self._now += seconds
        if self._real_sleep_s > 0:
            time.sleep(self._real_sleep_s)


@dataclass
class _StartedHttpServer:
    server: ThreadingHTTPServer
    thread: threading.Thread
    port: int
    name: str
    image: str
    stopped: bool = False


class FakeRuntime:
    """Fake ContainerRuntime backed by ephemeral loopback HTTP servers (never binds fixed ports)."""

    def __init__(
        self,
        run_id: str,
        *,
        responses: dict[str, tuple[int, str, bytes]] | None = None,
        crash_candidates: set[str] | None = None,
        never_ready_candidates: set[str] | None = None,
    ) -> None:
        self.run_id = run_id
        self.binary = "fake-podman"
        self.responses = responses or {
            "/hello": (200, "text/plain", b"Hello, world!"),
            "/json": (200, "application/json", b'{"message":"Hello, world!"}'),
        }
        self.crash_candidates = crash_candidates or set()
        self.never_ready_candidates = never_ready_candidates or set()
        self.built: list[str] = []
        self.pulled: list[str] = []
        self.started_containers: list[str] = []
        self.stopped_containers: list[str] = []
        self.cleanup_calls: int = 0
        self._containers: dict[str, _StartedHttpServer] = {}
        self._seq = 0

    def version(self) -> str:
        return "podman 5.8.6-fake"

    def default_labels(self) -> dict[str, str]:
        return {"perfbench": "true", "perfbench.run": self.run_id}

    def build(self, context_dir: Path, *, slug: str | None = None, name: str | None = None, **_: Any) -> BuildResult:
        tag = f"perfbench-{slug}-{name}:0123456789ab"
        self.built.append(tag)
        return BuildResult(image=tag, image_size_bytes=123456, build_seconds=0.05)

    def pull(self, image: str, **_: Any) -> PullResult:
        self.pulled.append(image)
        return PullResult(image=image, image_size_bytes=234567, pull_seconds=0.02)

    def run_detached(
        self,
        image: str,
        *,
        name: str,
        publish: dict[int, int] | None = None,
        **_: Any,
    ) -> ContainerHandle:
        self._seq += 1
        cid = f"cid-{self._seq}"
        cname = f"perfbench-{self.run_id}-{name}"
        self.started_containers.append(cname)

        if any(c in image or c in name for c in self.crash_candidates):
            return ContainerHandle(container_id=cid, name=cname, image=image, pid=0, cgroup_path=None, ports={})

        never_ready = any(c in image or c in name for c in self.never_ready_candidates)
        responses = self.responses

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self_h) -> None:
                if never_ready:
                    self_h.send_response(503)
                    self_h.send_header("Content-Length", "0")
                    self_h.end_headers()
                    return
                if self_h.path in responses:
                    status, ctype, body = responses[self_h.path]
                    self_h.send_response(status)
                    self_h.send_header("Content-Type", ctype)
                    self_h.send_header("Content-Length", str(len(body)))
                    self_h.end_headers()
                    self_h.wfile.write(body)
                else:
                    self_h.send_response(404)
                    self_h.send_header("Content-Length", "0")
                    self_h.end_headers()

            def log_message(self_h, format: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        bound_port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self._containers[cid] = _StartedHttpServer(server=srv, thread=t, port=bound_port, name=cname, image=image)
        ports = {cport: bound_port for cport in (publish or {8080: 0})}
        return ContainerHandle(
            container_id=cid,
            name=cname,
            image=image,
            pid=10000 + self._seq,
            cgroup_path=f"/perfbench.slice/{cname}.scope/container",
            ports=ports,
        )

    def inspect(self, container: str) -> ContainerInspect:
        entry = self._containers.get(container)
        if entry is None:
            return ContainerInspect(
                container_id=container,
                name=container,
                running=False,
                pid=0,
                exit_code=1,
                oom_killed=False,
                restarts=0,
                labels=self.default_labels(),
                ports={},
            )
        return ContainerInspect(
            container_id=container,
            name=entry.name,
            running=not entry.stopped,
            pid=10001,
            exit_code=0,
            oom_killed=False,
            restarts=0,
            labels=self.default_labels(),
            ports={8080: entry.port},
        )

    def stop_and_remove(self, container: str, *, ignore_missing: bool = False, **_: Any) -> ContainerStopResult | None:
        entry = self._containers.pop(container, None)
        if entry is None:
            if ignore_missing:
                return ContainerStopResult(exit_code=1, oom_killed=False, restarts=0, log_tail="crashed early\n")
            return ContainerStopResult(exit_code=0, oom_killed=False, restarts=0, log_tail="")
        entry.stopped = True
        entry.server.shutdown()
        entry.server.server_close()
        self.stopped_containers.append(entry.name)
        return ContainerStopResult(exit_code=0, oom_killed=False, restarts=0, log_tail="ok\n")

    def cleanup_run(self) -> list[str]:
        self.cleanup_calls += 1
        names: list[str] = []
        for cid in list(self._containers):
            entry = self._containers[cid]
            names.append(entry.name)
            self.stop_and_remove(cid, ignore_missing=True)
        return names


@dataclass
class FakeHandle:
    host: str
    port: int
    url: str
    stopped: bool = False


def make_fake_services(bus: FileBus, *, trace: list[str] | None = None) -> AgentServices:
    """Build deterministic fake telemetry/load services that record write order onto `bus`."""
    events = trace if trace is not None else []
    fake_port = 40000

    def next_port() -> int:
        nonlocal fake_port
        fake_port += 1
        return fake_port

    def start_node_exporter(*, run_id: str, role: str = "sut", port: int = 0, **_: Any) -> FakeHandle:
        p = port or next_port()
        events.append(f"start_node_exporter:{role}")
        return FakeHandle(host="127.0.0.1", port=p, url=f"http://127.0.0.1:{p}/metrics")

    def stop_node_exporter(handle: FakeHandle) -> None:
        handle.stopped = True
        events.append("stop_node_exporter")

    def start_cgroup_exporter(*, pointer_path: Path, port: int = 0, **_: Any) -> FakeHandle:
        p = port or next_port()
        events.append(f"start_cgroup_exporter:{pointer_path.name}")
        return FakeHandle(host="127.0.0.1", port=p, url=f"http://127.0.0.1:{p}/metrics")

    def stop_cgroup_exporter(handle: FakeHandle) -> None:
        handle.stopped = True
        events.append("stop_cgroup_exporter")

    def start_prometheus(*, targets: dict[str, str], port: int = 0, **_: Any) -> FakeHandle:
        p = port or next_port()
        events.append(f"start_prometheus:{sorted(targets.keys())}")
        return FakeHandle(host="127.0.0.1", port=p, url=f"http://127.0.0.1:{p}")

    def stop_prometheus(handle: FakeHandle) -> None:
        handle.stopped = True
        events.append("stop_prometheus")

    def collect_host_samples(prom_url: str, start_ts: float, end_ts: float) -> dict[str, Any]:
        events.append("collect_host_samples")
        return {
            "schema_version": 1,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "scrape_interval_s": 2,
            "sut": {"vcpus": 4},
            "loadgen": {"vcpus": 16},
        }

    def ensure_driver_images(job: dict[str, Any], runtime: Any) -> dict[str, str]:
        events.append("ensure_driver_images")
        return {"ramp-http": "perfbench-driver-ramp-http:0123456789ab"}

    def run_driver(scenario: dict[str, Any], target: dict[str, Any], out_dir: Path, **_: Any) -> None:
        events.append(f"run_driver:{scenario['name']}:{target['host']}:{target['port']}")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(
            json.dumps(
                {
                    "driver": "ramp-http",
                    "driver_version": "0.1.0",
                    "load_model": "closed-loop",
                    "response_sample": {"status": 200, "headers_bytes": 80, "body_bytes": 13},
                }
            ),
            encoding="utf-8",
        )
        (out_dir / "intervals.jsonl").write_text(
            json.dumps({"t_s": 0.0, "t_end_s": 1.0, "stage": 1, "phase": "hold", "clients": 8, "requests": 100, "ok": 100}) + "\n",
            encoding="utf-8",
        )

    def validate_driver_output(out_dir: Path) -> None:
        assert (out_dir / "summary.json").is_file()
        assert (out_dir / "intervals.jsonl").is_file()

    def prepare_host(provider: str, **_: Any) -> dict[str, Any]:
        events.append(f"prepare_host:{provider}")
        return {"applied": provider == "gcp", "sysctl": {}, "limits": {}}

    def drop_page_cache(provider: str, **_: Any) -> bool:
        events.append(f"drop_page_cache:{provider}")
        return provider == "gcp"

    def collect_host_facts(provider: str, container_runtime: str, host_tuning: dict[str, Any], **_: Any) -> dict[str, Any]:
        return {
            "instance_id": f"{provider}-inst",
            "machine_type": "local",
            "zone": "local",
            "internal_ip": "127.0.0.1",
            "vcpus": 4,
            "memory_mb": 8192,
            "arch": "amd64",
            "cpu_model": "FakeCPU",
            "kernel": "6.8.0",
            "os": "Ubuntu 24.04",
            "image": "local",
            "container_runtime": container_runtime,
            "host_tuning": host_tuning,
        }

    return AgentServices(
        start_node_exporter=start_node_exporter,
        stop_node_exporter=stop_node_exporter,
        start_cgroup_exporter=start_cgroup_exporter,
        stop_cgroup_exporter=stop_cgroup_exporter,
        start_prometheus=start_prometheus,
        stop_prometheus=stop_prometheus,
        collect_host_samples=collect_host_samples,
        ensure_driver_images=ensure_driver_images,
        run_driver=run_driver,
        validate_driver_output=validate_driver_output,
        prepare_host=prepare_host,
        drop_page_cache=drop_page_cache,
        collect_host_facts=collect_host_facts,
    )


def make_test_job(
    ctx_dir: Path,
    *,
    trials: int = 1,
    provider: str = "local",
    candidates: list[str] | None = None,
    scenarios: list[str] | None = None,
) -> dict[str, Any]:
    """Create a resolved job dictionary matching contract section 4."""
    cands = candidates or ["cand-a", "cand-b"]
    scens = scenarios or ["plaintext"]
    units = []
    for t in range(1, trials + 1):
        shift = (t - 1) % len(cands)
        ordered = cands[shift:] + cands[:shift]
        for sname in scens:
            for cname in ordered:
                units.append({"unit_id": f"t{t}-{sname}-{cname}", "trial": t, "scenario": sname, "candidate": cname})

    return {
        "schema_version": 1,
        "run_id": "20261204-010000-abc1234",
        "provider": provider,
        "profile": "smoke",
        "trials": trials,
        "benchmark": {"slug": "test-bench", "title": "Test", "summary": "Test", "question": "Test?", "tags": []},
        "sut": {
            "execution": "container",
            "port": 8080,
            "resources": {"cpus": 2, "memory_mb": 512},
            "readiness": {"path": "/hello", "status": 200, "timeout_s": 10},
            "env": {"GLOBAL": "1"},
        },
        "candidates": [
            {
                "name": cname,
                "display_name": cname,
                "env": {"CAND": cname},
                "build": {"context": str(ctx_dir), "dockerfile": "Dockerfile"},
                "image": None,
            }
            for cname in cands
        ],
        "conformance": [
            {
                "name": "hello",
                "request": {"method": "GET", "path": "/hello"},
                "expect": {
                    "status": 200,
                    "body": "Hello, world!",
                    "headers": {"content-type": "text/plain"},
                },
            }
        ],
        "scenarios": [
            {
                "name": sname,
                "title": sname,
                "driver": "ramp-http",
                "request": {"method": "GET", "path": "/hello", "headers": {}, "body_b64": None},
                "warmup": {"clients": 4, "duration_s": 1},
                "stages": [{"clients": 8, "duration_s": 2}],
                "idle_sample_s": 1,
                "cooldown_s": 1,
            }
            for sname in scens
        ],
        "units": units,
        "network": {
            "mode": "host" if provider == "gcp" else "published",
            "ports": {"sut": 8080, "node_exporter": 9100, "cgroup_exporter": 9101, "prometheus": 9090},
        },
        "images": {
            "node_exporter": "quay.io/prometheus/node-exporter:v1.8.2",
            "prometheus": "prom/prometheus:v2.55.1",
        },
        "limits": {"unit_timeout_s": 60, "run_timeout_s": 300},
    }
