"""Unit and container integration tests for the custom load driver (contract 8.4)."""

from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import socketserver
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from helpers.agent.containers import ContainerRuntime
from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, read_jsonl, write_json, write_jsonl
from helpers.load.custom.runner import build_custom_env
from helpers.load.drivers import (
    DriverValidationError,
    ensure_driver_images,
    run_driver,
    validate_driver_output,
)

# Pinned multi-arch Debian slim digest (also used by ramp-http Dockerfile).
_DEBIAN_SLIM_IMAGE = (
    "docker.io/library/debian:trixie-20261123-slim"
    "@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0"
)


def _container_binary() -> str | None:
    override = os.environ.get("PERFBENCH_CONTAINER_RUNTIME")
    if override:
        return shutil.which(override)
    return shutil.which("docker") or shutil.which("podman")


def _sample_custom_scenario() -> dict[str, Any]:
    return {
        "name": "custom-proto",
        "driver": "custom",
        "image": _DEBIAN_SLIM_IMAGE,
        "command": ["bash", "-ec", "echo ok"],
        "stages": [{"clients": 2, "duration_s": 2}],
        "interval_s": 1,
        "settle_s": 0,
        "request_timeout_ms": 1000,
    }


def test_build_custom_env_has_all_contract_8_4_vars() -> None:
    sc = _sample_custom_scenario()
    env = build_custom_env(sc, {"scheme": "http", "host": "10.0.0.5", "port": 9099})
    assert env["PERFBENCH_TARGET_SCHEME"] == "http"
    assert env["PERFBENCH_TARGET_HOST"] == "10.0.0.5"
    assert env["PERFBENCH_TARGET_PORT"] == "9099"
    assert env["PERFBENCH_OUT_DIR"] == "/out"
    decoded = json.loads(env["PERFBENCH_SCENARIO_JSON"])
    assert decoded["name"] == "custom-proto"
    assert decoded["stages"] == [{"clients": 2, "duration_s": 2}]


@dataclass
class _FakeRes:
    image: str = ""
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _FakeCustomRuntime:
    def __init__(self, *, exit_code: int = 0, write_mode: str = "valid", stderr: str = "") -> None:
        self.run_id = "20261204-000000-cust001"
        self.exit_code = exit_code
        self.write_mode = write_mode
        self.stderr = stderr
        self.pulls: list[str] = []
        self.runs: list[dict[str, Any]] = []

    def build(self, *args: Any, **kwargs: Any) -> _FakeRes:
        raise AssertionError("custom driver must pull, not build")

    def pull(self, image: str, *, if_missing: bool = False, timeout_s: float = 600.0) -> _FakeRes:
        self.pulls.append(image)
        return _FakeRes(image=image)

    def run_foreground(
        self,
        image: str,
        *,
        name: str,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        nofile: int | None = None,
        network: str = "host",
        mounts: list[tuple[Path | str, str, bool]] | None = None,
        **kwargs: Any,
    ) -> _FakeRes:
        self.runs.append(
            {"image": image, "name": name, "command": command, "env": env, "network": network, "nofile": nofile}
        )
        mount_map = {dst: (Path(src), ro) for src, dst, ro in (mounts or [])}
        out_dir, out_ro = mount_map["/out"]
        assert out_ro is False

        if self.exit_code == 0 and self.write_mode == "valid":
            zero_err = {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0}
            lat = {"p50": 1.0, "p90": 2.0, "p95": 2.5, "p99": 3.0, "p999": 4.0, "max": 5.0, "mean": 1.2}
            write_jsonl(
                out_dir / "intervals.jsonl",
                [
                    {
                        "t_s": 0.0, "t_end_s": 2.0, "ts": 1764818100.0,
                        "stage": 1, "phase": "hold", "clients": 2,
                        "requests": 20, "ok": 20, "errors": zero_err,
                        "rps": 10.0, "bytes_in": 2000, "latency_ms": lat,
                    }
                ],
            )
            write_json(
                out_dir / "summary.json",
                {
                    "driver": "custom-tool",
                    "driver_version": "1.0.0",
                    "started_at": "2026-12-04T00:00:00.000Z",
                    "finished_at": "2026-12-04T00:00:02.000Z",
                    "load_started_ts": 1764818100.0,
                    "config": json.loads((env or {})["PERFBENCH_SCENARIO_JSON"]),
                    "stages": [
                        {
                            "stage": 1, "clients": 2, "duration_s": 2.0, "measured_s": 2.0,
                            "requests": 20, "ok": 20, "errors": zero_err,
                            "error_rate": 0.0, "rps": 10.0, "bytes_in": 2000, "latency_ms": lat,
                        }
                    ],
                    "totals": {
                        "requests": 20, "ok": 20, "errors": zero_err,
                        "error_rate": 0.0, "measured_s": 2.0,
                    },
                    "response_sample": {"status": 200, "headers_bytes": 80, "body_bytes": 20},
                },
            )
        elif self.exit_code == 0 and self.write_mode == "invalid":
            write_json(out_dir / "summary.json", {"driver": "broken"})
            write_jsonl(out_dir / "intervals.jsonl", [{"bad": True}])

        return _FakeRes(exit_code=self.exit_code, stderr=self.stderr)


