"""Unit tests for helpers.common.bus (FileBus, GcsBus with fake HTTP server, tokens)."""

from __future__ import annotations

import http.server
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

from helpers.common.bus import (
    BusError,
    BusTimeout,
    FileBus,
    GcsBus,
    gcloud_token_provider,
    metadata_token_provider,
    open_bus,
)


def test_file_bus_roundtrip_if_absent_and_wait(tmp_path: Path) -> None:
    bus_dir = tmp_path / "bus"
    bus = open_bus(bus_dir.as_uri())
    assert isinstance(bus, FileBus)

    assert bus.get_bytes("missing.txt") is None
    assert bus.get_json("missing.json") is None
    assert not bus.exists("missing.json")
    bus.delete("missing.json")  # idempotent

    assert bus.put_bytes("lock.txt", b"first", if_absent=True) is True
    assert bus.put_bytes("lock.txt", b"second", if_absent=True) is False
    assert bus.get_bytes("lock.txt") == b"first"

    bus.put_json("units/e1/u1/unit.json", {"status": "ok", "trial": 1})
    assert bus.get_json("units/e1/u1/unit.json") == {"status": "ok", "trial": 1}

    src_file = tmp_path / "src.bin"
    src_file.write_bytes(b"\x00\x01\x02hello")
    bus.put_file("bundle.tar.gz", src_file)
    dst_file = tmp_path / "out" / "bundle.tar.gz"
    assert bus.get_file("bundle.tar.gz", dst_file) is True
    assert dst_file.read_bytes() == b"\x00\x01\x02hello"
    assert bus.get_file("nope.tar.gz", dst_file) is False

    assert bus.list() == ["bundle.tar.gz", "lock.txt", "units/e1/u1/unit.json"]
    assert bus.list("units/e1/") == ["units/e1/u1/unit.json"]

    bus.delete("lock.txt")
    assert not bus.exists("lock.txt")

    def _delayed_put() -> None:
        time.sleep(0.08)
        bus.put_json("status/ready.json", {"ready": True})

    t = threading.Thread(target=_delayed_put, daemon=True)
    t.start()
    assert bus.wait_json("status/ready.json", timeout_s=2.0, poll_s=0.02) == {"ready": True}
    t.join()

    with pytest.raises(BusTimeout):
        bus.wait_json("status/never.json", timeout_s=0.05, poll_s=0.01)

    for bad_key in ("", "/abs", "../escape", "a//b", "trailing/"):
        with pytest.raises(BusError):
            bus.put_bytes(bad_key, b"x")


class _FakeGcsState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.objects: dict[str, bytes] = {}
        self.valid_token = "token-1"
        self.inject_503 = 0
        self.metadata_calls = 0


def _make_handler(state: _FakeGcsState) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {state.valid_token}":
                self._send(401, b'{"error": "unauthorized"}')
                return False
            return True

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/upload/storage/v1/b/test-bucket/o":
                if not self._check_auth():
                    return
                with state.lock:
                    if state.inject_503 > 0:
                        state.inject_503 -= 1
                        self._send(503, b"unavailable")
                        return
                length = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(length)
                qs = urllib.parse.parse_qs(parsed.query)
                name = qs["name"][0]
                if_gen_zero = qs.get("ifGenerationMatch", [None])[0] == "0"
                with state.lock:
                    if if_gen_zero and name in state.objects:
                        self._send(412, b'{"error": "precondition failed"}')
                        return
                    state.objects[name] = data
                self._send(200, json.dumps({"name": name, "size": len(data)}).encode("utf-8"))
                return
            self._send(404, b"not found")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/metadata/token":
                if self.headers.get("Metadata-Flavor") != "Google":
                    self._send(403, b"missing Metadata-Flavor")
                    return
                with state.lock:
                    state.metadata_calls += 1
                    tok = state.valid_token
                self._send(200, json.dumps({"access_token": tok, "expires_in": 3600}).encode("utf-8"))
                return

            if not self._check_auth():
                return

            prefix_path = "/storage/v1/b/test-bucket/o"
            if parsed.path == prefix_path:
                qs = urllib.parse.parse_qs(parsed.query)
                pref = qs.get("prefix", [""])[0]
                page_tok = qs.get("pageToken", [None])[0]
                with state.lock:
                    matching = sorted(k for k in state.objects if k.startswith(pref))
                start = int(page_tok) if page_tok else 0
                page_size = 2
                chunk = matching[start : start + page_size]
                body: dict[str, Any] = {"items": [{"name": k} for k in chunk]}
                if start + page_size < len(matching):
                    body["nextPageToken"] = str(start + page_size)
                self._send(200, json.dumps(body).encode("utf-8"))
                return

            if parsed.path.startswith(prefix_path + "/"):
                obj_name = urllib.parse.unquote(parsed.path[len(prefix_path) + 1 :])
                qs = urllib.parse.parse_qs(parsed.query)
                with state.lock:
                    data = state.objects.get(obj_name)
                if data is None:
                    self._send(404, b'{"error": "not found"}')
                    return
                if qs.get("alt", [""])[0] == "media":
                    self._send(200, data, ctype="application/octet-stream")
                else:
                    self._send(200, json.dumps({"name": obj_name, "size": len(data)}).encode("utf-8"))
                return

            self._send(404, b"not found")

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._check_auth():
                return
            prefix_path = "/storage/v1/b/test-bucket/o/"
            if parsed.path.startswith(prefix_path):
                obj_name = urllib.parse.unquote(parsed.path[len(prefix_path) :])
                with state.lock:
                    existed = obj_name in state.objects
                    state.objects.pop(obj_name, None)
                self._send(204 if existed else 404, b"")
                return
            self._send(404, b"")

    return Handler


