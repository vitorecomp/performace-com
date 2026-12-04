"""Tests for bundle, LocalProvider isolation/cleanup, lifecycle destroy guarantees, signals, and gates."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from helpers.common.errors import BenchError
from helpers.common.jsonio import read_json
from helpers.runner import cli
from helpers.runner.bundle import build_bundle, unpack_bundle, verify_smoke_record, write_smoke_record
from helpers.runner.lifecycle import RunOptions, execute_run, format_gcp_confirmation
from helpers.runner.local import LocalProvider
from helpers.runner.provider import (
    DestroyRequest,
    DestroyResult,
    DiagnosticsRequest,
    HostInstance,
    LeftoverResource,
    PreflightRequest,
    PreflightResult,
    ProvisionRequest,
    ProvisionResult,
    SuperviseRequest,
    SuperviseResult,
)


def _init_mini_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / ".gitignore").write_text(".bench_work/\n_site/\n.env\n__pycache__/\n", encoding="utf-8")

    assert cli.main(["new", "demo-http"], repo_root=root) == 0
    (root / "helpers" / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
    (root / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    for sub in ("common", "agent", "telemetry", "load", "infra", "runner"):
        p = root / "helpers" / sub
        p.mkdir(parents=True, exist_ok=True)
        (p / "__init__.py").write_text("", encoding="utf-8")
    (root / "helpers" / "infra" / "secret_tf.tf").write_text("# excluded from bundle\n", encoding="utf-8")
    (root / "helpers" / "telemetry" / "images.json").write_text('{"node_exporter":"x@sha256:' + ("a" * 64) + '"}\n', encoding="utf-8")
    (root / "helpers" / "agent" / "__main__.py").write_text(
        "\n".join(
            [
                "import argparse, json, sys",
                "from pathlib import Path",
                "from helpers.common.bus import open_bus",
                "p = argparse.ArgumentParser()",
                "p.add_argument('role')",
                "p.add_argument('--bus')",
                "p.add_argument('--work-dir')",
                "a = p.parse_args()",
                "bus = open_bus(a.bus)",
                "bus.put_json(f'probe/{a.role}.json', {'cwd': str(Path.cwd()), 'file': str(Path(__file__).resolve())})",
                "if a.role == 'loadgen':",
                "    bus.put_json('trials/t1.json', {'trial': 1, 'epoch': 1, 'sut_instance_id': 'local-sut', 'units': ['t1-plaintext-cand-a', 't1-plaintext-cand-b']})",
                "    for c in ('cand-a', 'cand-b'):",
                "        bus.put_json(f'units/e1/t1-plaintext-{c}/unit.json', {'unit_id': f't1-plaintext-{c}', 'trial': 1, 'scenario': 'plaintext', 'candidate': c})",
                "    bus.put_json('status/complete.json', {'ok': True})",
            ]
        ),
        encoding="utf-8",
    )
    # Copy real helpers/common into mini repo so agent subprocess can import helpers.common.bus
    real_root = Path(__file__).resolve().parents[2]
    for f in (real_root / "helpers" / "common").glob("*.py"):
        (root / "helpers" / "common" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")

    # Add dummy results dir under benchmark to verify exclusion from bundle
    rdir = root / "benchmarks" / "demo-http" / "results" / "old-run"
    rdir.mkdir(parents=True)
    (rdir / "summary.json").write_text("{}", encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


def test_bundle_excludes_infra_and_results_and_runs_agents_from_temp_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)

    bundle_path, digest = build_bundle(repo, "demo-http", tmp_path / "bundle.tar.gz")
    assert len(digest) == 64
    with tarfile.open(bundle_path, "r:gz") as tar:
        names = tar.getnames()
    assert "helpers/agent/__main__.py" in names
    assert "helpers/telemetry/images.json" in names
    assert "benchmarks/demo-http/benchmark.yaml" in names
    assert not any(n.startswith("helpers/infra") for n in names)
    assert not any(n.startswith("benchmarks/demo-http/results") for n in names)

    # Path traversal guard on unpack
    bad_tar = tmp_path / "bad.tar.gz"
    evil = tmp_path / "evil.txt"
    evil.write_text("x", encoding="utf-8")
    with tarfile.open(bad_tar, "w:gz") as tar:
        tar.add(evil, arcname="../escape.txt")
    with pytest.raises(BenchError):
        unpack_bundle(bad_tar, tmp_path / "dest")

    # LocalProvider runs agents strictly from unpacked bundle, never checkout, and writes to .bench_work/.../out/
    fake_rt = tmp_path / "fake-podman"
    fake_rt.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    os.chmod(fake_rt, 0o755)
    monkeypatch.setenv("PERFBENCH_CONTAINER_RUNTIME", str(fake_rt))

    def _fake_build_unit(unit_meta: dict, *args: object, **kwargs: object) -> dict:
        return {
            "unit_id": unit_meta["unit_id"],
            "trial": unit_meta["trial"],
            "scenario": unit_meta["scenario"],
            "candidate": unit_meta["candidate"],
            "series": {"t": [0.0], "stage": [1], "clients": [8], "rps": [100.0], "error_rate": [0.0], "latency_ms": {"p50": [1.0], "p90": [1.0], "p95": [1.0], "p99": [1.0], "p999": [1.0]}, "sut_cpu_pct": {"total": [10.0], "user": [8.0], "system": [2.0], "softirq": [0.0]}, "sut_container_cpu_pct": [9.0], "sut_mem_mb": {"working_set": [10.0], "rss": [8.0]}, "sut_net_mbps": {"rx": [0.1], "tx": [0.1]}, "loadgen_cpu_pct": [5.0]},
            "stages": [{"stage": 1, "rps": 100.0}],
            "kpis": {"max_rps_within_slo": 100.0, "peak_rps": 100.0, "slo_stage": 1, "peak_stage": 1, "latency_ms_at_slo": {"p50": 1.0}, "latency_ms_at_peak": {"p50": 1.0}, "error_rate": 0.0, "requests_total": 100, "errors_total": 0, "cpu_pct_at_slo": 10.0, "cpu_pct_at_peak": 10.0, "cpu_pct_max": 10.0, "mem_mb_idle": 5.0, "mem_mb_at_slo": 10.0, "mem_mb_max": 10.0, "rps_per_vcpu": 25.0, "startup_ms": 5.0},
            "validity": {"ok": True, "warnings": [], "saturated": True, "loadgen_cpu_pct_max": 5.0, "throttled_s": 0.0, "telemetry_complete": True, "conformance_passed": True, "sut_restarts": 0, "oom_killed": False},
        }

    # Patch collect_from_bus lightly by populating driver files via a tiny wrapper provider?
    # Better: make fake agent write the driver & host_raw files too!
    (repo / "helpers" / "agent" / "__main__.py").write_text(
        "\n".join(
            [
                "import argparse",
                "from pathlib import Path",
                "from helpers.common.bus import open_bus",
                "p = argparse.ArgumentParser()",
                "p.add_argument('role')",
                "p.add_argument('--bus')",
                "p.add_argument('--work-dir')",
                "a = p.parse_args()",
                "bus = open_bus(a.bus)",
                "job = bus.wait_json('job.json', timeout_s=10, poll_s=0.1)",
                "assert job['network']['mode'] == 'published'",
                "bus.put_json(f'probe/{a.role}.json', {'cwd': str(Path.cwd()), 'file': str(Path(__file__).resolve())})",
                "if a.role == 'loadgen':",
                "    bus.put_json('hosts/e1/sut.json', {'vcpus': 4})",
                "    for c in ('cand-a', 'cand-b'):",
                "        pref = f'units/e1/t1-plaintext-{c}'",
                "        bus.put_json(f'{pref}/driver/summary.json', {'stages': []})",
                "        bus.put_bytes(f'{pref}/driver/intervals.jsonl', b'')",
                "        bus.put_json(f'{pref}/host_raw.json', {})",
                "        bus.put_json(f'{pref}/unit.json', {'unit_id': f't1-plaintext-{c}', 'trial': 1, 'scenario': 'plaintext', 'candidate': c})",
                "    bus.put_json('trials/t1.json', {'trial': 1, 'epoch': 1, 'sut_instance_id': 'local-sut', 'units': ['t1-plaintext-cand-a', 't1-plaintext-cand-b']})",
                "    bus.put_json('status/complete.json', {'ok': True})",
            ]
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "agent stub"], cwd=repo, check=True, capture_output=True)

    rc = execute_run(repo, RunOptions(slug="demo-http", local=True), build_unit_fn=_fake_build_unit)
    assert rc == 0

    runs = list((repo / ".bench_work" / "runs").iterdir())
    assert len(runs) == 1
    run_dir = runs[0]
    for role in ("sut", "loadgen"):
        probe = read_json(run_dir / "bus" / "probe" / f"{role}.json")
        # Executed from temporary unpacked bundle, NEVER from repo checkout
        assert not Path(probe["cwd"]).is_relative_to(repo)
        assert not Path(probe["file"]).is_relative_to(repo)
        assert "perfbench-bundle-" in probe["cwd"]

    assert (run_dir / "out" / "summary.json").is_file()
    assert (run_dir / "out" / "timeseries.json").is_file()
    assert (run_dir / "out" / "report.md").is_file()
    for chart in ("rps", "latency", "cpu", "memory"):
        assert (run_dir / "out" / "charts" / f"plaintext-{chart}.svg").is_file()
    # Local run MUST NOT register into benchmarks/<slug>/results/<run_id>
    assert not (repo / "benchmarks" / "demo-http" / "results" / run_dir.name).exists()
    # Passing local run writes smoke record
    assert verify_smoke_record(repo, "demo-http")["run_id"] == run_dir.name


def test_local_destroy_removes_only_own_run_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "rt.log"
    fake_rt = tmp_path / "podman"
    fake_rt.write_text(
        "\n".join(
            [
                "#!/usr/bin/env bash",
                f'echo "$@" >> "{log_file}"',
                'if [[ "$1" == "ps" ]]; then',
                '  printf "id-own\\tperfbench-20261204-031500-abc1234-sut\\n"',
                '  printf "id-other-run\\tperfbench-20261204-000000-1111111-sut\\n"',
                '  printf "id-user-live\\tunrelated-service-1\\n"',
                "  exit 0",
                "fi",
                'if [[ "$1" == "inspect" ]]; then',
                '  cat <<JSON',
                '[{"Id":"id-own","Name":"/perfbench-20261204-031500-abc1234-sut","Config":{"Labels":{"perfbench":"true","perfbench.run":"20261204-031500-abc1234"}}}]',
                "JSON",
                "  exit 0",
                "fi",
                "exit 0",
            ]
        ),
        encoding="utf-8",
    )
    os.chmod(fake_rt, 0o755)
    monkeypatch.setenv("PERFBENCH_CONTAINER_RUNTIME", str(fake_rt))

    # Avoid matching id-own on post-check by checking stop/rm calls
    res = LocalProvider().destroy(
        DestroyRequest(repo_root=tmp_path, run_id="20261204-031500-abc1234", work_dir=tmp_path)
    )
    rt_calls = log_file.read_text(encoding="utf-8")
    assert "stop -t 5 id-own" in rt_calls
    assert "rm -f id-own" in rt_calls
    assert "id-other-run" not in rt_calls
    assert "id-user-live" not in rt_calls
    # Since fake ps always returned id-own, post-check detected leftover!
    assert res.ok is False
    assert len(res.leftovers) == 1


class _LifecycleFakeProvider:
    name = "gcp"

    def __init__(
        self,
        *,
        fail_provision: bool = False,
        fail_supervise: bool = False,
        fail_destroy: bool = False,
        leftovers: tuple[LeftoverResource, ...] = (),
        sleep_supervise_s: float = 0.0,
        marker_file: Path | None = None,
    ) -> None:
        self.events: list[str] = []
        self.fail_provision = fail_provision
        self.fail_supervise = fail_supervise
        self.fail_destroy = fail_destroy
        self.leftovers = leftovers
        self.sleep_supervise_s = sleep_supervise_s
        self.marker_file = marker_file

    def preflight(self, req: PreflightRequest) -> PreflightResult:
        self.events.append("preflight")
        return PreflightResult(
            ok=True,
            provider="gcp",
            project=req.project,
            region=req.region,
            zones=("us-central1-a",),
            provisioning=req.provisioning,
            estimated_cost_usd=0.42,
            pricing_snapshot="helpers/infra/pricing/gcp-2026-12-03.json",
        )

    def provision(self, req: ProvisionRequest) -> ProvisionResult:
        self.events.append("provision")
        if self.fail_provision:
            raise BenchError("Quota exceeded mid-provision")
        bus_dir = req.work_dir / "bus"
        bus_dir.mkdir(parents=True, exist_ok=True)
        return ProvisionResult(
            run_id=req.run_id,
            provider="gcp",
            bus_url=bus_dir.as_uri(),
            region="us-central1",
            zone="us-central1-a",
            provisioning=req.preflight.provisioning,
        )

    def supervise(self, req: SuperviseRequest) -> SuperviseResult:
        self.events.append("supervise")
        if self.sleep_supervise_s > 0:
            time.sleep(self.sleep_supervise_s)
        if self.fail_supervise:
            return SuperviseResult(ok=False, status="failed", error="VM exploded")
        return SuperviseResult(ok=True, status="complete")

    def destroy(self, req: DestroyRequest) -> DestroyResult:
        self.events.append("destroy")
        if self.marker_file is not None:
            self.marker_file.write_text("destroyed\n", encoding="utf-8")
        if self.fail_destroy:
            raise RuntimeError("terraform destroy crashed")
        if self.leftovers:
            return DestroyResult(ok=False, leftovers=self.leftovers)
        return DestroyResult(ok=True, destroyed=("vm-1",))


def test_gcp_gates_confirmation_and_destroy_always_runs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)

    # 1. Refuses GCP run without smoke record
    prov = _LifecycleFakeProvider()
    with pytest.raises(BenchError, match="no passing local smoke run"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=prov,
        )
    assert prov.events == []

    # Write smoke record, then modify a helper file -> smoke gate refuses!
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")
    (repo / "helpers" / "agent" / "__main__.py").write_text("# changed\n", encoding="utf-8")
    with pytest.raises(BenchError, match="changed since the last local smoke run"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", allow_dirty=True, yes=True),
            provider_override=prov,
        )

    # Re-commit and re-record smoke; now test confirmation decline BEFORE provision
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "clean"], cwd=repo, check=True, capture_output=True)
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")

    err_buf = io.StringIO()
    with pytest.raises(BenchError, match="cancelled"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=False),
            provider_override=prov,
            stdin=io.StringIO("no\n"),
            stderr=err_buf,
        )
    printed = err_buf.getvalue()
    assert "my-proj" in printed
    assert "us-central1" in printed
    assert "c4-standard-4" in printed
    assert "$0.4200 USD" in printed
    assert "provision" not in prov.events

    # 2. Destroy runs even when provision fails partway through
    p_fail_prov = _LifecycleFakeProvider(fail_provision=True)
    with pytest.raises(BenchError, match="Quota exceeded"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=p_fail_prov,
            stderr=io.StringIO(),
        )
    assert p_fail_prov.events == ["preflight", "provision", "destroy"]

    # 3. Destroy runs even when supervise fails
    p_fail_sup = _LifecycleFakeProvider(fail_supervise=True)
    with pytest.raises(BenchError, match="VM exploded"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=p_fail_sup,
            stderr=io.StringIO(),
        )
    assert p_fail_sup.events == ["preflight", "provision", "supervise", "destroy"]

    # 4. Failed destroy is loud and exits non-zero (even if supervise succeeded or failed)
    p_fail_dest = _LifecycleFakeProvider(fail_supervise=True, fail_destroy=True)
    err_loud = io.StringIO()
    rc_dest = execute_run(
        repo,
        RunOptions(slug="demo-http", project="my-proj", yes=True),
        provider_override=p_fail_dest,
        stderr=err_loud,
    )
    assert rc_dest == 1
    assert "DESTROY FAILED" in err_loud.getvalue()

    # 5. Leftovers found exits 3
    p_left = _LifecycleFakeProvider(
        fail_supervise=True,
        leftovers=(LeftoverResource("vm", "perfbench-123-sut", "us-central1-a"),),
    )
    err_left = io.StringIO()
    rc_left = execute_run(
        repo,
        RunOptions(slug="demo-http", project="my-proj", yes=True),
        provider_override=p_left,
        stderr=err_left,
    )
    assert rc_left == 3
    assert "LEFTOVERS" in err_left.getvalue()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_destroy_always_runs_on_sigint_and_sigterm(tmp_path: Path, sig: signal.Signals) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")

    started_marker = tmp_path / "started.txt"
    destroyed_marker = tmp_path / "destroyed.txt"
    runner_script = tmp_path / "run_sig.py"
    real_root = Path(__file__).resolve().parents[2]
    runner_script.write_text(
        "\n".join(
            [
                f"import sys, time; sys.path.insert(0, {str(real_root)!r})",
                "from pathlib import Path",
                "from helpers.runner.lifecycle import RunOptions, execute_run",
                "from helpers.runner.provider import DestroyResult, PreflightResult, ProvisionResult, SuperviseResult",
                f"STARTED = Path({str(started_marker)!r})",
                f"DESTROYED = Path({str(destroyed_marker)!r})",
                "class SigProvider:",
                "    name = 'gcp'",
                "    def preflight(self, req): return PreflightResult(ok=True, provider='gcp', project=req.project, region=req.region, provisioning=req.provisioning)",
                "    def provision(self, req):",
                "        d = req.work_dir / 'bus'; d.mkdir(parents=True, exist_ok=True)",
                "        return ProvisionResult(run_id=req.run_id, provider='gcp', bus_url=d.as_uri(), region='us-central1')",
                "    def supervise(self, req):",
                "        STARTED.write_text('up', encoding='utf-8')",
                "        time.sleep(30)",
                "        return SuperviseResult(ok=True, status='complete')",
                "    def destroy(self, req):",
                "        DESTROYED.write_text('destroyed', encoding='utf-8')",
                "        return DestroyResult(ok=True)",
                f"rc = execute_run(Path({str(repo)!r}), RunOptions(slug='demo-http', project='p1', yes=True), provider_override=SigProvider())",
                "raise SystemExit(rc)",
            ]
        ),
        encoding="utf-8",
    )

    proc_child = subprocess.Popen([sys.executable, str(runner_script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 10.0
    while not started_marker.is_file():
        assert time.monotonic() < deadline, f"Child failed to start: {proc_child.communicate()}"
        time.sleep(0.05)

    proc_child.send_signal(sig)
    _out, _err = proc_child.communicate(timeout=10.0)
    assert proc_child.returncode != 0
    assert destroyed_marker.read_text(encoding="utf-8") == "destroyed"


@pytest.mark.container
def test_local_destroy_real_podman_only_removes_own_run(tmp_path: Path) -> None:
    import shutil
    import uuid
    from helpers.runner.local import detect_container_runtime

    rt = detect_container_runtime()
    if shutil.which(rt) is None:
        pytest.skip("No container runtime available")
    own_rid = f"20261204-031500-{uuid.uuid4().hex[:7]}"
    other_rid = f"20261204-031500-{uuid.uuid4().hex[:7]}"
    own_name = f"perfbench-{own_rid}-dummy"
    other_name = f"perfbench-{other_rid}-dummy"
    # Use a tiny existing image or alpine/busybox only if already pulled locally; skip if none cached.
    imgs = subprocess.run([rt, "images", "-q"], capture_output=True, text=True, check=False).stdout.splitlines()
    if not imgs:
        pytest.skip("No cached container image for dummy lifecycle test")
    img = imgs[0].strip()

    try:
        subprocess.run(
            [rt, "create", "--name", own_name, "--label", "perfbench=true", "--label", f"perfbench.run={own_rid}", img, "true"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [rt, "create", "--name", other_name, "--label", "perfbench=true", "--label", f"perfbench.run={other_rid}", img, "true"],
            check=True,
            capture_output=True,
        )
        res = LocalProvider().destroy(DestroyRequest(repo_root=tmp_path, run_id=own_rid, work_dir=tmp_path))
        assert res.ok is True
        assert own_name in res.destroyed
        ps_out = subprocess.run([rt, "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True).stdout
        assert own_name not in ps_out
        assert other_name in ps_out

        # Labeled run-network cleanup: only own run's network removed
        own_net = f"perfbench-{own_rid}-net"
        other_net = f"perfbench-{other_rid}-net"
        subprocess.run(
            [rt, "network", "create", "--label", "perfbench=true", "--label", f"perfbench.run={own_rid}", own_net],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [rt, "network", "create", "--label", "perfbench=true", "--label", f"perfbench.run={other_rid}", other_net],
            check=True,
            capture_output=True,
        )
        res_net = LocalProvider().destroy(DestroyRequest(repo_root=tmp_path, run_id=own_rid, work_dir=tmp_path))
        assert res_net.ok is True
        assert f"network:{own_net}" in res_net.destroyed
        net_out = subprocess.run([rt, "network", "ls", "--format", "{{.Name}}"], capture_output=True, text=True, check=True).stdout
        assert own_net not in net_out
        assert other_net in net_out
    finally:
        subprocess.run([rt, "rm", "-f", own_name, other_name], capture_output=True, check=False)
        subprocess.run([rt, "network", "rm", f"perfbench-{own_rid}-net", f"perfbench-{other_rid}-net"], capture_output=True, check=False)


def test_pre_destroy_diagnostics_and_boot_allowance_confirmation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")

    class _DiagProvider:
        name = "gcp"

        def __init__(self, *, raise_diag: bool = False) -> None:
            self.events: list[str] = []
            self.saw_bus_files: list[bool] = []
            self.raise_diag = raise_diag

        def preflight(self, req: PreflightRequest) -> PreflightResult:
            self.events.append("preflight")
            return PreflightResult(
                ok=True,
                provider="gcp",
                project=req.project,
                region=req.region,
                zones=("us-central1-a",),
                provisioning=req.provisioning,
                estimated_cost_usd=0.42,
                pricing_snapshot="helpers/infra/pricing/gcp-2026-12-03.json",
                notes={"boot_and_build_allowance_s": 300.0},
            )

        def provision(self, req: ProvisionRequest) -> ProvisionResult:
            self.events.append("provision")
            d = req.work_dir / "bus"
            d.mkdir(parents=True, exist_ok=True)
            return ProvisionResult(
                run_id=req.run_id,
                provider="gcp",
                bus_url=d.as_uri(),
                region="us-central1",
                zone="us-central1-a",
                provisioning=req.preflight.provisioning,
            )

        def supervise(self, req: SuperviseRequest) -> SuperviseResult:
            self.events.append("supervise")
            req.bus.put_json("logs/sut.log", {"ok": False})
            req.bus.put_json("heartbeat/sut.json", {"ts": "2026-12-04T00:00:00Z"})
            req.bus.put_json("status/failed.json", {"phase": "build", "error": "compile failed"})
            req.bus.put_json("control/epoch.json", {"epoch": 1})
            req.bus.put_json("hosts/e1/sut.json", {"name": "vm-1"})
            req.bus.put_json("sut/ready-e1.json", {"candidates": {}})
            return SuperviseResult(ok=False, status="failed", error="compile failed")

        def collect_diagnostics(self, req: DiagnosticsRequest) -> tuple[Path, ...]:
            self.events.append("diagnostics")
            self.saw_bus_files.append((req.work_dir / "bus" / "heartbeat" / "sut.json").is_file())
            if self.raise_diag:
                raise RuntimeError("diag boom")
            serial = req.work_dir / "logs" / "serial-loadgen.log"
            serial.parent.mkdir(parents=True, exist_ok=True)
            serial.write_text("serial log", encoding="utf-8")
            return (serial,)

        def destroy(self, req: DestroyRequest) -> DestroyResult:
            self.events.append("destroy")
            return DestroyResult(ok=True, destroyed=("vm-1",))

    # Boot/build allowance stated clearly in confirmation summary
    conf = format_gcp_confirmation(
        {
            "run_id": "20261204-031500-abc1234",
            "benchmark": {"slug": "demo-http"},
            "profile": "full",
            "trials": 1,
            "topology": {"hosts": {"sut": {"machine_type": "c4-standard-4"}}},
            "limits": {"run_timeout_s": 5400},
        },
        PreflightResult(
            ok=True,
            provider="gcp",
            project="proj",
            region="us-central1",
            zones=("us-central1-a",),
            estimated_cost_usd=0.25,
            pricing_snapshot="snap.json",
            notes={"boot_and_build_allowance_s": 300.0},
        ),
        type("S", (), {"project": "proj", "region": "us-central1", "budget_usd": 5.0})(),
    )
    assert "5.0 min boot/build allowance" in conf

    prov = _DiagProvider()
    with pytest.raises(BenchError, match="compile failed"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=prov,
            stderr=io.StringIO(),
        )
    assert prov.events == ["preflight", "provision", "supervise", "diagnostics", "destroy"]
    assert prov.saw_bus_files == [True]

    # Even if collect_diagnostics raises, destroy still executes!
    prov_crash = _DiagProvider(raise_diag=True)
    with pytest.raises(BenchError, match="compile failed"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=prov_crash,
            stderr=io.StringIO(),
        )
    assert prov_crash.events == ["preflight", "provision", "supervise", "diagnostics", "destroy"]


def test_pre_destroy_diagnostics_preserves_post_preemption_hosts(tmp_path: Path) -> None:
    from helpers.runner.gcp.provider import GcpProvider

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")

    class _FakeSerialClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, int]] = []

        def get_serial_port_output(self, project: str, zone: str, instance: str, *, port: int = 1) -> str:
            self.calls.append((project, zone, instance, port))
            return f"serial for {instance}"

    fake_client = _FakeSerialClient()
    gcp_prov = GcpProvider(client=fake_client)
    seen_req_hosts: list[dict[str, HostInstance]] = []

    orig_collect = gcp_prov.collect_diagnostics

    class _PreemptDuringSuperviseProvider:
        name = "gcp"

        def preflight(self, req: PreflightRequest) -> PreflightResult:
            return PreflightResult(
                ok=True,
                provider="gcp",
                project=req.project,
                region=req.region,
                zones=("us-central1-a", "us-central1-b"),
                provisioning=req.provisioning,
            )

        def provision(self, req: ProvisionRequest) -> ProvisionResult:
            d = req.work_dir / "bus"
            d.mkdir(parents=True, exist_ok=True)
            e1_hosts = {
                "sut": HostInstance(role="sut", name="vm-e1-sut", instance_id="id-1", zone="us-central1-a"),
            }
            gcp_prov._last_hosts = dict(e1_hosts)
            gcp_prov._last_epoch = 1
            gcp_prov._last_project = req.preflight.project
            return ProvisionResult(
                run_id=req.run_id,
                provider="gcp",
                bus_url=d.as_uri(),
                region="us-central1",
                zone="us-central1-a",
                provisioning=req.preflight.provisioning,
                epoch=1,
                hosts=e1_hosts,
            )

        def supervise(self, req: SuperviseRequest) -> SuperviseResult:
            req.bus.put_json("heartbeat/sut.json", {"epoch": 1, "ts": "2026-12-04T00:00:00Z"})
            # Preemption moves SUT to epoch 2 host, which then fails before heartbeat
            gcp_prov._last_hosts = {
                "sut": HostInstance(role="sut", name="vm-e2-sut", instance_id="id-2", zone="us-central1-b"),
            }
            gcp_prov._last_epoch = 2
            raise BenchError("Epoch 2 VM failed to boot")

        def collect_diagnostics(self, req: DiagnosticsRequest) -> list[Path]:
            seen_req_hosts.append(dict(req.hosts))
            return orig_collect(req)

        def destroy(self, req: DestroyRequest) -> DestroyResult:
            return DestroyResult(ok=True, destroyed=("vm-e2-sut",))

    with pytest.raises(BenchError, match="Epoch 2 VM failed to boot"):
        execute_run(
            repo,
            RunOptions(slug="demo-http", project="my-proj", yes=True),
            provider_override=_PreemptDuringSuperviseProvider(),
            stderr=io.StringIO(),
        )

    assert seen_req_hosts == [{}]
    assert fake_client.calls == [("my-proj", "us-central1-b", "vm-e2-sut", 1)]
    runs = list((repo / ".bench_work" / "runs").iterdir())
    assert (runs[0] / "logs" / "serial-sut.log").read_text(encoding="utf-8") == "serial for vm-e2-sut"


def test_signals_during_destroy_are_ignored_with_notice(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_mini_repo(repo)
    write_smoke_record(repo, "demo-http", "20261204-031500-abc1234")

    destroy_started = tmp_path / "destroy_started.txt"
    destroy_finished = tmp_path / "destroy_finished.txt"
    runner_script = tmp_path / "run_sig_during_destroy.py"
    real_root = Path(__file__).resolve().parents[2]
    runner_script.write_text(
        "\n".join(
            [
                f"import sys, time; sys.path.insert(0, {str(real_root)!r})",
                "from pathlib import Path",
                "from helpers.runner.lifecycle import RunOptions, execute_run",
                "from helpers.runner.provider import DestroyResult, PreflightResult, ProvisionResult, SuperviseResult",
                f"STARTED = Path({str(destroy_started)!r})",
                f"FINISHED = Path({str(destroy_finished)!r})",
                "class SlowDestroyProvider:",
                "    name = 'gcp'",
                "    def preflight(self, req): return PreflightResult(ok=True, provider='gcp', project=req.project, region=req.region, provisioning=req.provisioning)",
                "    def provision(self, req):",
                "        d = req.work_dir / 'bus'; d.mkdir(parents=True, exist_ok=True)",
                "        return ProvisionResult(run_id=req.run_id, provider='gcp', bus_url=d.as_uri(), region='us-central1')",
                "    def supervise(self, req):",
                "        req.bus.put_json('trials/t1.json', {'trial': 1, 'epoch': 1, 'sut_instance_id': 'vm-1', 'units': ['t1-plaintext-cand-a', 't1-plaintext-cand-b']})",
                "        for c in ('cand-a', 'cand-b'):",
                "            pref = f'units/e1/t1-plaintext-{c}'",
                "            req.bus.put_json(f'{pref}/unit.json', {'unit_id': f't1-plaintext-{c}', 'trial': 1, 'scenario': 'plaintext', 'candidate': c})",
                "            req.bus.put_json(f'{pref}/driver/summary.json', {'stages': []})",
                "            req.bus.put_bytes(f'{pref}/driver/intervals.jsonl', b'')",
                "            req.bus.put_json(f'{pref}/host_raw.json', {})",
                "        return SuperviseResult(ok=True, status='complete')",
                "    def destroy(self, req):",
                "        STARTED.write_text('in-destroy', encoding='utf-8')",
                "        time.sleep(0.5)",
                "        FINISHED.write_text('completed', encoding='utf-8')",
                "        return DestroyResult(ok=True)",
                "    def collect_diagnostics(self, req): return ()",
                "def _unit_ok(u, *a, **k): return {'unit_id': u['unit_id'], 'trial': 1, 'scenario': 'plaintext', 'candidate': u['candidate'], 'series': {'t': [0.0], 'stage': [1], 'clients': [10], 'rps': [1.0], 'error_rate': [0.0], 'latency_ms': {'p50': [1.0], 'p90': [1.0], 'p95': [1.0], 'p99': [1.0], 'p999': [1.0]}, 'sut_cpu_pct': {'total': [1.0], 'user': [1.0], 'system': [0.0], 'softirq': [0.0]}, 'sut_container_cpu_pct': [1.0], 'sut_mem_mb': {'working_set': [1.0], 'rss': [1.0]}, 'sut_net_mbps': {'rx': [0.1], 'tx': [0.1]}, 'loadgen_cpu_pct': [1.0]}, 'stages': [{'stage': 1, 'rps': 1.0}], 'kpis': {'max_rps_within_slo': 1.0, 'peak_rps': 1.0, 'slo_stage': 1, 'peak_stage': 1, 'latency_ms_at_slo': {'p50': 1.0}, 'latency_ms_at_peak': {'p50': 1.0}, 'error_rate': 0.0, 'requests_total': 1, 'errors_total': 0, 'cpu_pct_at_slo': 1.0, 'cpu_pct_at_peak': 1.0, 'cpu_pct_max': 1.0, 'mem_mb_idle': 1.0, 'mem_mb_at_slo': 1.0, 'mem_mb_max': 1.0, 'rps_per_vcpu': 0.25, 'startup_ms': 1.0}, 'validity': {'ok': True, 'warnings': [], 'saturated': True, 'loadgen_cpu_pct_max': 1.0, 'throttled_s': 0.0, 'telemetry_complete': True, 'conformance_passed': True, 'sut_restarts': 0, 'oom_killed': False}}",
                f"rc = execute_run(Path({str(repo)!r}), RunOptions(slug='demo-http', project='p1', yes=True, phase_infra=True, phase_run=True, phase_destroy=True, no_commit=True), provider_override=SlowDestroyProvider(), build_unit_fn=_unit_ok)",
                "raise SystemExit(rc)",
            ]
        ),
        encoding="utf-8",
    )

    child = subprocess.Popen(
        [sys.executable, str(runner_script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while not destroy_started.is_file():
        assert time.monotonic() < deadline, f"Child never entered destroy: {child.communicate()}"
        time.sleep(0.02)

    child.send_signal(signal.SIGINT)
    time.sleep(0.05)
    child.send_signal(signal.SIGTERM)
    _out, err = child.communicate(timeout=10.0)
    assert child.returncode == 0, err
    assert destroy_finished.read_text(encoding="utf-8") == "completed"
    assert "Ignoring SIGINT during cleanup so destroy completes." in err


def test_local_destroy_cleans_only_own_run_networks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "rt.log"
    fake_rt = tmp_path / "podman"
    rid = "20261204-031500-abc1234"
    fake_rt.write_text(
        "\n".join(
            [
                "#!/usr/bin/env bash",
                f'echo "$@" >> "{log_file}"',
                'if [[ "$1" == "ps" ]]; then exit 0; fi',
                'if [[ "$1" == "network" && "$2" == "ls" ]]; then',
                f'  printf "n-own\\tperfbench-{rid}-net\\n"',
                '  printf "n-other\\tperfbench-20261204-000000-1111111-net\\n"',
                '  printf "n-user\\tunrelated-net_default\\n"',
                "  exit 0",
                "fi",
                'if [[ "$1" == "network" && "$2" == "inspect" ]]; then',
                f'  printf "[{{\\"id\\":\\"n-own\\",\\"name\\":\\"perfbench-{rid}-net\\",\\"labels\\":{{\\"perfbench\\":\\"true\\",\\"perfbench.run\\":\\"{rid}\\"}}}}]\\n"',
                "  exit 0",
                "fi",
                'if [[ "$1" == "network" && "$2" == "rm" ]]; then exit 0; fi',
                "exit 0",
            ]
        ),
        encoding="utf-8",
    )
    os.chmod(fake_rt, 0o755)
    monkeypatch.setenv("PERFBENCH_CONTAINER_RUNTIME", str(fake_rt))

    res = LocalProvider().destroy(DestroyRequest(repo_root=tmp_path, run_id=rid, work_dir=tmp_path))
    rt_calls = log_file.read_text(encoding="utf-8")
    assert f"network rm perfbench-{rid}-net" in rt_calls
    assert "1111111" not in rt_calls
    assert "unrelated-net_default" not in rt_calls
    assert res.ok is False
    assert any(l.kind == "network" and l.name == f"perfbench-{rid}-net" for l in res.leftovers)