def test_run_driver_custom_with_fake_runtime(tmp_path: Path) -> None:
    sc = _sample_custom_scenario()
    job = {"run_id": "20261204-000000-cust001", "scenarios": [sc]}
    rt = _FakeCustomRuntime()

    imgs = ensure_driver_images(job, rt)
    assert _DEBIAN_SLIM_IMAGE in imgs.values()
    assert len(rt.pulls) == 1

    out_dir = tmp_path / "out"
    run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 18080}, out_dir, job=job, runtime=rt)
    assert len(rt.pulls) == 1
    assert rt.runs[0]["command"] == ["bash", "-ec", "echo ok"]
    assert rt.runs[0]["network"] == "host"
    assert rt.runs[0]["env"]["PERFBENCH_TARGET_HOST"] == "127.0.0.1"
    assert rt.runs[0]["env"]["PERFBENCH_TARGET_PORT"] == "18080"
    assert rt.runs[0]["env"]["PERFBENCH_OUT_DIR"] == "/out"
    assert json.loads(rt.runs[0]["env"]["PERFBENCH_SCENARIO_JSON"])["driver"] == "custom"


def test_run_driver_custom_rejects_bad_output_nonzero_exit_and_missing_fields(tmp_path: Path) -> None:
    sc = _sample_custom_scenario()
    job = {"run_id": "20261204-000000-cust001", "scenarios": [sc]}

    rt_bad = _FakeCustomRuntime(write_mode="invalid")
    with pytest.raises(DriverValidationError):
        run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path / "inv", job=job, runtime=rt_bad)

    rt_fail = _FakeCustomRuntime(exit_code=1, stderr="boom")
    with pytest.raises(BenchError, match="custom driver exited with status 1.*boom"):
        run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path / "fail", job=job, runtime=rt_fail)

    rt_ok = _FakeCustomRuntime()
    with pytest.raises(BenchError, match="without 'image'"):
        run_driver({**sc, "image": ""}, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path / "m1", job=job, runtime=rt_ok)
    with pytest.raises(BenchError, match="without a valid 'command'"):
        run_driver({**sc, "command": []}, {"scheme": "http", "host": "127.0.0.1", "port": 8080}, tmp_path / "m2", job=job, runtime=rt_ok)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.mark.container
