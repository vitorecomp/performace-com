"""Unit and container integration tests for the k6 load driver wrapper (contract 8.4)."""

from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import socket
import socketserver
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from helpers.agent.containers import ContainerRuntime
from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json, read_jsonl
from helpers.load.drivers import ensure_driver_images, run_driver, validate_driver_output
from helpers.load.k6.convert import (
    SparseHdrHistogram,
    classify_k6_request,
    convert_k6_output,
)
from helpers.load.k6.runner import build_k6_config, resolve_k6_script

_IMAGES_PATH = Path(__file__).resolve().parents[2] / "helpers" / "telemetry" / "images.json"


def _k6_image() -> str:
    return str(read_json(_IMAGES_PATH)["k6"])


def _container_binary() -> str | None:
    override = os.environ.get("PERFBENCH_CONTAINER_RUNTIME")
    if override:
        return shutil.which(override)
    return shutil.which("docker") or shutil.which("podman")


def _k6_point(metric: str, ts_iso: str, value: float, tags: dict[str, Any] | None = None) -> str:
    return json.dumps(
        {
            "type": "Point",
            "metric": metric,
            "data": {"time": ts_iso, "value": value, "tags": tags or {}},
        }
    )


def _sample_k6_scenario(script: str = "workload/test.js") -> dict[str, Any]:
    return {
        "name": "k6-hello",
        "driver": "k6",
        "script": script,
        "warmup": {"clients": 2, "duration_s": 1},
        "stages": [
            {"clients": 4, "duration_s": 3},
            {"clients": 8, "duration_s": 3},
        ],
        "interval_s": 1,
        "settle_s": 1,
        "think_time_ms": 10,
        "think_time_jitter": 0.1,
        "request_timeout_ms": 500,
    }


def test_sparse_hdr_histogram_accuracy_and_unaveraged_merge() -> None:
    fast = SparseHdrHistogram()
    for _ in range(90):
        fast.record_ms(1.234)
    slow = SparseHdrHistogram()
    for _ in range(10):
        slow.record_ms(120.5)

    merged = SparseHdrHistogram()
    merged.merge_from(fast)
    merged.merge_from(slow)

    lat = merged.to_latency_ms()
    assert lat["p50"] is not None and abs(lat["p50"] - 1.234) < 0.01
    assert lat["p95"] is not None and abs(lat["p95"] - 120.5) < 0.2
    assert lat["max"] == 120.5
    assert lat["mean"] is not None and abs(lat["mean"] - (90 * 1.234 + 10 * 120.5) / 100.0) < 0.02

    empty = SparseHdrHistogram().to_latency_ms()
    assert all(v is None for v in empty.values())


def test_classify_k6_request_covers_all_buckets() -> None:
    assert classify_k6_request({"status": "200", "error": "", "error_code": ""}) == ("ok", 200)
    assert classify_k6_request({"status": "204"}) == ("ok", 204)
    assert classify_k6_request({"status": "404"}) == ("http_4xx", 404)
    assert classify_k6_request({"status": "503"}) == ("http_5xx", 503)
    assert classify_k6_request({"status": "0", "error_code": "1050", "error": "request timeout"}) == (
        "timeout",
        None,
    )
    assert classify_k6_request({"status": "0", "error": "context deadline exceeded"}) == ("timeout", None)
    assert classify_k6_request({"status": "0", "error_code": "1212", "error": "dial tcp: connection refused"}) == (
        "connect",
        None,
    )
    assert classify_k6_request({"status": "0", "error": "unexpected EOF"}) == ("other", None)


def test_build_k6_config_maps_warmup_and_stages_to_vus() -> None:
    cfg = build_k6_config(_sample_k6_scenario())
    assert cfg["noUsageReport"] is True
    scen = cfg["scenarios"]["perfbench_ramp"]
    assert scen["executor"] == "ramping-vus"
    assert scen["startVUs"] == 2
    assert scen["stages"] == [
        {"duration": "1s", "target": 2},
        {"duration": "1s", "target": 4},
        {"duration": "2s", "target": 4},
        {"duration": "1s", "target": 8},
        {"duration": "2s", "target": 8},
    ]
    assert scen["gracefulRampDown"] == "0s"