def test_gcs_bus_and_token_providers_against_fake_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _FakeGcsState()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        meta_provider = metadata_token_provider(url=f"{base_url}/metadata/token")
        assert meta_provider() == "token-1"
        assert meta_provider() == "token-1"  # cached
        assert state.metadata_calls == 1

        monkeypatch.setenv("PERFBENCH_GCS_API_URL", base_url)
        bus = open_bus("gs://test-bucket/runs/r1", token_provider=meta_provider)
        assert isinstance(bus, GcsBus)

        # Retry on transient 503
        state.inject_503 = 1
        assert bus.put_bytes("a.txt", b"hello", if_absent=True) is True
        assert bus.put_bytes("a.txt", b"world", if_absent=True) is False
        assert bus.get_bytes("a.txt") == b"hello"
        assert bus.exists("a.txt") is True
        assert bus.exists("missing.txt") is False

        # Pagination test (>2 items with page_size=2 in fake server)
        bus.put_json("b/1.json", {"v": 1})
        bus.put_json("b/2.json", {"v": 2})
        bus.put_json("b/3.json", {"v": 3})
        assert bus.list() == ["a.txt", "b/1.json", "b/2.json", "b/3.json"]
        assert bus.list("b/") == ["b/1.json", "b/2.json", "b/3.json"]

        # Token refresh on 401
        state.valid_token = "token-2"
        assert bus.get_json("b/2.json") == {"v": 2}
        assert state.metadata_calls == 2

        # File upload/download
        src = tmp_path / "up.bin"
        src.write_bytes(b"payload-bytes")
        bus.put_file("bundle.tar.gz", src)
        dst = tmp_path / "dl.bin"
        assert bus.get_file("bundle.tar.gz", dst) is True
        assert dst.read_bytes() == b"payload-bytes"

        # Delete & idempotent delete
        bus.delete("a.txt")
        bus.delete("a.txt")
        assert bus.get_bytes("a.txt") is None

        # wait_json timeout
        with pytest.raises(BusTimeout):
            bus.wait_json("status/missing.json", timeout_s=0.05, poll_s=0.01)
    finally:
        server.shutdown()
        server.server_close()


def test_gcloud_token_provider(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    fake_gcloud = tmp_path / "gcloud"
    count_file = tmp_path / "calls.txt"
    fake_gcloud.write_text(
        f"#!/usr/bin/env bash\n"
        f"n=$(( $(wc -l < {count_file} 2>/dev/null || echo 0) + 1 ))\n"
        f"echo \"$*\" >> {count_file}\n"
        f"if [[ \"$*\" == \"auth application-default print-access-token\" ]]; then\n"
        f"  echo \"fake-adc-token-$n\"\n"
        f"  exit 0\n"
        f"fi\n"
        f"exit 1\n",
        encoding="utf-8",
    )
    os.chmod(fake_gcloud, 0o755)

    with caplog.at_level("DEBUG"):
        provider = gcloud_token_provider(gcloud_bin=str(fake_gcloud), cache_ttl_s=60.0)
        assert provider() == "fake-adc-token-1"
        assert provider() == "fake-adc-token-1"
        assert count_file.read_text(encoding="utf-8").splitlines() == [
            "auth application-default print-access-token"
        ]

        # Refresh via invalidate fetches a new ADC token
        provider.invalidate()
        assert provider() == "fake-adc-token-2"
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 2
        assert "fake-adc-token" not in caplog.text

    # Non-zero exit raises BusError with ADC login hint
    failing_gcloud = tmp_path / "fail-gcloud"
    failing_gcloud.write_text("#!/usr/bin/env bash\necho 'no ADC' >&2\nexit 1\n", encoding="utf-8")
    os.chmod(failing_gcloud, 0o755)
    with pytest.raises(BusError, match="no ADC") as excinfo:
        gcloud_token_provider(gcloud_bin=str(failing_gcloud))()
    assert "gcloud auth application-default login" in (excinfo.value.hint or "")

    bad_provider = gcloud_token_provider(gcloud_bin=str(tmp_path / "missing-gcloud"))
    with pytest.raises(BusError):
        bad_provider()
