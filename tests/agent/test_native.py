"""Tests for `execution: native` under `systemd-run` (contract 7.5)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid

import pytest

from helpers.agent.native import (
    NativeBuildResult,
    NativeHandle,
    NativeInspect,
    NativeStopResult,
    alloc_free_port,
    build_native,
    inspect_native,
    start_native_unit,
    stop_native_unit,
)
from helpers.agent.loadgen import LoadgenConfig, run_loadgen
from helpers.agent.sut import SutConfig, run_sut
from helpers.common.proc import CmdResult
from tests.agent.fakes import FakeRuntime, FileBus, make_fake_services, make_test_job


def test_build_native_runs_build_sh_and_hashes_context(tmp_path: Path) -> None:
    ctx = tmp_path / "native_cand"
    ctx.mkdir()
    (ctx / "build.sh").write_text("#!/usr/bin/env bash\necho built > artifact.txt\n", encoding="utf-8")
    (ctx / "run.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    res = build_native(ctx, candidate="rust-actix")
    assert res.image.startswith("native:rust-actix:")
    assert (ctx / "artifact.txt").read_text(encoding="utf-8").strip() == "built"
    assert res.image_size_bytes > 0
    assert res.build_seconds >= 0.0


def test_start_inspect_stop_native_unit_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = tmp_path / "native_cand"
    ctx.mkdir()
    (ctx / "run.sh").write_text("#!/usr/bin/env bash\nsleep 1\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        calls.append(args)
        if args[0] == "systemctl" and "show" in args:
            return CmdResult(
                args=args,
                returncode=0,
                stdout="MainPID=4321\nActiveState=active\nSubState=running\nResult=success\nExecMainStatus=0\nNRestarts=0\n",
                stderr="",
                duration_s=0.01,
            )
        return CmdResult(args=args, returncode=0, stdout="", stderr="", duration_s=0.01)

    monkeypatch.setattr("helpers.agent.native.proc_run", fake_proc_run)
    monkeypatch.setattr("helpers.agent.native.cgroup_for_pid", lambda pid: "/user.slice/perfbench-test.service")
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    handle = start_native_unit(
        ctx,
        run_id="20261204-010000-nat1234",
        name="sut-e1-u1",
        port=45678,
        work_dir=tmp_path / "work",
        env={"WORKERS": "4"},
        cpus=4,
        memory_mb=8192,
        nofile=1048576,
    )
    assert handle.pid == 4321
    assert handle.cgroup_path == "/user.slice/perfbench-test.service"
    assert handle.port == 45678

    sd_cmd = next(c for c in calls if c[0] == "systemd-run")
    assert "--unit=perfbench-20261204-010000-nat1234-sut-e1-u1.service" in sd_cmd
    assert "CPUQuota=400%" in sd_cmd
    assert "MemoryMax=8192M" in sd_cmd
    assert "LimitNOFILE=1048576" in sd_cmd
    assert "PORT=45678" in sd_cmd
    assert "WORKERS=4" in sd_cmd

    handle.log_path.write_text("line1\nline2\n", encoding="utf-8")
    stop_res = stop_native_unit(handle)
    assert stop_res.exit_code == 0
    assert stop_res.oom_killed is False
    assert stop_res.log_tail == "line1\nline2"
    assert any(c[0] == "systemctl" and "stop" in c for c in calls)
    assert any(c[0] == "systemctl" and "reset-failed" in c for c in calls)


def test_sut_and_loadgen_native_state_machine_on_filebus(tmp_path: Path) -> None:
    ctx = tmp_path / "native_cand"
    ctx.mkdir()
    (ctx / "build.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (ctx / "run.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    bus = FileBus(tmp_path / "bus")
    job = make_test_job(ctx, trials=1, provider="local", candidates=["cand-a", "cand-b"])
    job["sut"]["execution"] = "native"
    for c in job["candidates"]:
        c["build"] = {"context": str(ctx), "dockerfile": None, "build_script": "build.sh", "run_script": "run.sh"}
    job["scenarios"][0]["idle_sample_s"] = 0.01
    job["scenarios"][0]["cooldown_s"] = 0.01
    bus.put_json("job.json", job)
    bus.put_json("control/epoch.json", {"epoch": 1, "reason": "initial", "at": "2026-12-04T00:00:00Z"})

    built_cands: list[str] = []
    started_units: list[tuple[str, int]] = []
    stopped_units: list[str] = []
    servers: dict[str, ThreadingHTTPServer] = {}

    def fake_build_native(context_dir: Path, *, candidate: str, **kw) -> NativeBuildResult:
        built_cands.append(candidate)
        return NativeBuildResult(image=f"native:{candidate}:abcdef012345", image_size_bytes=4096, build_seconds=0.01)

    def fake_start_native(context_dir: Path, *, run_id: str, name: str, port: int, work_dir: Path, **kw) -> NativeHandle:
        assert port != 8080  # published mode allocates a free ephemeral port

        class H(BaseHTTPRequestHandler):
            def do_GET(self_h):
                body = b"Hello, world!"
                self_h.send_response(200)
                self_h.send_header("Content-Type", "text/plain")
                self_h.send_header("Content-Length", str(len(body)))
                self_h.end_headers()
                self_h.wfile.write(body)

            def log_message(self_h, *a):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        unit_name = f"perfbench-{run_id}-{name}.service"
        servers[unit_name] = srv
        started_units.append((unit_name, port))
        return NativeHandle(
            unit_name=unit_name,
            pid=5555,
            cgroup_path=f"/user.slice/{unit_name}",
            port=port,
            log_path=work_dir / f"{unit_name}.log",
        )

    def fake_inspect_native(unit_name: str, **kw) -> NativeInspect:
        return NativeInspect(running=unit_name in servers, pid=5555, exit_code=0, oom_killed=False, restarts=0, result="success")

    def fake_stop_native(handle: NativeHandle, **kw) -> NativeStopResult:
        srv = servers.pop(handle.unit_name, None)
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        stopped_units.append(handle.unit_name)
        return NativeStopResult(exit_code=0, oom_killed=False, restarts=0, log_tail="native ok\n")

    svc = make_fake_services(bus)
    svc.build_native = fake_build_native
    svc.start_native_unit = fake_start_native
    svc.inspect_native = fake_inspect_native
    svc.stop_native_unit = fake_stop_native
    svc.alloc_free_port = alloc_free_port

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sut = pool.submit(
            run_sut, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "sut_work",
            bundle_root=tmp_path, runtime=FakeRuntime(job["run_id"]), services=svc,
            config=SutConfig(idle_poll_s=0.01, running_poll_s=0.02, readiness_poll_s=0.005),
        )
        f_lg = pool.submit(
            run_loadgen, bus, job=job, epoch_doc={"epoch": 1}, work_dir=tmp_path / "lg_work",
            runtime=FakeRuntime(job["run_id"]), services=svc,
            config=LoadgenConfig(poll_s=0.01, scrape_settle_s=0.01, ready_timeout_s=5.0, ack_timeout_s=5.0),
        )
        assert f_sut.result(timeout=15) == 0
        assert f_lg.result(timeout=15) == 0

    assert built_cands == ["cand-a", "cand-b"]
    assert len(started_units) == 2
    assert len(stopped_units) == 2
    assert bus.exists("status/complete.json")
    u1 = bus.get_json("units/e1/t1-plaintext-cand-a/unit.json")
    assert u1["start"]["cgroup"].startswith("/user.slice/")
    assert u1["stop"]["log_tail"] == "native ok\n"


def test_real_systemd_run_user_native_unit(tmp_path: Path) -> None:
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        pytest.skip("systemd-run not installed")
    probe = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip("systemd --user session unavailable in this environment")

    ctx = tmp_path / "native_real"
    ctx.mkdir()
    (ctx / "build.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ready > built.flag\n", encoding="utf-8")
    (ctx / "run.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\nexec python3 -c '"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "import os, signal\n"
        "class H(BaseHTTPRequestHandler):\n"
        "  def do_GET(self):\n"
        "    self.send_response(200); self.send_header(\"Content-Length\",\"2\"); self.end_headers(); self.wfile.write(b\"ok\")\n"
        "  def log_message(self, *a): return\n"
        "signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(SystemExit(0)))\n"
        "HTTPServer((\"127.0.0.1\", int(os.environ[\"PORT\"])), H).serve_forever()'\n",
        encoding="utf-8",
    )

    uid = uuid.uuid4().hex[:7]
    run_id = f"20261204-020000-{uid}"
    port = alloc_free_port()
    build_res = build_native(ctx, candidate="pynative")
    assert build_res.image.startswith("native:pynative:")

    handle = start_native_unit(
        ctx,
        run_id=run_id,
        name="real-unit",
        port=port,
        work_dir=tmp_path / "work",
        cpus=1,
        memory_mb=128,
        nofile=1048576,
    )
    try:
        assert handle.pid > 0
        assert handle.cgroup_path is not None
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.0) as resp:
                    if resp.status == 200:
                        assert resp.read() == b"ok"
                        break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.fail("native systemd-run server never became ready")
        info = inspect_native(handle.unit_name)
        assert info.running is True
    finally:
        stop_res = stop_native_unit(handle)
        assert stop_res.exit_code == 0
