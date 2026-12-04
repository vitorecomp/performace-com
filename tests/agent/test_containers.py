"""Unit and podman tests for `helpers.agent.containers`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import urllib.request
import uuid

import pytest

from helpers.common.proc import CmdResult
from helpers.agent.containers import (
    ContainerError,
    ContainerRuntime,
    cgroup_for_pid,
    context_hash,
    detect_runtime,
    effective_nofile,
)


def test_detect_runtime_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "my-runtime"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PERFBENCH_CONTAINER_RUNTIME", str(fake_bin))
    assert detect_runtime() == str(fake_bin)


def test_detect_runtime_prefers_docker_then_podman(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERFBENCH_CONTAINER_RUNTIME", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("docker", "podman") else None)
    assert detect_runtime() == "/usr/bin/docker"

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    assert detect_runtime() == "/usr/bin/podman"


def test_context_hash_deterministic_and_ignores_git_pycache(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    h1 = context_hash(tmp_path)

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
    assert context_hash(tmp_path) == h1

    (tmp_path / "src" / "main.py").write_text("print('bye')\n", encoding="utf-8")
    assert context_hash(tmp_path) != h1


def test_cgroup_for_pid_v2_and_v1_and_errors(tmp_path: Path) -> None:
    p1 = tmp_path / "1234"
    p1.mkdir()
    (p1 / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/libpod-abc.scope/container\n",
        encoding="utf-8",
    )
    assert cgroup_for_pid(1234, proc_root=tmp_path) == "/user.slice/user-1000.slice/libpod-abc.scope/container"

    p2 = tmp_path / "5678"
    p2.mkdir()
    (p2 / "cgroup").write_text(
        "2:memory:/docker/xyz\n1:cpu,cpuacct:/docker/xyz\n",
        encoding="utf-8",
    )
    assert cgroup_for_pid(5678, proc_root=tmp_path) == "/docker/xyz"

    with pytest.raises(ContainerError):
        cgroup_for_pid(0, proc_root=tmp_path)
    with pytest.raises(ContainerError):
        cgroup_for_pid(999999, proc_root=tmp_path)


def test_effective_nofile_caps_for_non_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(resource, "getrlimit", lambda _: (1024, 131072))
    assert effective_nofile(1048576) == 131072
    assert effective_nofile(65536) == 65536

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert effective_nofile(1048576) == 1048576


def test_build_run_labels_and_limits_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM alpine:3.20\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        calls.append(args)
        if args[1:3] == ["image", "inspect"]:
            return CmdResult(args=args, returncode=0, stdout=json.dumps([{"Size": 4096}]), stderr="", duration_s=0.01)
        if args[1] == "inspect":
            return CmdResult(
                args=args,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": "cid123",
                            "Name": "/perfbench-20261204-010000-abc1234-sut",
                            "State": {"Running": True, "Pid": 42, "ExitCode": 0, "OOMKilled": False},
                            "RestartCount": 0,
                            "Config": {"Labels": {"perfbench": "true", "perfbench.run": "20261204-010000-abc1234"}},
                            "NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "45123"}]}},
                        }
                    ]
                ),
                stderr="",
                duration_s=0.01,
            )
        return CmdResult(args=args, returncode=0, stdout="cid123\n", stderr="", duration_s=0.01)

    monkeypatch.setattr("helpers.agent.containers.proc_run", fake_proc_run)
    monkeypatch.setattr("helpers.agent.containers.cgroup_for_pid", lambda pid: "/fake/cg")
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    rt = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman")
    build_res = rt.build(ctx, slug="rust-vs-zig", name="rust-actix")
    expected_tag = f"perfbench-rust-vs-zig-rust-actix:{context_hash(ctx)[:12]}"
    assert build_res.image == expected_tag
    assert build_res.image_size_bytes == 4096
    build_cmd = calls[0]
    assert "--label" in build_cmd
    assert "perfbench=true" in build_cmd
    assert "perfbench.run=20261204-010000-abc1234" in build_cmd

    handle = rt.run_detached(
        expected_tag,
        name="sut",
        cpus=4,
        memory_mb=8192,
        nofile=1048576,
        network="published",
        publish={8080: 0},
        labels={"perfbench.run": "evil-override"},
    )
    run_cmd = calls[2]
    assert "--cpus" in run_cmd and "4" in run_cmd
    assert "--memory" in run_cmd and "8192m" in run_cmd
    assert "--ulimit" in run_cmd and "nofile=1048576:1048576" in run_cmd
    assert "127.0.0.1::8080" in run_cmd
    assert "perfbench.run=20261204-010000-abc1234" in run_cmd
    assert "perfbench.run=evil-override" not in run_cmd
    assert handle.ports == {8080: 45123}
    assert handle.cgroup_path == "/fake/cg"


def test_ownership_guard_refuses_foreign_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        calls.append(args)
        if args[1] == "inspect":
            return CmdResult(
                args=args,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": "foreign1",
                            "Name": "/foreign_app_db",
                            "State": {"Running": True, "Pid": 99, "ExitCode": 0, "OOMKilled": False},
                            "RestartCount": 0,
                            "Config": {"Labels": {"perfbench": "true", "perfbench.run": "other-run"}},
                            "NetworkSettings": {"Ports": {}},
                        }
                    ]
                ),
                stderr="",
                duration_s=0.01,
            )
        if args[1] == "ps":
            return CmdResult(args=args, returncode=0, stdout="foreign1\n", stderr="", duration_s=0.01)
        if args[1:3] == ["network", "ls"]:
            return CmdResult(args=args, returncode=0, stdout="", stderr="", duration_s=0.01)
        raise AssertionError(f"Forbidden command executed on foreign container: {args}")

    monkeypatch.setattr("helpers.agent.containers.proc_run", fake_proc_run)
    rt = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman")

    with pytest.raises(ContainerError, match="Refusing to stop/remove"):
        rt.stop_and_remove("foreign_app_db")
    with pytest.raises(ContainerError, match="Refusing to stop/remove"):
        rt.log_tail("foreign_app_db")
    assert rt.cleanup_run() == []
    assert not any(c[1] in ("stop", "rm") or c[1:3] == ["network", "rm"] for c in calls)


def test_role_scoped_cleanup_does_not_touch_other_role_same_run(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[str] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        if args[1] == "ps":
            return CmdResult(args=args, returncode=0, stdout="cid-sut\ncid-lg\n", stderr="", duration_s=0.01)
        if args[1] == "inspect":
            target = args[2]
            role = "sut" if target == "cid-sut" else "loadgen"
            return CmdResult(
                args=args,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": target,
                            "Name": f"/perfbench-20261204-010000-abc1234-{role}",
                            "State": {"Running": False, "Pid": 0, "ExitCode": 0, "OOMKilled": False},
                            "RestartCount": 0,
                            "Config": {"Labels": {"perfbench": "true", "perfbench.run": "20261204-010000-abc1234", "perfbench.role": role}},
                            "NetworkSettings": {"Ports": {}},
                        }
                    ]
                ),
                stderr="",
                duration_s=0.01,
            )
        if args[1] == "rm":
            removed.append(args[3])
        return CmdResult(args=args, returncode=0, stdout="", stderr="", duration_s=0.01)

    monkeypatch.setattr("helpers.agent.containers.proc_run", fake_proc_run)
    rt_sut = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman", role="sut")
    assert rt_sut.cleanup_run() == ["perfbench-20261204-010000-abc1234-sut"]
    assert removed == ["cid-sut"]

    removed.clear()
    rt_all = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman")
    assert rt_all.cleanup_run() == [
        "perfbench-20261204-010000-abc1234-sut",
        "perfbench-20261204-010000-abc1234-loadgen",
    ]
    assert removed == ["cid-sut", "cid-lg"]


def test_exec_and_own_network_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        calls.append(args)
        if args[1:3] == ["network", "inspect"]:
            if any(c[1:3] == ["network", "create"] for c in calls):
                return CmdResult(
                    args=args,
                    returncode=0,
                    stdout=json.dumps([{"name": "perfbench-20261204-010000-abc1234-net", "labels": {"perfbench": "true", "perfbench.run": "20261204-010000-abc1234"}}]),
                    stderr="",
                    duration_s=0.01,
                )
            return CmdResult(args=args, returncode=1, stdout="", stderr="no such network", duration_s=0.01)
        if args[1:3] == ["network", "ls"]:
            return CmdResult(args=args, returncode=0, stdout="perfbench-20261204-010000-abc1234-net\n", stderr="", duration_s=0.01)
        if args[1] == "inspect":
            return CmdResult(
                args=args,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": "dep1",
                            "Name": "/perfbench-20261204-010000-abc1234-dep",
                            "State": {"Running": True, "Pid": 88, "ExitCode": 0, "OOMKilled": False},
                            "RestartCount": 0,
                            "Config": {"Labels": {"perfbench": "true", "perfbench.run": "20261204-010000-abc1234", "perfbench.role": "dependency"}},
                            "NetworkSettings": {"Ports": {}},
                        }
                    ]
                ),
                stderr="",
                duration_s=0.01,
            )
        if args[1] == "exec":
            return CmdResult(args=args, returncode=0, stdout="reset ok\n", stderr="", duration_s=0.01)
        return CmdResult(args=args, returncode=0, stdout="", stderr="", duration_s=0.01)

    monkeypatch.setattr("helpers.agent.containers.proc_run", fake_proc_run)
    rt = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman", role="dependency")
    net_name = rt.ensure_network("net")
    assert net_name == "perfbench-20261204-010000-abc1234-net"
    res = rt.exec("dep1", ["sh", "-c", "echo reset ok"])
    assert res.exit_code == 0 and "reset ok" in res.stdout
    assert rt.remove_own_networks() == [net_name]
    assert any(c[1:3] == ["network", "rm"] and c[3] == net_name for c in calls)


def test_run_foreground_timeout_cleans_up_container(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_proc_run(cmd, **kwargs):
        args = [str(c) for c in cmd]
        calls.append(args)
        if args[1] == "run":
            return CmdResult(args=args, returncode=-1, stdout="", stderr="", duration_s=5.0, timed_out=True)
        if args[1] == "inspect":
            return CmdResult(
                args=args,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": "fg1",
                            "Name": "/perfbench-20261204-010000-abc1234-driver",
                            "State": {"Running": True, "Pid": 55, "ExitCode": 0, "OOMKilled": False},
                            "RestartCount": 0,
                            "Config": {"Labels": {"perfbench": "true", "perfbench.run": "20261204-010000-abc1234"}},
                            "NetworkSettings": {"Ports": {}},
                        }
                    ]
                ),
                stderr="",
                duration_s=0.01,
            )
        return CmdResult(args=args, returncode=0, stdout="", stderr="", duration_s=0.01)

    monkeypatch.setattr("helpers.agent.containers.proc_run", fake_proc_run)
    rt = ContainerRuntime("20261204-010000-abc1234", binary="/usr/bin/podman")
    with pytest.raises(ContainerError, match="timed out"):
        rt.run_foreground("img:1", name="driver", timeout_s=5.0)
    assert any(c[1] == "stop" for c in calls)
    assert any(c[1] == "rm" for c in calls)


@pytest.mark.container
def test_podman_real_ownership_cgroup_and_fixture_build() -> None:
    podman = shutil.which("podman")
    if not podman:
        pytest.skip("podman not installed")

    uid = uuid.uuid4().hex[:7]
    uid2 = uuid.uuid4().hex[:7]
    own_run = f"20261204-010000-{uid}"
    other_run = f"20261204-010000-{uid2}"
    rt_own = ContainerRuntime(own_run, binary=podman)
    rt_other = ContainerRuntime(other_run, binary=podman)

    fixture_dir = Path(__file__).resolve().parent / "fixture_sut"
    slug = f"fixture-{uid}"
    build_res = rt_own.build(fixture_dir, slug=slug, name="pyhttp")
    assert build_res.image.startswith(f"perfbench-{slug}-pyhttp:")
    assert build_res.image_size_bytes > 0

    foreign_handle = None
    own_handle = None
    try:
        foreign_handle = rt_other.run_detached(
            "docker.io/library/alpine:3.20",
            name="foreign",
            command=["sleep", "30"],
        )
        own_handle = rt_own.run_detached(
            build_res.image,
            name="sut",
            cpus=1,
            memory_mb=128,
            nofile=1048576,
            network="published",
            publish={8080: 0},
        )
        assert own_handle.pid > 0
        assert own_handle.cgroup_path is not None
        assert 8080 in own_handle.ports
        host_port = own_handle.ports[8080]
        assert host_port != 8080

        # Wait briefly for Python HTTP server inside container
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{host_port}/hello", timeout=1.0) as resp:
                    if resp.status == 200:
                        assert resp.read() == b"Hello, world!"
                        break
            except Exception:
                import time

                time.sleep(0.05)
        else:
            pytest.fail("Fixture container never became ready on published port")

        with pytest.raises(ContainerError):
            rt_own.stop_and_remove(foreign_handle.name)

        cleaned = rt_own.cleanup_run()
        assert own_handle.name in cleaned
        assert foreign_handle.name not in cleaned

        # Foreign container must still be running!
        assert rt_other.inspect(foreign_handle.container_id).running is True
    finally:
        rt_own.cleanup_run()
        if foreign_handle is not None:
            rt_other.stop_and_remove(foreign_handle.container_id, timeout_s=1, ignore_missing=True)
        # Clean test fixture image only if desired, leave cached base layers untouched
        subprocess.run([podman, "rmi", "-f", build_res.image], check=False, capture_output=True)