def test_convert_k6_output_boundaries_separate_histograms_and_errors(tmp_path: Path) -> None:
    scenario = {
        "name": "k6-step",
        "driver": "k6",
        "script": "workload/step.js",
        "warmup": {"clients": 2, "duration_s": 1},
        "stages": [{"clients": 4, "duration_s": 3}],
        "interval_s": 1,
        "settle_s": 1,
        "request_timeout_ms": 500,
    }
    # Timeline anchored at 2026-12-04T00:00:00.000Z:
    #   [0, 1): warmup (stage 0)
    #   [1, 2): stage 1 settle (excluded from stage summary)
    #   [2, 3): stage 1 hold bucket 1 -> 10 fast requests at 2.0ms
    #   [3, 4): stage 1 hold bucket 2 -> 2 slow requests at 80.0ms + 1 timeout + 1 404 + 1 500 + 1 connect
    lines = [
        _k6_point("http_req_duration", "2026-12-04T00:00:00.000000000Z", 5.0, {"status": "200"}),
        _k6_point("data_received", "2026-12-04T00:00:00.000000000Z", 120),
        # Settle request at 1.5s (must NOT enter stage 1 summary!)
        _k6_point("http_req_duration", "2026-12-04T00:00:01.500000000Z", 500.0, {"status": "200"}),
        _k6_point("data_received", "2026-12-04T00:00:01.500000000Z", 120),
    ]
    for i in range(10):
        ts = f"2026-12-04T00:00:02.{i:03d}000000Z"
        lines.append(_k6_point("http_req_duration", ts, 2.0, {"status": "200"}))
        lines.append(_k6_point("data_received", ts, 100))
    for i in range(2):
        ts = f"2026-12-04T00:00:03.{i:03d}000000Z"
        lines.append(_k6_point("http_req_duration", ts, 80.0, {"status": "200"}))
        lines.append(_k6_point("data_received", ts, 100))
    # Errors during hold bucket 2 (none of their latencies may enter histogram!)
    lines.append(_k6_point("http_req_duration", "2026-12-04T00:00:03.200Z", 500.0, {"status": "0", "error_code": "1050", "error": "request timeout"}))
    lines.append(_k6_point("http_req_duration", "2026-12-04T00:00:03.300Z", 0.1, {"status": "404"}))
    lines.append(_k6_point("http_req_duration", "2026-12-04T00:00:03.400Z", 0.1, {"status": "503"}))
    lines.append(_k6_point("http_req_duration", "2026-12-04T00:00:03.500Z", 0.1, {"status": "0", "error_code": "1212", "error": "connection refused"}))

    raw_path = tmp_path / "k6_raw.jsonl"
    raw_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    summary = convert_k6_output(
        raw_path,
        scenario=scenario,
        config_record={"script": "workload/step.js"},
        out_dir=out_dir,
        driver_version="2.4.0",
        started_ts=1764806400.0,
        finished_ts=1764806404.0,
    )
    validate_driver_output(out_dir)

    intervals = read_jsonl(out_dir / "intervals.jsonl")
    assert [(iv["stage"], iv["phase"], iv["t_s"], iv["t_end_s"]) for iv in intervals] == [
        (0, "warmup", 0.0, 1.0),
        (1, "settle", 1.0, 2.0),
        (1, "hold", 2.0, 3.0),
        (1, "hold", 3.0, 4.0),
    ]

    assert summary["driver"] == "k6"
    assert summary["driver_version"] == "2.4.0"
    assert summary["load_model"] == "closed-loop"
    st = summary["stages"][0]
    assert st["measured_s"] == 2.0
    assert st["requests"] == 16
    assert st["ok"] == 12
    assert st["errors"] == {"timeout": 1, "connect": 1, "http_4xx": 1, "http_5xx": 1, "other": 0}
    assert st["rps"] == 6.0
    assert st["bytes_in"] == 1200
    # True stage p50 over 10x2ms + 2x80ms is 2.0ms (averaging interval p50s would wrongly give 41ms!).
    # Settle's 500ms sample and timeout's 500ms sample MUST NOT appear in max!
    assert st["latency_ms"]["p50"] == 2.0
    assert abs(st["latency_ms"]["p99"] - 80.0) < 0.2
    assert st["latency_ms"]["max"] == 80.0


