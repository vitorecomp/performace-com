"""Container integration test for helpers/load/ramp-http/ via real ContainerRuntime.

Exercises helpers.agent.containers.ContainerRuntime + helpers.load.drivers
(ensure_driver_images, run_driver, validate_driver_output) end to end against a
local HTTP server on an ephemeral 127.0.0.1 port.
"""

from __future__ import annotations

import http.server
import os
import secrets
import shutil
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from helpers.agent.conformance import run_conformance
from helpers.agent.containers import ContainerRuntime
from helpers.common.jsonio import read_json, read_jsonl
from helpers.load.drivers import ensure_driver_images, run_driver, validate_driver_output


def _container_binary() -> str | None:
    override = os.environ.get("PERFBENCH_CONTAINER_RUNTIME")
    if override:
        return shutil.which(override)
    return shutil.which("docker") or shutil.which("podman")


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.mark.container
def test_ramp_http_container_end_to_end(tmp_path: Path) -> None:
    binary = _container_binary()
    if not binary:
        pytest.skip("no container runtime (docker/podman) available")

    count_lock = threading.Lock()
    request_count = [0]
    body = b"Hello, world!"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            with count_lock:
                request_count[0] += 1
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    run_id = f"loadtest-{int(time.time())}-{secrets.token_hex(3)}"
    rt = ContainerRuntime(run_id, binary=binary, role="loadgen")
    try:
        scenario = {
            "name": "plaintext",
            "driver": "ramp-http",
            "request": {"method": "GET", "path": "/hello", "headers": {}, "body_b64": None},
            "warmup": {"clients": 4, "duration_s": 1},
            "stages": [
                {"clients": 4, "duration_s": 2},
                {"clients": 8, "duration_s": 2},
            ],
            "think_time_ms": 10,
            "think_time_jitter": 0.1,
            "request_timeout_ms": 1000,
            "interval_s": 1,
            "settle_s": 1,
            "threads": 2,
            "seed": 42,
        }
        job = {"run_id": run_id, "scenarios": [scenario], "limits": {"unit_timeout_s": 120}}

        imgs = ensure_driver_images(job, rt)
        assert "ramp-http" in imgs

        out_dir = tmp_path / "driver-out"
        run_driver(
            scenario,
            {"scheme": "http", "host": "127.0.0.1", "port": port},
            out_dir,
            job=job,
            runtime=rt,
        )
        validate_driver_output(out_dir)

        summary = read_json(out_dir / "summary.json")
        intervals = read_jsonl(out_dir / "intervals.jsonl")

        assert summary["driver"] == "ramp-http"
        assert summary["load_model"] == "closed-loop"
        assert len(summary["stages"]) == 2
        assert summary["totals"]["ok"] > 100
        assert summary["totals"]["error_rate"] == 0.0
        assert summary["response_sample"]["status"] == 200
        assert summary["response_sample"]["body_bytes"] == len(body)
        for st in summary["stages"]:
            actual_think = st["think_time_ms_actual"]
            assert actual_think is not None
            assert abs(actual_think - 10.0) / 10.0 < 0.03

        driver_all_reqs = sum(iv["requests"] for iv in intervals)
        assert driver_all_reqs == request_count[0]

        # Conformance client and ramp-http must agree on headers_bytes (header lines only).
        conf_report, conf_sample = run_conformance(
            "127.0.0.1",
            port,
            checks=[
                {
                    "name": "hello",
                    "request": {"method": "GET", "path": "/hello"},
                    "expect": {"status": 200, "body": "Hello, world!"},
                }
            ],
            scenario_request={"method": "GET", "path": "/hello"},
        )
        assert conf_report.ok
        assert conf_sample is not None
        assert summary["response_sample"] == conf_sample.to_dict()
    finally:
        rt.cleanup_run()
        server.shutdown()
        server.server_close()
