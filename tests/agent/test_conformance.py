"""Tests for `helpers.agent.conformance` against a real loopback HTTP server."""

from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Iterator

import pytest

from helpers.agent.conformance import run_conformance


@pytest.fixture()
def http_server() -> Iterator[tuple[str, int]]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/hello":
                body = b"Hello, world!"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/json":
                body = b'{"b": 2, "a": 1, "flag": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/json-int-flag":
                body = b'{"b": 2, "a": 1, "flag": 1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            resp = json.dumps({"echo": raw.decode("utf-8"), "hdr": self.headers.get("X-Test", "")}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", int(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()


def test_conformance_all_expectation_types_pass(http_server: tuple[str, int]) -> None:
    host, port = http_server
    hello_sha = hashlib.sha256(b"Hello, world!").hexdigest()
    checks = [
        {
            "name": "hello-body",
            "request": {"method": "GET", "path": "/hello"},
            "expect": {"status": 200, "body": "Hello, world!", "headers": {"content-type": "text/plain"}},
        },
        {
            "name": "hello-sha",
            "request": {"method": "GET", "path": "/hello"},
            "expect": {"status": 200, "body_sha256": hello_sha},
        },
        {
            "name": "json-eq",
            "request": {"method": "GET", "path": "/json"},
            "expect": {"status": 200, "json": {"a": 1, "b": 2, "flag": True}, "headers": {"Content-Type": "application/json"}},
        },
        {
            "name": "post-b64",
            "request": {
                "method": "POST",
                "path": "/submit",
                "headers": {"X-Test": "abc"},
                "body_b64": base64.b64encode(b"payload").decode("ascii"),
            },
            "expect": {"status": 201, "json": {"echo": "payload", "hdr": "abc"}},
        },
    ]

    report, sample = run_conformance(host, port, checks, scenario_request={"method": "GET", "path": "/hello"})
    assert report.ok is True
    assert report.error is None
    assert len(report.checks) == 4
    assert all(c.ok for c in report.checks)
    assert sample is not None
    assert sample.status == 200
    assert sample.body_bytes == len(b"Hello, world!")
    assert sample.headers_bytes > 0


def test_conformance_detects_mismatches_and_bool_vs_int(http_server: tuple[str, int]) -> None:
    host, port = http_server

    # Bool vs int must NOT match
    report, sample = run_conformance(
        host,
        port,
        [{"name": "bool", "request": {"method": "GET", "path": "/json-int-flag"}, "expect": {"status": 200, "json": {"a": 1, "b": 2, "flag": True}}}],
        scenario_request={"method": "GET", "path": "/hello"},
    )
    assert report.ok is False
    assert sample is None
    assert "bool" in (report.error or "")

    # Header prefix mismatch
    report2, _ = run_conformance(
        host,
        port,
        [{"name": "hdr", "request": {"method": "GET", "path": "/hello"}, "expect": {"status": 200, "headers": {"content-type": "application/json"}}}],
    )
    assert report2.ok is False
    assert "do not start with" in (report2.error or "")

    # Missing header
    report3, _ = run_conformance(
        host,
        port,
        [{"name": "missing-hdr", "request": {"method": "GET", "path": "/hello"}, "expect": {"status": 200, "headers": {"x-missing": "foo"}}}],
    )
    assert report3.ok is False
    assert "missing expected header" in (report3.error or "")

    # Status mismatch and sha mismatch
    report4, _ = run_conformance(
        host,
        port,
        [
            {"name": "status", "request": {"method": "GET", "path": "/missing"}, "expect": {"status": 200}},
            {"name": "sha", "request": {"method": "GET", "path": "/hello"}, "expect": {"status": 200, "body_sha256": "0" * 64}},
        ],
    )
    assert report4.ok is False
    assert len(report4.checks) == 2
    assert all(not c.ok for c in report4.checks)


def test_conformance_tcp_timeout_names_firewall_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr("helpers.agent.conformance._send_http", raise_timeout)
    report, sample = run_conformance(
        "10.128.0.5",
        8080,
        [{"name": "hello", "request": {"method": "GET", "path": "/hello"}, "expect": {"status": 200}}],
        run_id="20261204-010000-abc1234",
    )
    assert report.ok is False
    assert sample is None
    err = report.error or ""
    assert "network path is blocked" in err
    assert "perfbench-20261204-010000-abc1234-loadgen-to-sut" in err
