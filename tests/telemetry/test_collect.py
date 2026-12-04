"""Tests for collect.collect_host_samples against a fake Prometheus HTTP API."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from helpers.telemetry.collect import collect_host_samples


def _make_fake_prom(responses: dict[str, list[dict[str, Any]]]) -> tuple[ThreadingHTTPServer, list[str]]:
    seen_queries: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/v1/query":
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(parsed.query)
            expr = qs.get("query", [""])[0]
            seen_queries.append(expr)

            matched: list[dict[str, Any]] = []
            for prefix, res in responses.items():
                if expr.startswith(prefix):
                    matched = res
                    break

            payload = json.dumps({
                "status": "success",
                "data": {"resultType": "matrix", "result": matched},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return server, seen_queries


def test_collect_host_samples_raw_no_rate() -> None:
    responses: dict[str, list[dict[str, Any]]] = {
        'node_cpu_seconds_total{job="sut_node"}': [
            {"metric": {"cpu": "0", "mode": "user"}, "values": [[100.0, "10.0"], [102.0, "11.0"]]},
            {"metric": {"cpu": "1", "mode": "user"}, "values": [[100.0, "20.0"], [102.0, "21.5"]]},
            {"metric": {"cpu": "0", "mode": "idle"}, "values": [[100.0, "50.0"], [102.0, "51.0"]]},
            {"metric": {"cpu": "1", "mode": "idle"}, "values": [[100.0, "60.0"], [102.0, "60.5"]]},
        ],
        'node_cpu_seconds_total{job="loadgen_node"}': [
            {"metric": {"cpu": "0", "mode": "user"}, "values": [[100.0, "1.0"], [102.0, "2.0"]]},
            {"metric": {"cpu": "0", "mode": "idle"}, "values": [[100.0, "99.0"], [102.0, "100.0"]]},
        ],
        'node_network_receive_bytes_total{job="sut_node"': [
            {"metric": {"device": "eth0"}, "values": [[100.0, "1000"], [102.0, "3000"]]},
        ],
        'node_network_transmit_bytes_total{job="sut_node"': [
            {"metric": {"device": "eth0"}, "values": [[100.0, "2000"], [102.0, "6000"]]},
        ],
        'node_netstat_Tcp_RetransSegs{job="sut_node"}': [
            {"metric": {}, "values": [[100.0, "0"], [102.0, "2"]]},
        ],
        'perfbench_sut_up{job="sut_cgroup"}': [
            {"metric": {"candidate": ""}, "values": [[99.0, "0"]]},
            {"metric": {"candidate": "rust-actix"}, "values": [[100.0, "1"], [102.0, "1"]]},
        ],
        'perfbench_sut_cpu_usage_seconds_total{job="sut_cgroup"}': [
            {"metric": {"candidate": "rust-actix", "mode": "total"}, "values": [[100.0, "1.0"], [102.0, "3.0"]]},
            {"metric": {"candidate": "rust-actix", "mode": "user"}, "values": [[100.0, "0.8"], [102.0, "2.4"]]},
            {"metric": {"candidate": "rust-actix", "mode": "system"}, "values": [[100.0, "0.2"], [102.0, "0.6"]]},
        ],
        'perfbench_sut_memory_bytes{job="sut_cgroup"}': [
            {"metric": {"candidate": "rust-actix", "kind": "current"}, "values": [[100.0, "5000000"], [102.0, "6000000"]]},
            {"metric": {"candidate": "rust-actix", "kind": "anon"}, "values": [[100.0, "3000000"], [102.0, "4000000"]]},
            {"metric": {"candidate": "rust-actix", "kind": "working_set"}, "values": [[100.0, "4000000"], [102.0, "5000000"]]},
            {"metric": {"candidate": "rust-actix", "kind": "peak"}, "values": [[100.0, "4500000"], [102.0, "6500000"]]},
        ],
        'perfbench_sut_pids{job="sut_cgroup"}': [
            {"metric": {"candidate": "rust-actix"}, "values": [[100.0, "8"], [102.0, "8"]]},
        ],
        'perfbench_sut_cpu_throttled_seconds_total{job="sut_cgroup"}': [
            {"metric": {"candidate": "rust-actix"}, "values": [[100.0, "0.0"], [102.0, "0.1"]]},
        ],
        'node_time_seconds{job="sut_node"}': [
            {"metric": {}, "values": [[100.0, "100.1"], [102.0, "102.8"]]},
        ],
        'node_time_seconds{job="loadgen_node"}': [
            {"metric": {}, "values": [[100.0, "100.05"], [102.0, "102.2"]]},
        ],
        'perfbench_sut_read_time_seconds{job="sut_cgroup"}': [
            {"metric": {"candidate": "rust-actix"}, "values": [[100.0, "100.3"], [102.0, "102.4"]]},
        ],
    }

    server, seen = _make_fake_prom(responses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        prom_url = f"http://127.0.0.1:{server.server_port}"
        raw = collect_host_samples(prom_url, 100.0, 102.0)
    finally:
        server.shutdown()
        server.server_close()

    assert all("rate(" not in q for q in seen)
    assert raw["schema_version"] == 1
    assert raw["sut"]["vcpus"] == 2
    assert raw["sut"]["cpu_seconds"]["ts"] == [100.0, 102.0]
    assert raw["sut"]["cpu_seconds"]["read_ts"] == [100.1, 102.8]
    assert raw["sut"]["cpu_seconds"]["user"] == [30.0, 32.5]
    assert raw["sut"]["cpu_seconds"]["idle"] == [110.0, 111.5]
    assert raw["sut"]["container_cpu_seconds"]["read_ts"] == [100.3, 102.4]
    assert raw["sut"]["container_cpu_seconds"]["total"] == [1.0, 3.0]
    assert raw["sut"]["container_memory_bytes"]["working_set"] == [4_000_000.0, 5_000_000.0]
    assert raw["sut"]["container_pids"]["value"] == [8.0, 8.0]
    assert raw["sut"]["container_throttled_seconds"]["read_ts"] == [100.3, 102.4]
    assert raw["sut"]["container_throttled_seconds"]["value"] == [0.0, 0.1]
    assert raw["sut"]["net_bytes"] == {
        "ts": [100.0, 102.0],
        "read_ts": [100.1, 102.8],
        "rx": [1000.0, 3000.0],
        "tx": [2000.0, 6000.0],
    }
    assert raw["sut"]["tcp_retrans_segs"] == {
        "ts": [100.0, 102.0],
        "read_ts": [100.1, 102.8],
        "value": [0.0, 2.0],
    }
    assert raw["loadgen"]["vcpus"] == 1
    assert raw["loadgen"]["cpu_seconds"]["read_ts"] == [100.05, 102.2]
    assert raw["loadgen"]["cpu_seconds"]["user"] == [1.0, 2.0]


def test_collect_host_samples_without_read_time_gauges() -> None:
    responses: dict[str, list[dict[str, Any]]] = {
        'node_cpu_seconds_total{job="sut_node"}': [
            {"metric": {"cpu": "0", "mode": "user"}, "values": [[100.0, "1.0"], [102.0, "2.0"]]},
            {"metric": {"cpu": "0", "mode": "idle"}, "values": [[100.0, "9.0"], [102.0, "10.0"]]},
        ],
        'node_cpu_seconds_total{job="loadgen_node"}': [
            {"metric": {"cpu": "0", "mode": "user"}, "values": [[100.0, "1.0"], [102.0, "1.5"]]},
        ],
    }
    server, _ = _make_fake_prom(responses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw = collect_host_samples(f"http://127.0.0.1:{server.server_port}", 100.0, 102.0)
    finally:
        server.shutdown()
        server.server_close()

    assert "read_ts" not in raw["sut"]["cpu_seconds"]
    assert "read_ts" not in raw["loadgen"]["cpu_seconds"]