def test_convert_k6_output_all_timeouts_yields_null_latencies_and_null_sample(tmp_path: Path) -> None:
    scenario = {
        "name": "k6-timeout",
        "driver": "k6",
        "script": "workload/t.js",
        "stages": [{"clients": 2, "duration_s": 2}],
        "interval_s": 1,
        "settle_s": 0,
    }
    raw_path = tmp_path / "k6_raw.jsonl"
    raw_path.write_text(
        "\n".join(
            [
                _k6_point("http_req_duration", "2026-12-04T00:00:00.100Z", 500.0, {"status": "0", "error_code": "1050"}),
                _k6_point("http_req_duration", "2026-12-04T00:00:01.100Z", 500.0, {"status": "0", "error_code": "1050"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    summary = convert_k6_output(
        raw_path,
        scenario=scenario,
        config_record={},
        out_dir=out_dir,
        driver_version="2.4.0",
        started_ts=1764806400.0,
        finished_ts=1764806402.0,
    )
    validate_driver_output(out_dir)
    assert summary["response_sample"] is None
    assert summary["stages"][0]["ok"] == 0
    assert summary["stages"][0]["errors"]["timeout"] == 2
    assert all(v is None for v in summary["stages"][0]["latency_ms"].values())


def test_resolve_k6_script_rejects_traversal() -> None:
    with pytest.raises(BenchError, match="escapes benchmark directory"):
        resolve_k6_script(
            {"name": "bad", "script": "../../etc/passwd"},
            {"benchmark": {"slug": "rust-vs-zig-http"}},
        )


@dataclass
class _FakeRes:
    image: str = ""
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _FakeK6Runtime:
    def __init__(self, *, exit_code: int = 0, stderr: str = "") -> None:
        self.run_id = "20261204-000000-k6test1"
        self.exit_code = exit_code
        self.stderr = stderr
        self.pulls: list[str] = []
        self.runs: list[dict[str, Any]] = []

    def build(self, *args: Any, **kwargs: Any) -> _FakeRes:
        raise AssertionError("k6 should pull, not build")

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
        user: str | None = None,
        **kwargs: Any,
    ) -> _FakeRes:
        self.runs.append(
            {"image": image, "name": name, "command": command, "env": env, "network": network, "user": user}
        )
        mount_map = {dst: (Path(src), ro) for src, dst, ro in (mounts or [])}
        work_dir, work_ro = mount_map["/work"]
        assert work_ro is False
        assert mount_map["/workload"][1] is True
        if self.exit_code == 0:
            (work_dir / "k6_raw.jsonl").write_text(
                "\n".join(
                    [
                        _k6_point("http_req_duration", "2026-12-04T00:00:00.100Z", 1.2, {"status": "200"}),
                        _k6_point("data_received", "2026-12-04T00:00:00.100Z", 130),
                        _k6_point("http_req_duration", "2026-12-04T00:00:02.100Z", 1.5, {"status": "200"}),
                        _k6_point("data_received", "2026-12-04T00:00:02.100Z", 130),
                        _k6_point("http_req_duration", "2026-12-04T00:00:05.100Z", 2.0, {"status": "200"}),
                        _k6_point("data_received", "2026-12-04T00:00:05.100Z", 130),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
        return _FakeRes(exit_code=self.exit_code, stderr=self.stderr)


def test_run_driver_k6_with_fake_runtime(tmp_path: Path) -> None:
    script_file = tmp_path / "hello.js"
    script_file.write_text("export default function() {}\n", encoding="utf-8")
    sc = _sample_k6_scenario(script=str(script_file))
    job = {"run_id": "20261204-000000-k6test1", "scenarios": [sc], "images": {"k6": _k6_image()}}
    rt = _FakeK6Runtime()

    imgs = ensure_driver_images(job, rt)
    assert imgs["k6"] == _k6_image()
    assert len(rt.pulls) == 1

    out_dir = tmp_path / "out"
    run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 18080}, out_dir, job=job, runtime=rt)
    # Image pull reused from cache.
    assert len(rt.pulls) == 1
    assert rt.runs[0]["network"] == "host"
    assert rt.runs[0]["env"]["PERFBENCH_TARGET_URL"] == "http://127.0.0.1:18080"
    assert rt.runs[0]["env"]["PERFBENCH_TARGET_HOST"] == "127.0.0.1"
    assert rt.runs[0]["env"]["PERFBENCH_TARGET_PORT"] == "18080"

    summary = read_json(out_dir / "summary.json")
    assert summary["driver"] == "k6"
    assert summary["driver_version"] == "2.4.0"
    assert summary["totals"]["ok"] == 2

    # Non-zero exit raises BenchError.
    rt_bad = _FakeK6Runtime(exit_code=99, stderr="syntax error")
    with pytest.raises(BenchError, match="k6 exited with status 99"):
        run_driver(sc, {"scheme": "http", "host": "127.0.0.1", "port": 18080}, tmp_path / "bad", job=job, runtime=rt_bad)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@pytest.mark.container
def test_k6_container_end_to_end(tmp_path: Path) -> None:
    binary = _container_binary()
    if not binary:
        pytest.skip("no container runtime (docker/podman) available")

    lock = threading.Lock()
    counts = {"ok": 0, "err404": 0, "slow": 0}
    body = b"Hello from k6 test!"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/hello":
                with lock:
                    counts["ok"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/missing":
                with lock:
                    counts["err404"] += 1
                self.send_response(404)
                self.send_header("Content-Length", "9")
                self.end_headers()
                self.wfile.write(b"not found")
            elif self.path == "/slow":
                with lock:
                    counts["slow"] += 1
                time.sleep(0.4)
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                except OSError:
                    pass
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    run_id = f"k6test-{int(time.time())}-{secrets.token_hex(3)}"
    rt = ContainerRuntime(run_id, binary=binary, role="loadgen")
    try:
        # 1. Healthy stepped-ramp k6 script matching exact server request count.
        script_ok = tmp_path / "ok.js"
        script_ok.write_text(
            """import http from 'k6/http';
import { sleep } from 'k6';

const BASE = __ENV.PERFBENCH_TARGET_URL;
const THINK_S = Number(__ENV.PERFBENCH_THINK_TIME_MS || '20') / 1000.0;
const TIMEOUT = `${__ENV.PERFBENCH_REQUEST_TIMEOUT_MS || '1000'}ms`;

export default function () {
  http.get(`${BASE}/hello`, { timeout: TIMEOUT });
  sleep(THINK_S);
}
""",
            encoding="utf-8",
        )
        sc_ok = {
            "name": "k6-plaintext",
            "driver": "k6",
            "script": str(script_ok),
            "warmup": {"clients": 2, "duration_s": 1},
            "stages": [
                {"clients": 2, "duration_s": 2},
                {"clients": 4, "duration_s": 2},
            ],
            "interval_s": 1,
            "settle_s": 1,
            "think_time_ms": 25,
            "think_time_jitter": 0.0,
            "request_timeout_ms": 1000,
        }
        job = {
            "run_id": run_id,
            "scenarios": [sc_ok],
            "images": {"k6": _k6_image()},
            "limits": {"unit_timeout_s": 120},
        }
        ensure_driver_images(job, rt)
        out_ok = tmp_path / "out_ok"
        run_driver(sc_ok, {"scheme": "http", "host": "127.0.0.1", "port": port}, out_ok, job=job, runtime=rt)
        validate_driver_output(out_ok)

        summary = read_json(out_ok / "summary.json")
        intervals = read_jsonl(out_ok / "intervals.jsonl")
        assert summary["driver"] == "k6"
        assert summary["driver_version"] == "2.4.0"
        assert summary["load_model"] == "closed-loop"
        assert len(summary["stages"]) == 2
        assert summary["stages"][0]["measured_s"] == 1.0
        assert summary["stages"][1]["measured_s"] == 1.0
        assert summary["totals"]["ok"] > 50
        assert summary["totals"]["error_rate"] == 0.0
        assert summary["response_sample"]["status"] == 200
        assert summary["response_sample"]["body_bytes"] > 0
        assert sum(iv["requests"] for iv in intervals) == counts["ok"]

        # 2. Error classification against real k6 v2.4.0 (404 + timeout + connect error
        #    all classified accurately and excluded from histogram).
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tmp_sock:
            tmp_sock.bind(("127.0.0.1", 0))
            closed_port = tmp_sock.getsockname()[1]

        script_err = tmp_path / "err.js"
        script_err.write_text(
            f"""import http from 'k6/http';
const BASE = __ENV.PERFBENCH_TARGET_URL;
export default function () {{
  http.get(`${{BASE}}/missing`, {{ timeout: '150ms' }});
  http.get(`${{BASE}}/slow`, {{ timeout: '100ms' }});
  http.get('http://127.0.0.1:{closed_port}/refused', {{ timeout: '150ms' }});
}}
""",
            encoding="utf-8",
        )
        sc_err = {
            "name": "k6-errors",
            "driver": "k6",
            "script": str(script_err),
            "stages": [{"clients": 1, "duration_s": 1}],
            "interval_s": 1,
            "settle_s": 0,
            "request_timeout_ms": 150,
        }
        out_err = tmp_path / "out_err"
        run_driver(sc_err, {"scheme": "http", "host": "127.0.0.1", "port": port}, out_err, job=job, runtime=rt)
        validate_driver_output(out_err)
        sum_err = read_json(out_err / "summary.json")
        assert sum_err["totals"]["ok"] == 0
        assert sum_err["totals"]["errors"]["http_4xx"] >= 1
        assert sum_err["totals"]["errors"]["timeout"] >= 1
        assert sum_err["totals"]["errors"]["connect"] >= 1
        assert all(v is None for v in sum_err["stages"][0]["latency_ms"].values())
    finally:
        rt.cleanup_run()
        server.shutdown()
        server.server_close()