def test_custom_driver_container_end_to_end(tmp_path: Path) -> None:
    binary = _container_binary()
    if not binary:
        pytest.skip("no container runtime (docker/podman) available")

    lock = threading.Lock()
    request_count = [0]
    body = b"custom-ok"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            with lock:
                request_count[0] += 1
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    run_id = f"custtest-{int(time.time())}-{secrets.token_hex(3)}"
    rt = ContainerRuntime(run_id, binary=binary, role="loadgen")
    try:
        # Bash custom driver inside pinned debian:trixie-slim making 5 real HTTP requests
        # via /dev/tcp using PERFBENCH_TARGET_HOST & PERFBENCH_TARGET_PORT, checking
        # PERFBENCH_SCENARIO_JSON, and writing valid contract 8.2 outputs to PERFBENCH_OUT_DIR.
        custom_script = r"""
set -euo pipefail
test -n "$PERFBENCH_TARGET_HOST"
test -n "$PERFBENCH_TARGET_PORT"
test -n "$PERFBENCH_OUT_DIR"
test -n "$PERFBENCH_SCENARIO_JSON"

ok=0
bytes=0
for _ in 1 2 3 4 5; do
  exec 3<>"/dev/tcp/${PERFBENCH_TARGET_HOST}/${PERFBENCH_TARGET_PORT}"
  printf 'GET /hello HTTP/1.1\r\nHost: %s:%s\r\nConnection: close\r\n\r\n' \
    "$PERFBENCH_TARGET_HOST" "$PERFBENCH_TARGET_PORT" >&3
  resp=$(cat <&3)
  exec 3<&-
  case "$resp" in
    *"200 OK"*) ok=$((ok + 1)); bytes=$((bytes + ${#resp})) ;;
  esac
done

ts=$(date +%s)
cat > "${PERFBENCH_OUT_DIR}/intervals.jsonl" <<EOF
{"t_s":0.0,"t_end_s":1.0,"ts":${ts}.0,"stage":1,"phase":"hold","clients":1,"requests":${ok},"ok":${ok},"errors":{"timeout":0,"connect":0,"http_4xx":0,"http_5xx":0,"other":0},"rps":${ok}.0,"bytes_in":${bytes},"latency_ms":{"p50":1.0,"p90":1.5,"p95":1.8,"p99":2.0,"p999":2.0,"max":2.0,"mean":1.1}}
EOF

cat > "${PERFBENCH_OUT_DIR}/summary.json" <<EOF
{
  "driver": "custom-bash",
  "driver_version": "0.1.0",
  "load_model": "closed-loop",
  "started_at": "2026-12-04T00:00:00.000Z",
  "finished_at": "2026-12-04T00:00:01.000Z",
  "load_started_ts": ${ts}.0,
  "config": ${PERFBENCH_SCENARIO_JSON},
  "stages": [
    {
      "stage": 1,
      "clients": 1,
      "duration_s": 1.0,
      "measured_s": 1.0,
      "requests": ${ok},
      "ok": ${ok},
      "errors": {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0},
      "error_rate": 0.0,
      "rps": ${ok}.0,
      "bytes_in": ${bytes},
      "latency_ms": {"p50": 1.0, "p90": 1.5, "p95": 1.8, "p99": 2.0, "p999": 2.0, "max": 2.0, "mean": 1.1}
    }
  ],
  "totals": {
    "requests": ${ok},
    "ok": ${ok},
    "errors": {"timeout": 0, "connect": 0, "http_4xx": 0, "http_5xx": 0, "other": 0},
    "error_rate": 0.0,
    "measured_s": 1.0
  },
  "response_sample": {"status": 200, "headers_bytes": 90, "body_bytes": 9}
}
EOF
"""
        scenario = {
            "name": "custom-http",
            "driver": "custom",
            "image": _DEBIAN_SLIM_IMAGE,
            "command": ["bash", "-ec", custom_script],
            "stages": [{"clients": 1, "duration_s": 1}],
            "interval_s": 1,
            "settle_s": 0,
            "request_timeout_ms": 1000,
        }
        job = {"run_id": run_id, "scenarios": [scenario], "limits": {"unit_timeout_s": 60}}
        ensure_driver_images(job, rt)

        out_dir = tmp_path / "custom_out"
        run_driver(scenario, {"scheme": "http", "host": "127.0.0.1", "port": port}, out_dir, job=job, runtime=rt)
        validate_driver_output(out_dir)

        summary = read_json(out_dir / "summary.json")
        intervals = read_jsonl(out_dir / "intervals.jsonl")
        assert summary["driver"] == "custom-bash"
        assert summary["totals"]["ok"] == 5
        assert request_count[0] == 5
        assert len(intervals) == 1
        assert summary["config"]["name"] == "custom-http"

        # Verify contract enforcement when custom command writes invalid output.
        bad_sc = {
            **scenario,
            "name": "custom-invalid",
            "command": ["bash", "-ec", 'echo "{}" > "$PERFBENCH_OUT_DIR/summary.json"'],
        }
        with pytest.raises(DriverValidationError):
            run_driver(bad_sc, {"scheme": "http", "host": "127.0.0.1", "port": port}, tmp_path / "bad_out", job=job, runtime=rt)
    finally:
        rt.cleanup_run()
        server.shutdown()
        server.server_close()
