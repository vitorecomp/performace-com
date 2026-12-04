"""HTTP conformance checks executed from the loadgen host before load measurement."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
import errno
import hashlib
import http.client
import json
import time
from typing import Any

from helpers.common.errors import BenchError


class ConformanceError(BenchError):
    """Raised when a candidate fails a conformance expectation."""


@dataclass(frozen=True)
class ConformanceCheckResult:
    """Outcome of one conformance check."""

    name: str
    ok: bool
    error: str | None
    status: int | None
    headers_bytes: int
    body_bytes: int


@dataclass(frozen=True)
class ConformanceReport:
    """Aggregate outcome across all conformance checks."""

    ok: bool
    checks: list[ConformanceCheckResult]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "checks": [asdict(c) for c in self.checks],
        }


@dataclass(frozen=True)
class ResponseSample:
    """Recorded sample response to a scenario request."""

    status: int
    headers_bytes: int
    body_bytes: int

    def to_dict(self) -> dict[str, int]:
        return {
            "status": self.status,
            "headers_bytes": self.headers_bytes,
            "body_bytes": self.body_bytes,
        }


def _json_equal(actual: Any, expected: Any) -> bool:
    """Strict JSON structural equality that distinguishes bool from int."""
    if type(actual) is bool or type(expected) is bool:
        return type(actual) is type(expected) and actual is expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        if actual.keys() != expected.keys():
            return False
        return all(_json_equal(actual[k], expected[k]) for k in expected)
    if isinstance(actual, list) and isinstance(expected, list):
        if len(actual) != len(expected):
            return False
        return all(_json_equal(a, b) for a, b in zip(actual, expected))
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return actual == expected
    return type(actual) is type(expected) and actual == expected


def _headers_wire_size(headers: list[tuple[str, str]]) -> int:
    total = 0
    for name, value in headers:
        total += len(name.encode("latin-1", errors="replace")) + 2
        total += len(value.encode("latin-1", errors="replace")) + 2
    return total


def _decode_request_body(request: dict[str, Any]) -> bytes | None:
    if request.get("body_b64") is not None:
        return base64.b64decode(str(request["body_b64"]))
    if request.get("body") is not None:
        raw = request["body"]
        return raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
    return None


def _is_tcp_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ETIMEDOUT:
        return True
    return "timed out" in str(exc).lower()


def _format_request_error(host: str, port: int, exc: BaseException, *, run_id: str | None = None) -> str:
    if _is_tcp_timeout(exc):
        fw_rule = f"perfbench-{run_id}-loadgen-to-sut" if run_id else "perfbench-<run_id>-loadgen-to-sut"
        return (
            f"TCP timeout connecting to SUT {host}:{port} "
            f"(network path is blocked; check firewall rule {fw_rule}): {exc}"
        )
    return f"request failed: {exc}"


def _send_http(
    host: str,
    port: int,
    request: dict[str, Any],
    *,
    timeout_s: float = 10.0,
    connect_retries: int = 3,
    retry_delay_s: float = 0.2,
) -> tuple[int, list[tuple[str, str]], bytes]:
    method = str(request.get("method", "GET")).upper()
    path = str(request.get("path", "/"))
    headers = {str(k): str(v) for k, v in (request.get("headers") or {}).items()}
    body = _decode_request_body(request)

    last_exc: Exception | None = None
    for attempt in range(max(1, connect_retries)):
        conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            resp_headers = resp.getheaders()
            resp_body = resp.read()
            return resp.status, resp_headers, resp_body
        except (ConnectionRefusedError, TimeoutError, http.client.HTTPException, OSError) as exc:
            last_exc = exc
            if _is_tcp_timeout(exc):
                raise
            if attempt + 1 < connect_retries:
                time.sleep(retry_delay_s)
        finally:
            conn.close()
    assert last_exc is not None
    raise last_exc


def evaluate_expectation(
    status: int,
    headers: list[tuple[str, str]],
    body: bytes,
    expect: dict[str, Any],
) -> str | None:
    """Return None when response satisfies `expect`, or a concise mismatch reason."""
    if "status" in expect and expect["status"] is not None:
        expected_status = int(expect["status"])
        if status != expected_status:
            return f"expected status {expected_status}, got {status}"

    if "body" in expect and expect["body"] is not None:
        try:
            actual_text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            return f"response body is not valid UTF-8: {exc}"
        expected_text = str(expect["body"])
        if actual_text != expected_text:
            return f"expected body {expected_text!r}, got {actual_text!r}"

    if "json" in expect and expect["json"] is not None:
        try:
            actual_json = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return f"response body is not valid JSON: {exc}"
        if not _json_equal(actual_json, expect["json"]):
            return f"expected JSON {expect['json']!r}, got {actual_json!r}"

    if "body_sha256" in expect and expect["body_sha256"] is not None:
        expected_hash = str(expect["body_sha256"]).lower()
        actual_hash = hashlib.sha256(body).hexdigest()
        if actual_hash != expected_hash:
            return f"expected body sha256 {expected_hash}, got {actual_hash}"

    expected_headers = expect.get("headers") or {}
    for exp_name, exp_prefix in expected_headers.items():
        target_name = str(exp_name).lower()
        matching = [val for key, val in headers if key.lower() == target_name]
        if not matching:
            return f"missing expected header {exp_name!r}"
        prefix = str(exp_prefix)
        if not any(val.startswith(prefix) for val in matching):
            return f"header {exp_name!r} values {matching!r} do not start with {prefix!r}"

    return None


def probe_request(
    host: str,
    port: int,
    request: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> ResponseSample:
    """Send one scenario request and record status, header bytes, and body bytes."""
    status, headers, body = _send_http(host, port, request, timeout_s=timeout_s)
    return ResponseSample(
        status=status,
        headers_bytes=_headers_wire_size(headers),
        body_bytes=len(body),
    )


def run_conformance(
    host: str,
    port: int,
    checks: list[dict[str, Any]],
    *,
    scenario_request: dict[str, Any] | None = None,
    timeout_s: float = 10.0,
    run_id: str | None = None,
) -> tuple[ConformanceReport, ResponseSample | None]:
    """Execute all conformance checks against `host:port` and optionally probe `scenario_request`."""
    results: list[ConformanceCheckResult] = []
    errors: list[str] = []

    for check in checks:
        name = str(check.get("name") or "unnamed")
        request = check.get("request") or {}
        expect = check.get("expect") or {}
        try:
            status, headers, body = _send_http(host, port, request, timeout_s=timeout_s)
            h_bytes = _headers_wire_size(headers)
            b_bytes = len(body)
            err = evaluate_expectation(status, headers, body, expect)
            ok = err is None
            if err is not None:
                errors.append(f"{name}: {err}")
            results.append(
                ConformanceCheckResult(
                    name=name,
                    ok=ok,
                    error=err,
                    status=status,
                    headers_bytes=h_bytes,
                    body_bytes=b_bytes,
                )
            )
        except Exception as exc:
            err = _format_request_error(host, port, exc, run_id=run_id)
            errors.append(f"{name}: {err}")
            results.append(
                ConformanceCheckResult(
                    name=name,
                    ok=False,
                    error=err,
                    status=None,
                    headers_bytes=0,
                    body_bytes=0,
                )
            )

    all_ok = len(errors) == 0
    sample: ResponseSample | None = None
    if all_ok and scenario_request is not None:
        try:
            sample = probe_request(host, port, scenario_request, timeout_s=timeout_s)
        except Exception as exc:
            all_ok = False
            errors.append(f"scenario probe failed: {_format_request_error(host, port, exc, run_id=run_id)}")

    report = ConformanceReport(
        ok=all_ok,
        checks=results,
        error="; ".join(errors) if errors else None,
    )
    return report, sample
